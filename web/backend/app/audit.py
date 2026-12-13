"""Structured JSONL audit logger with tail-only bounded reader and redaction."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .redact import redact_text

MAX_TAIL_READ_BYTES = 64 * 1024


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
            entry["detail"] = redact_text(detail, max_chars=512)
        if extra:
            safe_extra = {}
            for k, v in extra.items():
                safe_extra[k] = redact_text(v, max_chars=256) if isinstance(v, str) else v
            entry["extra"] = safe_extra

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError:
            pass
        return entry

    def recent(self, limit: int = 30) -> list[dict[str, Any]]:
        """Read only the last MAX_TAIL_READ_BYTES of audit.jsonl (O(1) memory)."""
        if not self.path.is_file():
            return []
        try:
            with self.path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                start = max(0, size - MAX_TAIL_READ_BYTES)
                f.seek(start)
                chunk = f.read().decode("utf-8", errors="replace")
        except OSError:
            return []
        lines = chunk.splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # drop partial first line
        items: list[dict[str, Any]] = []
        for raw in lines[-max(1, min(limit, 200)) :]:
            try:
                items.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return list(reversed(items))
