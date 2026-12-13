#!/usr/bin/env python3
"""Safe verifier and atomic installer for dual-siderouter frontend release bundles.

Checks:
1. Strict 64-hex SHA-256 verification (rejects empty or malformed checksums).
2. Tar safety: rejects absolute paths, '..', duplicate members, symlinks, hardlinks,
   devices/FIFOs, and uncompressed payloads > 20 MiB; uses Path.resolve().is_relative_to().
3. Extracts into a staging dir first; validates manifest.json (`api_version == "v1"`,
   optional `frontend_version == expected_version`), index.html, and all referenced
   local assets (must stay inside `assets/`).
4. Moves verified staging dir into `releases/<ver>` and writes `.verified` marker ONLY
   after all checks pass; records `.previous_verified` on swap.
5. `rollback_current` ONLY rolls back to a `.verified` release (never a failed/unverified dir).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tarfile
from pathlib import Path

MAX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MiB
EXPECTED_API_VERSION = "v1"
VERIFIED_MARKER = ".verified"
FAILED_MARKER = ".failed"
PREVIOUS_RECORD = ".previous_verified"

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ASSET_REF_RE = re.compile(r"""(?:src|href)=["'](/?assets/[^"']+)["']""")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_strict_sha256(raw: str | None) -> str:
    if raw is None or not raw.strip():
        raise ValueError("SHA-256 checksum is required and cannot be empty")
    token = raw.strip().split()[0]
    if not _SHA256_RE.match(token):
        raise ValueError(f"Invalid SHA-256 checksum format (expected 64 hex chars): {token!r}")
    return token.lower()


def verify_and_extract_bundle(
    tar_path: Path,
    dest_dir: Path,
    *,
    expected_sha256: str | None = None,
    require_sha256: bool = True,
    expected_version: str | None = None,
    max_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> dict:
    if not tar_path.is_file():
        raise ValueError(f"Bundle not found: {tar_path}")

    if require_sha256 or expected_sha256 is not None:
        exp_clean = parse_strict_sha256(expected_sha256)
        actual = sha256_file(tar_path)
        if actual.lower() != exp_clean:
            raise ValueError(f"SHA-256 mismatch: expected {exp_clean}, got {actual}")

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = dest_dir.parent / f".stage-{dest_dir.name}-{os.getpid()}"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    try:
        total_size = 0
        seen_names: set[str] = set()
        safe_members: list[tarfile.TarInfo] = []

        with tarfile.open(tar_path, "r:*") as tf:
            for member in tf.getmembers():
                name = member.name
                if not name or name.startswith("/") or name.startswith("\\"):
                    raise ValueError(f"Unsafe absolute path in tar: {name!r}")
                norm_name = Path(name).as_posix()
                parts = Path(name).parts
                if ".." in parts:
                    raise ValueError(f"Path traversal ('..') rejected in tar: {name!r}")
                if member.issym() or member.islnk():
                    raise ValueError(f"Symlink/hardlink rejected in tar: {name!r}")
                if member.isdev() or member.isfifo():
                    raise ValueError(f"Special device/FIFO rejected in tar: {name!r}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"Unsupported tar entry type: {name!r}")
                if member.size < 0:
                    raise ValueError(f"Negative file size in tar: {name!r}")
                if member.isfile():
                    if norm_name in seen_names:
                        raise ValueError(f"Duplicate tar member rejected: {name!r}")
                    seen_names.add(norm_name)
                total_size += member.size
                if total_size > max_bytes:
                    raise ValueError(f"Bundle exceeds max uncompressed size ({max_bytes} bytes)")
                safe_members.append(member)

            stage_resolved = stage_dir.resolve()
            for member in safe_members:
                target = (stage_dir / member.name).resolve()
                if not target.is_relative_to(stage_resolved):
                    raise ValueError(f"Resolved path escapes target directory: {member.name!r}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is None:
                        raise ValueError(f"Could not read tar member: {member.name!r}")
                    with target.open("wb") as out_f:
                        shutil.copyfileobj(src, out_f)

        manifest_path = stage_dir / "manifest.json"
        if not manifest_path.is_file():
            raise ValueError("Bundle missing manifest.json")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid manifest.json: {exc}") from exc
        if manifest.get("api_version") != EXPECTED_API_VERSION:
            raise ValueError(
                f"Incompatible manifest api_version={manifest.get('api_version')!r}, expected {EXPECTED_API_VERSION!r}"
            )
        if expected_version and manifest.get("frontend_version") != expected_version:
            raise ValueError(
                f"Manifest frontend_version={manifest.get('frontend_version')!r} != expected {expected_version!r}"
            )

        index_path = stage_dir / "index.html"
        if not index_path.is_file():
            raise ValueError("Bundle missing index.html")
        index_html = index_path.read_text(encoding="utf-8", errors="replace")
        refs = _ASSET_REF_RE.findall(index_html)
        if not refs:
            raise ValueError("index.html does not reference any local /assets/* bundle files")
        assets_root = (stage_dir / "assets").resolve()
        for ref in refs:
            rel = ref.lstrip("/")
            asset_target = (stage_dir / rel).resolve()
            if not asset_target.is_relative_to(assets_root) or not asset_target.is_file():
                raise ValueError(f"Referenced asset missing or outside assets/: {rel}")

        # Mark verified ONLY after all checks pass, then atomically move to dest_dir
        (stage_dir / VERIFIED_MARKER).write_text(json.dumps(manifest) + "\n", encoding="utf-8")
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        os.replace(str(stage_dir), str(dest_dir))
        return manifest
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def is_verified_release(rel_dir: Path) -> bool:
    return (
        rel_dir.is_dir()
        and (rel_dir / VERIFIED_MARKER).is_file()
        and not (rel_dir / FAILED_MARKER).exists()
        and (rel_dir / "index.html").is_file()
    )


def mark_release_failed(releases_dir: Path, rel_name: str | Path, reason: str = "upgrade_failed") -> None:
    """Disqualify a failed release candidate so rollback_current() can NEVER select it."""
    rel_path = Path(rel_name)
    rel_dir = rel_path if rel_path.is_absolute() else (releases_dir / rel_path)
    if not rel_dir.is_dir():
        return
    (rel_dir / VERIFIED_MARKER).unlink(missing_ok=True)
    (rel_dir / FAILED_MARKER).write_text(f"{reason}\n", encoding="utf-8")


def atomic_swap_current(
    releases_dir: Path,
    version_dir: Path,
    current_link: Path,
    *,
    record_previous: bool = True,
) -> Path | None:
    """Atomically swap `current` symlink to a verified `version_dir` & optionally record `.previous_verified`."""
    if not is_verified_release(version_dir):
        raise ValueError(f"Refusing to activate unverified release: {version_dir}")
    prev_target = Path(os.readlink(current_link)) if current_link.is_symlink() else None
    if (
        record_previous
        and prev_target
        and is_verified_release(prev_target)
        and prev_target.resolve() != version_dir.resolve()
    ):
        (releases_dir / PREVIOUS_RECORD).write_text(str(prev_target.resolve()) + "\n", encoding="utf-8")
    tmp_link = releases_dir.parent / f".current.tmp.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(version_dir), str(tmp_link))
    os.replace(str(tmp_link), str(current_link))
    return prev_target


def rollback_current(releases_dir: Path, current_link: Path) -> Path:
    """Atomically roll back `current` ONLY to a verified previous release (never unverified dirs!)."""
    cur_resolved = current_link.resolve() if current_link.is_symlink() else None

    # 1. Prefer explicitly recorded .previous_verified if still valid & distinct from current
    prev_file = releases_dir / PREVIOUS_RECORD
    if prev_file.is_file():
        recorded = Path(prev_file.read_text(encoding="utf-8").strip())
        if is_verified_release(recorded) and recorded.resolve() != cur_resolved:
            atomic_swap_current(releases_dir, recorded, current_link)
            return recorded

    # 2. Fallback: newest verified release dir (strictly requiring .verified marker!)
    candidates = sorted(
        [
            p
            for p in releases_dir.iterdir()
            if is_verified_release(p) and (cur_resolved is None or p.resolve() != cur_resolved)
        ],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise ValueError("No previous verified release available for rollback")
    target = candidates[0]
    atomic_swap_current(releases_dir, target, current_link)
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify and atomically install dual-siderouter frontend bundle")
    ap.add_argument("--bundle", type=Path, required=True)
    ap.add_argument("--sha256-file", type=Path, required=True)
    ap.add_argument("--extract-to", type=Path, required=True)
    ap.add_argument("--expected-version", type=str, default=None)
    ap.add_argument("--swap-current", type=Path, default=None)
    args = ap.parse_args()

    exp_sha = args.sha256_file.read_text(encoding="utf-8")
    manifest = verify_and_extract_bundle(
        args.bundle,
        args.extract_to,
        expected_sha256=exp_sha,
        require_sha256=True,
        expected_version=args.expected_version,
    )
    if args.swap_current:
        atomic_swap_current(args.extract_to.parent, args.extract_to, args.swap_current)
    print(f"BUNDLE_VERIFY_OK version={manifest.get('frontend_version')} api={manifest.get('api_version')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
