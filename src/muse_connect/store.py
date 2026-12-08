"""SQLite state persistence for MuseConnect."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

from muse_connect.models import (
    ActivityEvent,
    ChannelType,
    ChatScope,
    SessionBinding,
    VoiceMode,
    utc_now,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session_bindings (
    conversation_key TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    muse_session_id TEXT,
    muse_session_title TEXT NOT NULL DEFAULT 'Main Chat',
    voice_mode TEXT NOT NULL DEFAULT 'auto',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handled_events (
    event_key TEXT PRIMARY KEY,
    origin_channel TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    channel TEXT,
    session_id TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_events(id DESC);
"""


class StateStore:
    """Async SQLite state store with in-process event pub/sub for SSE."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._subscribers: set[asyncio.Queue[ActivityEvent]] = set()

    async def initialize(self, *, read_only: bool = False) -> None:
        if read_only:
            self._conn = await aiosqlite.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
            self._conn.row_factory = aiosqlite.Row
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("StateStore is not initialized")
        return self._conn

    @staticmethod
    def make_conversation_key(channel: ChannelType, scope: ChatScope, chat_id: str) -> str:
        return f"{channel.value}:{scope.value}:{chat_id}"

    async def get_binding(self, conversation_key: str) -> SessionBinding | None:
        async with self._lock:
            cursor = await self.conn.execute(
                "SELECT * FROM session_bindings WHERE conversation_key = ?",
                (conversation_key,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return SessionBinding(
            conversation_key=row["conversation_key"],
            channel=ChannelType(row["channel"]),
            chat_id=row["chat_id"],
            scope=ChatScope(row["scope"]),
            muse_session_id=row["muse_session_id"],
            muse_session_title=row["muse_session_title"],
            voice_mode=VoiceMode(row["voice_mode"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    async def upsert_binding(self, binding: SessionBinding) -> SessionBinding:
        binding.updated_at = utc_now()
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO session_bindings (
                    conversation_key, channel, chat_id, scope,
                    muse_session_id, muse_session_title, voice_mode, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_key) DO UPDATE SET
                    muse_session_id = excluded.muse_session_id,
                    muse_session_title = excluded.muse_session_title,
                    voice_mode = excluded.voice_mode,
                    updated_at = excluded.updated_at
                """,
                (
                    binding.conversation_key,
                    binding.channel.value,
                    binding.chat_id,
                    binding.scope.value,
                    binding.muse_session_id,
                    binding.muse_session_title,
                    binding.voice_mode.value,
                    binding.updated_at.isoformat(),
                ),
            )
            await self.conn.commit()
        return binding

    async def list_bindings(self) -> list[SessionBinding]:
        async with self._lock:
            cursor = await self.conn.execute(
                "SELECT * FROM session_bindings ORDER BY updated_at DESC"
            )
            rows = await cursor.fetchall()
        return [
            SessionBinding(
                conversation_key=row["conversation_key"],
                channel=ChannelType(row["channel"]),
                chat_id=row["chat_id"],
                scope=ChatScope(row["scope"]),
                muse_session_id=row["muse_session_id"],
                muse_session_title=row["muse_session_title"],
                voice_mode=VoiceMode(row["voice_mode"]),
                updated_at=datetime.fromisoformat(row["updated_at"]),
            )
            for row in rows
        ]

    async def get_kv(self, key: str, default: str | None = None) -> str | None:
        async with self._lock:
            cursor = await self.conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,))
            row = await cursor.fetchone()
        return row["value"] if row is not None else default

    async def set_kv(self, key: str, value: str) -> None:
        now = utc_now().isoformat()
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            await self.conn.commit()

    async def mark_event_handled(self, event_key: str, origin_channel: str = "") -> bool:
        """Returns True if newly marked, False if already handled (dedup)."""
        now = utc_now().isoformat()
        async with self._lock:
            cursor = await self.conn.execute(
                "INSERT OR IGNORE INTO handled_events (event_key, origin_channel, created_at) VALUES (?, ?, ?)",
                (event_key, origin_channel, now),
            )
            await self.conn.commit()
            return cursor.rowcount > 0

    async def is_event_handled(self, event_key: str) -> bool:
        async with self._lock:
            cursor = await self.conn.execute(
                "SELECT 1 FROM handled_events WHERE event_key = ?", (event_key,)
            )
            row = await cursor.fetchone()
        return row is not None

    async def record_activity(
        self,
        *,
        level: str = "info",
        kind: str = "system",
        title: str,
        detail: str = "",
        channel: str | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ActivityEvent:
        event = ActivityEvent(
            level=level,  # type: ignore[arg-type]
            kind=kind,
            title=title,
            detail=detail,
            channel=channel,
            session_id=session_id,
            metadata=metadata or {},
            created_at=utc_now(),
        )
        async with self._lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO activity_events (
                    level, kind, title, detail, channel, session_id, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.level,
                    event.kind,
                    event.title,
                    event.detail,
                    event.channel,
                    event.session_id,
                    json.dumps(event.metadata, ensure_ascii=False),
                    event.created_at.isoformat(),
                ),
            )
            event.id = cursor.lastrowid
            # Keep table bounded to latest 1000 rows
            await self.conn.execute(
                """
                DELETE FROM activity_events
                WHERE id NOT IN (SELECT id FROM activity_events ORDER BY id DESC LIMIT 1000)
                """
            )
            await self.conn.commit()

        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    async def list_activities(self, limit: int = 100) -> list[ActivityEvent]:
        async with self._lock:
            cursor = await self.conn.execute(
                "SELECT * FROM activity_events ORDER BY id DESC LIMIT ?", (limit,)
            )
            rows = await cursor.fetchall()
        events = [
            ActivityEvent(
                id=row["id"],
                level=row["level"],
                kind=row["kind"],
                title=row["title"],
                detail=row["detail"],
                channel=row["channel"],
                session_id=row["session_id"],
                metadata=json.loads(row["metadata_json"] or "{}"),
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]
        events.reverse()
        return events

    def subscribe_activities(self) -> asyncio.Queue[ActivityEvent]:
        q: asyncio.Queue[ActivityEvent] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe_activities(self, q: asyncio.Queue[ActivityEvent]) -> None:
        self._subscribers.discard(q)
