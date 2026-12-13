"""Log sanitization, control-character stripping, secret redaction, and size capping."""

from __future__ import annotations

import re

MAX_LOG_LINES = 200
MAX_LOG_BYTES = 64 * 1024

# ANSI CSI/OSC escape sequences
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# Control chars except \n (0x0a) and \t (0x09)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_REDACT_PATTERNS = [
    # Authorization: Bearer <token>
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1[REDACTED]"),
    # YAML/JSON/KV secrets: secret, password, passwd, token, public-key, private-key, short-id, uuid, auth_pass
    (
        re.compile(
            r"(?i)(\b(?:secret|password|passwd|api[_-]?key|access[_-]?token|token|"
            r"public[_-]?key|private[_-]?key|short[_-]?id|uuid|auth[_-]?pass)\b"
            r"\s*[:=]\s*['\"]?)([^\s'\",;}{]+)(['\"]?)"
        ),
        r"\1[REDACTED]\3",
    ),
    # URL query parameters like ?token=xxx&key=yyy&secret=zzz
    (
        re.compile(r"(?i)([?&](?:token|secret|password|key|auth|uuid|sig)=)([^&\s'\"]+)"),
        r"\1[REDACTED]",
    ),
    # Standalone UUIDv4-like strings
    (
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
        "[REDACTED-UUID]",
    ),
]


def sanitize_line(line: str) -> str:
    """Strip ANSI escapes and control chars, then redact sensitive tokens."""
    cleaned = _ANSI_RE.sub("", line)
    cleaned = _CTRL_RE.sub("", cleaned)
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def sanitize_logs(raw_text: str, max_lines: int = 50) -> list[str]:
    """Return sanitized plain-text log lines capped at min(max_lines, 200) and 64KB."""
    cap_lines = max(1, min(int(max_lines), MAX_LOG_LINES))
    raw_lines = raw_text.splitlines()
    selected = raw_lines[-cap_lines:]
    out: list[str] = []
    total_bytes = 0
    for line in selected:
        safe = sanitize_line(line)
        encoded_len = len(safe.encode("utf-8")) + 1
        if total_bytes + encoded_len > MAX_LOG_BYTES:
            remaining = MAX_LOG_BYTES - total_bytes
            if remaining > 16:
                out.append(safe.encode("utf-8")[: remaining - 16].decode("utf-8", errors="ignore") + "...[TRUNCATED]")
            break
        out.append(safe)
        total_bytes += encoded_len
    return out
