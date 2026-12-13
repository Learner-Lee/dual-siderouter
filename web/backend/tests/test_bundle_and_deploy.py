"""Stage 4 offline tests: frontend bundle_verify.py security checks, atomic
releases/current swap & rollback, and setup-web-ubuntu.sh CLI safety guards."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_DIR = REPO_ROOT / "web/deploy"
sys.path.insert(0, str(DEPLOY_DIR))

from bundle_verify import (  # noqa: E402
    atomic_swap_current,
    rollback_current,
    sha256_file,
    verify_and_extract_bundle,
)


def _make_tar(path: Path, entries: list[tuple[str, bytes | None, str]]) -> Path:
    """Create a tar.gz with (name, content_bytes_or_None, kind: file|symlink)."""
    with tarfile.open(path, "w:gz") as tf:
        for name, content, kind in entries:
            ti = tarfile.TarInfo(name=name)
            if kind == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tf.addfile(ti)
            else:
                data = content or b""
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
    return path


def _valid_entries(api_version: str = "v1", include_asset: bool = True) -> list[tuple[str, bytes | None, str]]:
    items: list[tuple[str, bytes | None, str]] = [
        ("manifest.json", json.dumps({"frontend_version": "v1.0.0", "api_version": api_version}).encode(), "file"),
        ("index.html", b'<html><head><script src="/assets/app.js"></script></head><body>ok</body></html>', "file"),
    ]
    if include_asset:
        items.append(("assets/app.js", b"console.log('ok');", "file"))
    return items


def test_bundle_verify_valid_and_atomic_swap_and_rollback(tmp_path: Path):
    tar_v1 = _make_tar(tmp_path / "v1.tar.gz", _valid_entries())
    sha_v1 = sha256_file(tar_v1)

    releases = tmp_path / "releases"
    current = tmp_path / "current"
    rel_v1 = releases / "v1.0.0"
    manifest = verify_and_extract_bundle(tar_v1, rel_v1, expected_sha256=sha_v1)
    assert manifest["api_version"] == "v1"
    atomic_swap_current(releases, rel_v1, current)
    assert current.resolve() == rel_v1.resolve()

    # Install v2 and swap atomically
    time.sleep(0.02)
    tar_v2 = _make_tar(tmp_path / "v2.tar.gz", _valid_entries())
    rel_v2 = releases / "v1.0.1"
    verify_and_extract_bundle(tar_v2, rel_v2, expected_sha256=sha256_file(tar_v2))
    prev = atomic_swap_current(releases, rel_v2, current)
    assert prev == rel_v1
    assert current.resolve() == rel_v2.resolve()

    # Rollback switches back to v1
    rolled = rollback_current(releases, current)
    assert rolled.resolve() == rel_v1.resolve()
    assert current.resolve() == rel_v1.resolve()


def test_bundle_verify_rejects_all_malicious_or_broken_bundles(tmp_path: Path):
    # 1. SHA-256 mismatch
    tar_ok = _make_tar(tmp_path / "ok.tar.gz", _valid_entries())
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_and_extract_bundle(tar_ok, tmp_path / "out1", expected_sha256="0" * 64)

    # 2. Path traversal ../evil
    tar_trav = _make_tar(tmp_path / "trav.tar.gz", _valid_entries() + [("../evil.txt", b"x", "file")])
    with pytest.raises(ValueError, match="Path traversal"):
        verify_and_extract_bundle(tar_trav, tmp_path / "out2", expected_sha256=sha256_file(tar_trav))

    # 3. Symlink attack
    tar_sym = _make_tar(tmp_path / "sym.tar.gz", _valid_entries() + [("assets/leak", None, "symlink")])
    with pytest.raises(ValueError, match="Symlink"):
        verify_and_extract_bundle(tar_sym, tmp_path / "out3", expected_sha256=sha256_file(tar_sym))

    # 4. Size bomb (> max_bytes)
    tar_big = _make_tar(tmp_path / "big.tar.gz", _valid_entries() + [("assets/big.bin", b"A" * 4096, "file")])
    with pytest.raises(ValueError, match="exceeds max uncompressed size"):
        verify_and_extract_bundle(tar_big, tmp_path / "out4", expected_sha256=sha256_file(tar_big), max_bytes=1024)

    # 5. Incompatible api_version
    tar_bad_api = _make_tar(tmp_path / "bad_api.tar.gz", _valid_entries(api_version="v2"))
    with pytest.raises(ValueError, match="Incompatible manifest api_version"):
        verify_and_extract_bundle(tar_bad_api, tmp_path / "out5", expected_sha256=sha256_file(tar_bad_api))

    # 6. Referenced asset missing
    tar_no_asset = _make_tar(tmp_path / "no_asset.tar.gz", _valid_entries(include_asset=False))
    with pytest.raises(ValueError, match="Referenced asset missing"):
        verify_and_extract_bundle(tar_no_asset, tmp_path / "out6", expected_sha256=sha256_file(tar_no_asset))


def test_setup_web_ubuntu_cli_guards_and_dry_run():
    script = str(DEPLOY_DIR / "setup-web-ubuntu.sh")
    assert subprocess.run(["bash", "-n", script]).returncode == 0
    assert subprocess.run([script, "--example", "--dry-run"], capture_output=True).returncode == 0
    assert subprocess.run([script, "--example", "--apply"], capture_output=True).returncode == 2
    assert subprocess.run([script, "--dry-run", "--apply"], capture_output=True).returncode == 2
