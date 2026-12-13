"""Structured JSONL audit logger for dual-siderouter/web."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .redact import sanitize_line


class AuditLogger:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def log(
        self,
        action: str,
        *,
        result: str = "ok",
        client_ip: str = "unknown",
        op_id: str | None = None,
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "result": result,
            "client_ip": client_ip,
        }
        if op_id:
            entry["op_id"] = op_id
        if detail:
            entry["detail"] = sanitize_line(detail)
        if extra:
            entry["extra"] = extra

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError:
            # Never crash control plane if audit log path is temporarily unwritable
            pass
        return entry

    def recent(self, limit: int = 30) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        items: list[dict[str, Any]] = []
        for raw in lines[-max(1, min(limit, 200)) :]:
            try:
                items.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return list(reversed(items))
