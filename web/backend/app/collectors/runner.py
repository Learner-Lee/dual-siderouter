"""Pluggable async command runner with strict timeout kill+wait."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol, Sequence


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class CommandRunner(Protocol):
    async def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> CommandResult: ...


class SubprocessRunner:
    """Real asyncio subprocess runner that explicitly kills & reaps timed-out children."""

    async def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> CommandResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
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
            try:
                stdout_b, stderr_b = await proc.communicate()
            except Exception:
                await proc.wait()
                stdout_b, stderr_b = b"", b""
            return CommandResult(
                returncode=124,
                stdout=stdout_b.decode("utf-8", errors="replace"),
                stderr=stderr_b.decode("utf-8", errors="replace") or "command timed out",
                timed_out=True,
            )
