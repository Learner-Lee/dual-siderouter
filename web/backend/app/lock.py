"""Cross-process kernel flock (fail-safe fixed inode) and persistent op state store."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class ClusterLockBusyError(RuntimeError):
    """Raised when the shared cluster-op.lock is held by another process (Web or CLI)."""


class ClusterLockUnavailableError(RuntimeError):
    """Raised when the pre-created cluster-op.lock does not exist or cannot be opened."""


class ClusterFlock:
    """OS-native non-blocking fcntl.flock on a fixed inode (NEVER unlinks/recreates).

    When `auto_create=False` (production default), opening a missing lock file fails
    safe instead of creating a mismatched inode.
    """

    def __init__(self, lock_path: str | Path, *, auto_create: bool = False) -> None:
        self.lock_path = Path(lock_path)
        self.auto_create = auto_create
        self._fd: int | None = None

    def try_acquire(self) -> bool:
        # Non-reentrant: if this process already holds the lock fd, reject concurrent callers!
        if self._fd is not None:
            return False
        flags = os.O_RDWR | (os.O_CREAT if self.auto_create else 0)
        if self.auto_create:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_path), flags, 0o660)
        except OSError as exc:
            raise ClusterLockUnavailableError(
                f"Cannot open shared cluster lock {self.lock_path}: {exc}"
            ) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return True

    def acquire_or_raise(self) -> None:
        if not self.try_acquire():
            raise ClusterLockBusyError(
                f"Cluster operation lock {self.lock_path} is currently held by another operation"
            )

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    @property
    def is_held(self) -> bool:
        return self._fd is not None


BLOCKING_OP_STATUSES = frozenset(
    {
        "running",
        "in_progress",
        "entering_maintenance",
        "recovering",
        "reconciled_unknown",
        "recovery_unverified",
        "maintenance_unverified",
        "uncertain",
    }
)


class OpStateStore:
    """Small persistent JSON store surviving process and full-host reboot.

    Shared contract with CLI sync_mihomo_config.sh (`source`, `op_id`, `action`,
    `target`, `status`, `stage`, `updated_at`).
    """

    def __init__(self, state_path: str | Path) -> None:
        self.state_path = Path(state_path)

    def load(self) -> dict[str, Any] | None:
        if not self.state_path.is_file():
            return None
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("status"), str):
                raise ValueError("invalid op_state schema")
            return data
        except (OSError, json.JSONDecodeError, ValueError):
            return {
                "source": "unknown",
                "op_id": "corrupted",
                "action": "unknown",
                "target": "cluster",
                "status": "reconciled_unknown",
                "stage": "corrupt",
                "detail": "Persisted op_state.json unreadable or invalid",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }

    def save(self, record: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        data = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(self.state_path))
