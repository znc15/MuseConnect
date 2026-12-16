"""SQLite state persistence for MuseConnect."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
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

CREATE INDEX IF NOT EXISTS idx_handled_events_created ON handled_events(created_at);

CREATE TABLE IF NOT EXISTS group_chats (
    group_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    orchestration_mode TEXT NOT NULL DEFAULT 'mention_or_all',
    reply_strategy TEXT NOT NULL DEFAULT 'sequential',
    max_auto_rounds INTEGER NOT NULL DEFAULT 1,
    moderator_member_id TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_members (
    member_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES group_chats(group_id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role_prompt TEXT NOT NULL DEFAULT '',
    muse_session_id TEXT,
    accent_color TEXT NOT NULL DEFAULT 'teal',
    sort_order INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    auto_reply INTEGER NOT NULL DEFAULT 1,
    last_synced_msg_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(group_id, account_id)
);

CREATE TABLE IF NOT EXISTS group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL REFERENCES group_chats(group_id) ON DELETE CASCADE,
    round_id TEXT NOT NULL DEFAULT '',
    sender_type TEXT NOT NULL,
    sender_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL,
    account_id TEXT,
    member_id TEXT,
    accent_color TEXT,
    text TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    mentioned_member_ids_json TEXT NOT NULL DEFAULT '[]',
    source_binding_id TEXT,
    source_channel TEXT,
    is_summary INTEGER NOT NULL DEFAULT 0,
    deliveries_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_messages_group_id ON group_messages(group_id, id DESC);

CREATE TABLE IF NOT EXISTS group_output_bindings (
    binding_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES group_chats(group_id) ON DELETE CASCADE,
    route_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    scope TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    thread_id TEXT,
    label TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_mode TEXT NOT NULL DEFAULT 'all_bot_replies',
    include_user_messages INTEGER NOT NULL DEFAULT 0,
    include_attachments INTEGER NOT NULL DEFAULT 1,
    inbound_enabled INTEGER NOT NULL DEFAULT 1,
    inbound_trigger TEXT NOT NULL DEFAULT 'mention_or_prefix',
    inbound_prefix TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(group_id, route_id)
);
CREATE INDEX IF NOT EXISTS idx_group_outputs_route ON group_output_bindings(route_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_group_inbound_route
    ON group_output_bindings(route_id) WHERE enabled = 1 AND inbound_enabled = 1;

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

SCHEMA_VERSION = 1
_ACTIVITY_LIMIT = 1000
_ACTIVITY_PRUNE_BATCH = 64
_MIGRATION_INDEXES = {
    1: (
        "CREATE INDEX IF NOT EXISTS idx_group_members_account ON group_members(account_id)",
        "CREATE INDEX IF NOT EXISTS idx_session_bindings_muse_session"
        " ON session_bindings(muse_session_id)",
        "CREATE INDEX IF NOT EXISTS idx_session_bindings_updated"
        " ON session_bindings(updated_at DESC)",
    ),
}


class StateStore:
    """Async SQLite state store with in-process event pub/sub for SSE."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._until_prune = 1
        self._activity_pending = 0
        self._subscribers: set[asyncio.Queue[ActivityEvent]] = set()

    async def initialize(self, *, read_only: bool = False) -> None:
        if read_only:
            self._conn = await aiosqlite.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
            await self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.row_factory = aiosqlite.Row
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        if str(self.db_path) != ":memory:":
            await self._conn.executescript(
                "PRAGMA busy_timeout=5000; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"
            )
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.executescript(SCHEMA_SQL)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        cursor = await self.conn.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        version = int(row[0]) if row is not None else 0
        while version < SCHEMA_VERSION:
            target = version + 1
            for statement in _MIGRATION_INDEXES.get(target, ()):
                await self.conn.execute(statement)
            await self.conn.execute(f"PRAGMA user_version = {target}")
            version = target

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("StateStore is not initialized")
        return self._conn

    async def ping(self) -> None:
        async with self._lock:
            cursor = await self.conn.execute("SELECT 1")
            row = await cursor.fetchone()
        if row is None or row[0] != 1:
            raise RuntimeError("database ping failed")

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialize a unit of work with other users of the shared connection."""
        async with self._lock:
            try:
                yield self.conn
                if self.conn.in_transaction:
                    await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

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
        async with self.transaction() as db:
            self._until_prune -= 1
            if self._until_prune <= 0:
                await self._prune_handled_events(30, 50000)
                self._until_prune = 256
            cursor = await db.execute(
                "INSERT OR IGNORE INTO handled_events (event_key, origin_channel, created_at) VALUES (?, ?, ?)",
                (event_key, origin_channel, now),
            )
            return cursor.rowcount > 0

    async def prune_handled_events(self, keep_days: int = 30, max_rows: int = 50000) -> None:
        async with self.transaction():
            await self._prune_handled_events(keep_days, max_rows)

    async def _prune_handled_events(self, keep_days: int, max_rows: int) -> None:
        cutoff = (utc_now() - timedelta(days=keep_days)).isoformat()
        await self.conn.execute("DELETE FROM handled_events WHERE created_at < ?", (cutoff,))
        await self.conn.execute(
            """DELETE FROM handled_events WHERE rowid IN (
                SELECT rowid FROM handled_events ORDER BY created_at DESC, rowid DESC
                LIMIT -1 OFFSET ?
            )""",
            (max_rows,),
        )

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
            self._activity_pending += 1
            # Batch the bounded-table trim instead of deleting on every insert.
            if self._activity_pending >= _ACTIVITY_PRUNE_BATCH:
                await self._prune_activity()
            await self.conn.commit()

        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    async def _prune_activity(self) -> None:
        await self.conn.execute(
            """
            DELETE FROM activity_events
            WHERE id NOT IN (SELECT id FROM activity_events ORDER BY id DESC LIMIT ?)
            """,
            (_ACTIVITY_LIMIT,),
        )
        self._activity_pending = 0

    @staticmethod
    def _activity_from_row(row: aiosqlite.Row) -> ActivityEvent:
        return ActivityEvent(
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

    async def list_activities(self, limit: int = 100) -> list[ActivityEvent]:
        async with self._lock:
            if self._activity_pending:
                await self._prune_activity()
                await self.conn.commit()
            cursor = await self.conn.execute(
                "SELECT * FROM activity_events ORDER BY id DESC LIMIT ?", (limit,)
            )
            rows = await cursor.fetchall()
        events = [self._activity_from_row(row) for row in rows]
        events.reverse()
        return events

    async def query_activities(
        self,
        *,
        limit: int = 30,
        offset: int = 0,
        kind: str | None = None,
        level: str | None = None,
        channel: str | None = None,
        query: str | None = None,
        since_iso: str | None = None,
    ) -> tuple[list[ActivityEvent], int, int, int]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind and kind != "all":
            if kind == "error":
                clauses.append("level = 'error'")
            else:
                clauses.append("kind = ?")
                params.append(kind)
        if level and level != "all":
            if level == "issues":
                clauses.append("level IN ('error', 'warn')")
            else:
                clauses.append("level = ?")
                params.append(level)
        if channel and channel != "all":
            escaped_ch = channel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("(channel = ? OR metadata_json LIKE ? ESCAPE '\\')")
            params.extend([channel, f'%"{escaped_ch}"%'])
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(since_iso)
        if query and (needle := query.strip().lower()):
            escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            clauses.append(
                "("
                "LOWER(title) LIKE ? ESCAPE '\\' OR "
                "LOWER(detail) LIKE ? ESCAPE '\\' OR "
                "LOWER(channel) LIKE ? ESCAPE '\\' OR "
                "LOWER(COALESCE(session_id, '')) LIKE ? ESCAPE '\\' OR "
                "LOWER(metadata_json) LIKE ? ESCAPE '\\'"
                ")"
            )
            params.extend([pattern] * 5)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._lock:
            if self._activity_pending:
                await self._prune_activity()
                await self.conn.commit()
            count_cur = await self.conn.execute(
                "SELECT COUNT(*), "
                "COALESCE(SUM(CASE WHEN level = 'error' THEN 1 ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN level = 'warn' THEN 1 ELSE 0 END), 0) "
                f"FROM activity_events{where_sql}",
                params,
            )
            counts = await count_cur.fetchone()
            total = int(counts[0]) if counts else 0
            errors = int(counts[1]) if counts else 0
            warnings = int(counts[2]) if counts else 0
            page_cur = await self.conn.execute(
                f"SELECT * FROM activity_events{where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            )
            rows = await page_cur.fetchall()
        return [self._activity_from_row(row) for row in rows], total, errors, warnings

    def subscribe_activities(self) -> asyncio.Queue[ActivityEvent]:
        q: asyncio.Queue[ActivityEvent] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe_activities(self, q: asyncio.Queue[ActivityEvent]) -> None:
        self._subscribers.discard(q)
