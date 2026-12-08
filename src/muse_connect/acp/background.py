"""Process-group lifecycle and incremental background shell output."""

from __future__ import annotations

import asyncio
import codecs
import itertools
import os
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


async def _start_shell(command: str, cwd: Path) -> asyncio.subprocess.Process:
    group = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    return await asyncio.create_subprocess_shell(
        command,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **group,
    )


async def _terminate_shell(process: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(process.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        except OSError:
            pass
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
    else:
        # The session leader's PID is also its group ID, including if the leader
        # has exited while its children still hold the shell's output pipe open.
        try:
            with suppress(ProcessLookupError, TimeoutError):
                os.killpg(process.pid, signal.SIGTERM)
                await asyncio.wait_for(process.wait(), 0.5)
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


@dataclass
class _Shell:
    command: str
    cwd: Path
    process: asyncio.subprocess.Process
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    buffer: bytearray = field(default_factory=bytearray)
    buffer_start: int = 0
    cursor: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    kill_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reader: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self.finished_at is None

    @property
    def elapsed_sec(self) -> float:
        return (
            self.finished_at if self.finished_at is not None else time.monotonic()
        ) - self.started_at

    @property
    def has_unread(self) -> bool:
        return bool(self.buffer) and self.cursor < self.buffer_start + len(self.buffer)

    def append(self, block: bytes, capacity: int) -> None:
        self.buffer.extend(block)
        excess = len(self.buffer) - capacity
        if excess > 0:
            del self.buffer[:excess]
            self.buffer_start += excess
        self.changed.set()

    def take(self, limit_chars: int) -> str:
        offset = max(0, self.cursor - self.buffer_start)
        end = min(len(self.buffer), offset + 4 * limit_chars)
        # Keep partial UTF-8 at the cursor until the rest arrives. Surrogate
        # escape lets us count consumed bytes even if subprocess output is binary.
        text, used = codecs.utf_8_decode(
            self.buffer[offset:end], "surrogateescape", not self.running and end == len(self.buffer)
        )
        encoded = text[:limit_chars].encode("utf-8", "surrogateescape")
        self.cursor = (
            self.buffer_start + offset + (len(encoded) if len(text) > limit_chars else used)
        )
        return encoded.decode("utf-8", errors="replace")

    def finish(self) -> None:
        if self.finished_at is None:
            self.finished_at = time.monotonic()
        self.changed.set()


class BackgroundShellManager:
    def __init__(self, *, max_shells: int = 8, max_buffer_bytes: int = 1024 * 1024):
        if max_shells < 0 or max_buffer_bytes < 0:
            raise ValueError("Shell and buffer limits must be non-negative.")
        self._max_shells = max_shells
        self._max_buffer_bytes = max_buffer_bytes
        self._ids = itertools.count(1)
        self._shells: dict[str, _Shell] = {}
        self._spawn_lock = asyncio.Lock()

    async def spawn(self, command: str, cwd: Path) -> str:
        async with self._spawn_lock:
            if sum(shell.running for shell in self._shells.values()) >= self._max_shells:
                raise RuntimeError(f"At most {self._max_shells} background shells can run at once.")
            process = await _start_shell(command, cwd)
            shell_id = f"sh_{next(self._ids)}"
            shell = self._shells[shell_id] = _Shell(command, cwd, process)
            shell.reader = asyncio.create_task(self._drain(shell), name=f"acp-{shell_id}-output")
            return shell_id

    async def _drain(self, shell: _Shell) -> None:
        assert shell.process.stdout is not None
        try:
            while block := await shell.process.stdout.read(16 * 1024):
                shell.append(block, self._max_buffer_bytes)
            await shell.process.wait()
        finally:
            shell.finish()

    def _shell(self, shell_id: str) -> _Shell:
        try:
            return self._shells[shell_id]
        except KeyError:
            raise KeyError(f"Unknown shell ID: {shell_id}") from None

    async def read_output(
        self, shell_id: str, *, wait_sec: float = 0.0, limit_chars: int = 8000
    ) -> dict[str, Any]:
        shell = self._shell(shell_id)
        deadline = time.monotonic() + min(60.0, max(0.0, wait_sec))
        while not shell.has_unread and shell.running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            shell.changed.clear()
            try:
                await asyncio.wait_for(shell.changed.wait(), remaining)
            except TimeoutError:
                break
        return {
            "shell_id": shell_id,
            "running": shell.running,
            "exit_code": None if shell.running else shell.process.returncode,
            "output": shell.take(max(0, limit_chars)),
            "elapsed_sec": shell.elapsed_sec,
        }

    async def kill(self, shell_id: str) -> dict[str, Any]:
        shell = self._shell(shell_id)
        async with shell.kill_lock:
            killed = shell.running
            if killed:
                try:
                    await _terminate_shell(shell.process)
                finally:
                    if shell.reader is not None:
                        shell.reader.cancel()
                        await asyncio.gather(shell.reader, return_exceptions=True)
                    shell.finish()
            return {"shell_id": shell_id, "killed": killed, "exit_code": shell.process.returncode}

    def list_shells(self) -> list[dict[str, Any]]:
        return [
            {
                "shell_id": shell_id,
                "command": shell.command,
                "cwd": str(shell.cwd),
                "running": shell.running,
                "exit_code": None if shell.running else shell.process.returncode,
                "elapsed_sec": shell.elapsed_sec,
                "buffered_bytes": len(shell.buffer),
            }
            for shell_id, shell in self._shells.items()
        ]

    async def close_all(self) -> None:
        async with self._spawn_lock:
            await asyncio.gather(
                *(self.kill(shell_id) for shell_id, shell in self._shells.items() if shell.running)
            )
