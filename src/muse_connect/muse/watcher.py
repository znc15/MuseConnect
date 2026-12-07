"""Persist the Main Chat cursor and deliver each upstream notification once."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress

from muse_connect.models import ApprovalRequest, MuseMessage
from muse_connect.muse.base import MuseAuthError, MuseClient
from muse_connect.store import StateStore

_LOG = logging.getLogger(__name__)
_CURSOR_KEY = "muse:main_last_seq"


class MuseWatcher:
    def __init__(
        self,
        muse: MuseClient,
        store: StateStore,
        *,
        on_proactive_message: Callable[[MuseMessage], Awaitable[None]],
        on_approval: Callable[[ApprovalRequest], Awaitable[None]],
        on_auth_error: Callable[[str], Awaitable[None]],
        poll_interval: float = 2.5,
    ) -> None:
        self.muse = muse
        self.store = store
        self.on_proactive_message = on_proactive_message
        self.on_approval = on_approval
        self.on_auth_error = on_auth_error
        self.poll_interval = max(0.01, poll_interval)
        self.main_last_seq: int | None = None
        self._auth_alerted = False
        self._failures = 0
        self._poll_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            # Snapshot the cursor before returning so messages created after startup are new.
            await self.poll_once()
            if self._task is None:
                self._task = asyncio.create_task(self._run(), name="muse-watcher")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while True:
            ceiling = max(60.0, self.poll_interval)
            delay = min(ceiling, self.poll_interval * 2**self._failures)
            await asyncio.sleep(delay)
            await self.poll_once()

    async def _load_cursor(self) -> int:
        stored = await self.store.get_kv(_CURSOR_KEY)
        if stored is not None:
            with suppress(ValueError):
                seq = int(stored)
                if seq >= 0:
                    return seq
        latest = await self.muse.get_history(session_id=None, limit=1)
        seq = max((msg.seq for msg in latest), default=0)
        await self.store.set_kv(_CURSOR_KEY, str(seq))
        return seq

    async def poll_once(self) -> None:
        async with self._poll_lock:
            try:
                if self.main_last_seq is None:
                    self.main_last_seq = await self._load_cursor()
                messages = await self.muse.poll_main_events(self.main_last_seq)
                for msg in sorted(messages, key=lambda item: item.seq):
                    if msg.seq <= self.main_last_seq:
                        continue
                    if await self.store.mark_event_handled(
                        f"main:seq:{msg.seq}", origin_channel="watcher"
                    ):
                        await self.on_proactive_message(msg)
                    await self.store.set_kv(_CURSOR_KEY, str(msg.seq))
                    self.main_last_seq = msg.seq

                for approval in await self.muse.list_pending_approvals():
                    if await self.store.mark_event_handled(
                        f"approval:{approval.approval_id}", origin_channel="watcher"
                    ):
                        await self.on_approval(approval)
            except MuseAuthError as exc:
                self._failures = min(6, self._failures + 1)
                if not self._auth_alerted:
                    self._auth_alerted = True
                    try:
                        await self.on_auth_error(str(exc))
                    except Exception as error:
                        _LOG.warning("Muse auth alert failed (%s)", type(error).__name__)
            except Exception as exc:
                self._failures = min(6, self._failures + 1)
                _LOG.warning("Muse watcher will retry (%s)", type(exc).__name__)
            else:
                self._auth_alerted = False
                self._failures = 0
