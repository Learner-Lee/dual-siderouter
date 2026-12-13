#!/usr/bin/env python3
"""Safe verifier and atomic installer for dual-siderouter frontend release bundles.

Checks:
1. Optional SHA-256 checksum match (.sha256 file or expected hex digest).
2. Tar safety: rejects absolute paths, '..', symlinks, hardlinks, devices/FIFOs,
   and uncompressed payloads exceeding MAX_UNCOMPRESSED_BYTES (20 MiB).
3. manifest.json exists and declares api_version == "v1".
4. index.html exists and at least one local asset referenced by index.html exists.
5. Optional atomic extraction into releases/<version> and symlink swap of `current`.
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

_ASSET_REF_RE = re.compile(r"""(?:src|href)=["'](/?assets/[^"']+)["']""")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_and_extract_bundle(
    tar_path: Path,
    dest_dir: Path,
    *,
    expected_sha256: str | None = None,
    max_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> dict:
    if not tar_path.is_file():
        raise ValueError(f"Bundle not found: {tar_path}")

    if expected_sha256:
        actual = sha256_file(tar_path)
        exp_clean = expected_sha256.strip().split()[0].lower()
        if actual.lower() != exp_clean:
            raise ValueError(f"SHA-256 mismatch: expected {exp_clean}, got {actual}")

    total_size = 0
    safe_members: list[tarfile.TarInfo] = []

    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            name = member.name
            if not name or name.startswith("/") or name.startswith("\\"):
                raise ValueError(f"Unsafe absolute path in tar: {name!r}")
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
            total_size += member.size
            if total_size > max_bytes:
                raise ValueError(f"Bundle exceeds max uncompressed size ({max_bytes} bytes)")
            safe_members.append(member)

        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        for member in safe_members:
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(dest_dir.resolve())):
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

    manifest_path = dest_dir / "manifest.json"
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

    index_path = dest_dir / "index.html"
    if not index_path.is_file():
        raise ValueError("Bundle missing index.html")
    index_html = index_path.read_text(encoding="utf-8", errors="replace")
    refs = _ASSET_REF_RE.findall(index_html)
    if not refs:
        raise ValueError("index.html does not reference any local /assets/* bundle files")
    for ref in refs:
        rel = ref.lstrip("/")
        if not (dest_dir / rel).is_file():
            raise ValueError(f"Referenced asset missing in bundle: {rel}")

    return manifest


def atomic_swap_current(releases_dir: Path, version_dir: Path, current_link: Path) -> Path | None:
    """Atomically swap `current` symlink to `version_dir` and return previous target if any."""
    prev_target = Path(os.readlink(current_link)) if current_link.is_symlink() else None
    tmp_link = releases_dir.parent / f".current.tmp.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(version_dir), str(tmp_link))
    os.replace(str(tmp_link), str(current_link))
    return prev_target


def rollback_current(releases_dir: Path, current_link: Path) -> Path:
    """Atomically switch `current` symlink back to the previous release directory."""
    cur_resolved = current_link.resolve() if current_link.is_symlink() else None
    candidates = sorted(
        [p for p in releases_dir.iterdir() if p.is_dir() and p.resolve() != cur_resolved],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise ValueError("No previous release available for rollback")
    target = candidates[0]
    atomic_swap_current(releases_dir, target, current_link)
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify and atomically install dual-siderouter frontend bundle")
    ap.add_argument("--bundle", type=Path, required=True)
    ap.add_argument("--sha256-file", type=Path, default=None)
    ap.add_argument("--extract-to", type=Path, required=True)
    ap.add_argument("--swap-current", type=Path, default=None)
    args = ap.parse_args()

    exp_sha = args.sha256_file.read_text(encoding="utf-8").strip() if args.sha256_file else None
    manifest = verify_and_extract_bundle(args.bundle, args.extract_to, expected_sha256=exp_sha)
    if args.swap_current:
        atomic_swap_current(args.extract_to.parent, args.extract_to, args.swap_current)
    print(f"BUNDLE_VERIFY_OK version={manifest.get('frontend_version')} api={manifest.get('api_version')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
