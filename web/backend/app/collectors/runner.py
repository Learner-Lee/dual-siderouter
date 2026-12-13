"""Pluggable async command runner with CancelledError cleanup, timeout kill+wait, and 256KB cap."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol, Sequence

MAX_OUTPUT_BYTES = 256 * 1024  # 256 KiB


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class CommandRunner(Protocol):
    async def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> CommandResult: ...


async def _read_bounded(stream: asyncio.StreamReader | None, limit: int = MAX_OUTPUT_BYTES) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(16384)
        if not chunk:
            break
        if total < limit:
            take = min(len(chunk), limit - total)
            chunks.append(chunk[:take])
            total += take
        # Drain remaining bytes without growing memory so child doesn't block on pipe
    return b"".join(chunks)


class SubprocessRunner:
    """Real asyncio subprocess runner that kills & reaps on timeout or cancellation."""

    async def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> CommandResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                asyncio.gather(_read_bounded(proc.stdout), _read_bounded(proc.stderr)),
                timeout=timeout,
            )
            await proc.wait()
            return CommandResult(
                returncode=proc.returncode if proc.returncode is not None else 1,
                stdout=stdout_b.decode("utf-8", errors="replace"),
                stderr=stderr_b.decode("utf-8", errors="replace"),
                timed_out=False,
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            return CommandResult(
                returncode=124,
                stdout="",
                stderr="command timed out",
                timed_out=True,
            )
        except asyncio.CancelledError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
            raise
