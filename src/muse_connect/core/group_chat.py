"""Persistent multi-account discussions and bidirectional IM bindings."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import quote
from uuid import uuid4

import aiosqlite
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from muse_connect.core.push import make_route_id, normalize_push_route
from muse_connect.models import Attachment, ChannelType, ChatScope, InboundMessage, utc_now

if TYPE_CHECKING:
    from muse_connect.web.accounts import AccountManager
    from muse_connect.web.app import AppContext

logger = logging.getLogger(__name__)
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Event = dict[str, Any]
BUSY = "当前群聊正在讨论中，请等待完成或先点击停止。"


class GroupSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    description: str = ""
    orchestration_mode: Literal["mention_or_all", "round_robin", "moderator"] = "mention_or_all"
    reply_strategy: Literal["sequential", "parallel"] = "sequential"
    max_auto_rounds: int = Field(1, ge=1, le=5)
    moderator_member_id: str | None = None
    archived: bool = False


class MemberSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: Name
    display_name: Name
    role_prompt: str = ""
    accent_color: str = "teal"
    sort_order: int = 0
    enabled: bool = True
    auto_reply: bool = True


class GroupMember(MemberSettings):
    member_id: str
    group_id: str
    muse_session_id: str | None = None
    last_synced_msg_id: int = 0
    created_at: str


class OutputSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: ChannelType
    scope: ChatScope = ChatScope.PRIVATE
    chat_id: Name
    thread_id: str | None = None
    label: str = ""
    enabled: bool = True
    sync_mode: Literal["all_bot_replies", "final_summary_only", "manual_push"] = "all_bot_replies"
    include_user_messages: bool = False
    include_attachments: bool = True
    inbound_enabled: bool = True
    inbound_trigger: Literal["always", "mention_or_prefix"] = "mention_or_prefix"
    inbound_prefix: str = ""


class GroupOutputBinding(OutputSettings):
    binding_id: str
    group_id: str
    route_id: str
    created_at: str


class GroupChat(GroupSettings):
    group_id: str
    created_at: str
    updated_at: str
    members: list[GroupMember] = Field(default_factory=list)
    outputs: list[GroupOutputBinding] = Field(default_factory=list)
    active_round_id: str | None = None
    running: bool = False
    thinking_member_ids: list[str] = Field(default_factory=list)
    last_message_preview: str = ""
    last_message_at: str | None = None


class Delivery(BaseModel):
    delivery_id: str = Field(default_factory=lambda: uuid4().hex)
    binding_id: str
    route_id: str = ""
    channel: str = ""
    scope: str = ""
    chat_id: str = ""
    label: str = ""
    ok: bool
    error: str | None = None
    delivered_at: str = ""
    created_at: str = ""


class GroupMessage(BaseModel):
    id: int = 0
    group_id: str
    round_id: str
    sender_type: Literal["user", "im_user", "bot"]
    sender_id: str = ""
    sender_name: str
    account_id: str | None = None
    member_id: str | None = None
    accent_color: str | None = None
    text: str
    attachments: list[Attachment] = Field(default_factory=list)
    mentioned_member_ids: list[str] = Field(default_factory=list)
    source_binding_id: str | None = None
    source_channel: str | None = None
    is_summary: bool = False
    deliveries: list[Delivery] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: utc_now().isoformat())

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> GroupMessage:
        data = dict(row)
        for key in ("attachments", "mentioned_member_ids", "deliveries"):
            data[key] = json.loads(data.pop(key + "_json"))
        return cls.model_validate(data)

    def public(self) -> dict:
        data = self.model_dump(mode="json", exclude={"attachments"})
        files = []
        for item in self.attachments:
            file = item.model_dump(
                mode="json", include={"kind", "filename", "mime_type", "size_bytes", "url"}
            )
            if item.local_path:
                file["url"] = "/api/media/" + quote(Path(item.local_path).name, safe="")
                if self.account_id:
                    file["url"] += "?account=" + quote(self.account_id, safe="")
            files.append(file)
        return {**data, "attachments": files}


async def _one(db: aiosqlite.Connection, sql: str, *params) -> sqlite3.Row | None:
    async with db.execute(sql, params) as cursor:
        return await cursor.fetchone()


async def _insert(db: aiosqlite.Connection, table: str, values: dict) -> int:
    # All column names come from validated model dumps, never request keys.
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = await db.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )
    return cursor.lastrowid


async def _update(db: aiosqlite.Connection, table: str, values: dict, where: str, *params) -> None:
    columns = ", ".join(f"{key} = ?" for key in values)
    await db.execute(f"UPDATE {table} SET {columns} WHERE {where}", (*values.values(), *params))


def _patch(model, current: BaseModel, patch: dict):
    values = current.model_dump(include=set(model.model_fields))
    try:
        return model.model_validate(values | patch)
    except ValidationError as exc:
        raise HTTPException(422, "请检查群聊设置。") from exc


def _find(items, key: str, value: str):
    for item in items:
        if getattr(item, key) == value:
            return item
    raise HTTPException(404, "群成员或输出绑定不存在。")


class GroupChatManager:
    """One manager per service store. Account-specific stores never own group state."""

    def __init__(self, accounts: AccountManager, service_context: AppContext):
        self.accounts = accounts
        self.service = service_context
        self.store = service_context.store
        self._tasks: dict[str, asyncio.Task] = {}
        self._rounds: dict[str, str] = {}
        self._thinking: dict[str, set[str]] = defaultdict(set)
        self._subscribers: dict[str, set[asyncio.Queue[Event]]] = defaultdict(set)

    async def initialize(self) -> None:
        self.accounts.group_account_in_use = self.account_in_use
        self.accounts.group_inbound = self.handle_inbound
        self.service.router.group_inbound = self.handle_inbound

    async def close(self) -> None:
        self.service.router.group_inbound = None
        self.accounts.group_inbound = None
        self.accounts.group_account_in_use = None
        await asyncio.gather(*(self.stop_round(gid) for gid in list(self._tasks)))
        self._subscribers.clear()

    def subscribe(self, group_id: str) -> asyncio.Queue[Event]:
        q = asyncio.Queue(maxsize=200)
        self._subscribers[group_id].add(q)
        return q

    def unsubscribe(self, group_id: str, q: asyncio.Queue[Event]) -> None:
        queues = self._subscribers.get(group_id)
        if queues:
            queues.discard(q)
            if not queues:
                del self._subscribers[group_id]

    def _emit(self, group_id: str, kind: str, **data) -> None:
        event = {"type": kind, "group_id": group_id, **data}
        for q in self._subscribers.get(group_id, ()):
            if q.full():
                q.get_nowait()
            q.put_nowait(event)

    async def account_in_use(self, account_id: str) -> bool:
        async with self.store.transaction() as db:
            return bool(
                await _one(db, "SELECT 1 FROM group_members WHERE account_id=?", account_id)
            )

    def _idle(self, group_id: str) -> None:
        if group_id in self._tasks:
            raise HTTPException(409, BUSY)

    async def _groups(self, db, group_id=None, include_archived=True) -> list[GroupChat]:
        where = "WHERE group_id=?" if group_id is not None else ""
        params = (group_id,) if group_id is not None else ()
        visible = "" if include_archived else "WHERE archived=0"
        rows = await db.execute_fetchall(
            f"SELECT * FROM group_chats {where or visible} ORDER BY updated_at DESC", params
        )
        groups = {row["group_id"]: GroupChat(**row) for row in rows}
        for group in groups.values():
            group.active_round_id = self._rounds.get(group.group_id)
            group.running = group.active_round_id is not None
            group.thinking_member_ids = sorted(self._thinking.get(group.group_id, ()))
        if group_id is not None:
            related = "WHERE group_id=?"
            related_params: tuple[Any, ...] = (group_id,)
        elif include_archived:
            related = ""
            related_params = ()
        else:
            related = "WHERE group_id IN (SELECT group_id FROM group_chats WHERE archived=0)"
            related_params = ()
        for row in await db.execute_fetchall(
            f"SELECT * FROM group_members {related} ORDER BY sort_order, rowid", related_params
        ):
            if group := groups.get(row["group_id"]):
                group.members.append(GroupMember(**row))
        for row in await db.execute_fetchall(
            f"SELECT * FROM group_output_bindings {related} ORDER BY rowid", related_params
        ):
            if group := groups.get(row["group_id"]):
                group.outputs.append(GroupOutputBinding(**row))
        if groups:
            latest_filter = ""
            latest_params: tuple[Any, ...] = ()
            if group_id is not None:
                latest_filter = "WHERE group_id=?"
                latest_params = (group_id,)
            elif not include_archived:
                latest_filter = (
                    "WHERE group_id IN (SELECT group_id FROM group_chats WHERE archived=0)"
                )
            latest_sql = f"""SELECT m.group_id, m.sender_name, m.text, m.created_at
                   FROM group_messages m
                   JOIN (
                       SELECT group_id, MAX(id) AS max_id
                       FROM group_messages
                       {latest_filter}
                       GROUP BY group_id
                   ) latest ON m.group_id = latest.group_id AND m.id = latest.max_id"""
            for row in await db.execute_fetchall(latest_sql, latest_params):
                if group := groups.get(row["group_id"]):
                    body = (row["text"] or "").strip()
                    snippet = f"{row['sender_name']}: {body}" if body else f"{row['sender_name']}: [附件]"
                    group.last_message_preview = snippet[:120]
                    group.last_message_at = row["created_at"]
        return list(groups.values())

    async def _group(self, db, group_id: str) -> GroupChat:
        groups = await self._groups(db, group_id)
        if not groups:
            raise HTTPException(404, "群聊不存在。")
        return groups[0]

    async def get_group(self, group_id: str) -> GroupChat:
        async with self.store.transaction() as db:
            return await self._group(db, group_id)

    async def list_groups(self, include_archived: bool = False) -> list[GroupChat]:
        async with self.store.transaction() as db:
            return await self._groups(db, include_archived=include_archived)

    async def create_group(self, settings: GroupSettings) -> GroupChat:
        if settings.moderator_member_id:
            raise HTTPException(422, "请先添加主持人。")
        now = utc_now().isoformat()
        values = dict(**settings.model_dump(), group_id=uuid4().hex, created_at=now, updated_at=now)
        async with self.store.transaction() as db:
            await _insert(db, "group_chats", values)
        return GroupChat(**values)

    async def update_group(self, group_id: str, patch: dict) -> GroupChat:
        async with self.store.transaction() as db:
            self._idle(group_id)
            group = await self._group(db, group_id)
            settings = _patch(GroupSettings, group, patch)
            if settings.moderator_member_id:
                _find(group.members, "member_id", settings.moderator_member_id)
            await _update(db, "group_chats", settings.model_dump(), "group_id=?", group_id)
            updated = await self._refresh(db, group_id)
        self._emit(group_id, "group_updated")
        return updated

    async def _refresh(self, db, group_id):
        await db.execute(
            "UPDATE group_chats SET updated_at=? WHERE group_id=?",
            (utc_now().isoformat(), group_id),
        )
        return await self._group(db, group_id)

    async def delete_group(self, group_id: str) -> None:
        async with self.store.transaction() as db:
            self._idle(group_id)
            cursor = await db.execute("DELETE FROM group_chats WHERE group_id=?", (group_id,))
            if not cursor.rowcount:
                raise HTTPException(404, "群聊不存在。")
        self._emit(group_id, "group_updated", deleted=True)

    async def add_member(self, group_id: str, settings: MemberSettings) -> GroupChat:
        # Hold the account lease until the membership is committed, closing the removal race.
        async with self.accounts.use(settings.account_id), self.store.transaction() as db:
            self._idle(group_id)
            group = await self._group(db, group_id)
            if any(m.account_id == settings.account_id for m in group.members):
                raise HTTPException(409, "该账号已加入群聊。")
            member = GroupMember(
                **settings.model_dump(),
                group_id=group_id,
                member_id=uuid4().hex,
                created_at=utc_now().isoformat(),
            )
            await _insert(db, "group_members", member.model_dump())
            updated = await self._refresh(db, group_id)
        self._emit(group_id, "group_updated")
        return updated

    async def update_member(self, group_id: str, member_id: str, patch: dict) -> GroupChat:
        async with self.store.transaction() as db:
            self._idle(group_id)
            group = await self._group(db, group_id)
            current = _find(group.members, "member_id", member_id)
            settings = _patch(MemberSettings, current, patch)
            if settings.account_id != current.account_id:
                raise HTTPException(422, "请移除成员后重新添加账号。")
            await _update(db, "group_members", settings.model_dump(), "member_id=?", member_id)
            updated = await self._refresh(db, group_id)
        self._emit(group_id, "group_updated")
        return updated

    async def remove_member(self, group_id: str, member_id: str) -> GroupChat:
        async with self.store.transaction() as db:
            self._idle(group_id)
            group = await self._group(db, group_id)
            _find(group.members, "member_id", member_id)
            await db.execute("DELETE FROM group_members WHERE member_id=?", (member_id,))
            if group.moderator_member_id == member_id:
                await db.execute(
                    "UPDATE group_chats SET moderator_member_id=NULL WHERE group_id=?", (group_id,)
                )
            updated = await self._refresh(db, group_id)
        self._emit(group_id, "group_updated")
        return updated

    async def save_output(
        self, group_id: str, data: dict, binding_id: str | None = None
    ) -> tuple[GroupOutputBinding, GroupChat]:
        async with self.store.transaction() as db:
            self._idle(group_id)
            group = await self._group(db, group_id)
            current = _find(group.outputs, "binding_id", binding_id) if binding_id else None
            if current:
                data = current.model_dump(include=set(OutputSettings.model_fields)) | data
            try:
                route = normalize_push_route(data)
                # Candidate payloads may carry route_id or source. Always derive route_id from the target.
                data = {k: v for k, v in data.items() if k not in {"route_id", "source"}}
                settings = OutputSettings.model_validate(
                    {**data, **route.model_dump(exclude={"route_id"})}
                )
            except ValueError as exc:
                raise HTTPException(
                    422, "请检查输出设置。" if isinstance(exc, ValidationError) else str(exc)
                ) from exc
            values = dict(**settings.model_dump(), route_id=route.route_id)
            output = GroupOutputBinding(
                **values,
                group_id=group_id,
                binding_id=binding_id or uuid4().hex,
                created_at=current.created_at if current else utc_now().isoformat(),
            )
            if any(
                o.route_id == output.route_id and o.binding_id != binding_id for o in group.outputs
            ):
                raise HTTPException(409, "此群聊已绑定该目标。")
            try:
                if current:
                    await _update(db, "group_output_bindings", values, "binding_id=?", binding_id)
                else:
                    await _insert(db, "group_output_bindings", output.model_dump())
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "该目标已开启其他网页群聊的双向同步。") from exc
            updated = await self._refresh(db, group_id)
        self._emit(group_id, "group_updated")
        return output, updated

    async def remove_output(self, group_id: str, binding_id: str) -> GroupChat:
        async with self.store.transaction() as db:
            self._idle(group_id)
            cursor = await db.execute(
                "DELETE FROM group_output_bindings WHERE group_id=? AND binding_id=?",
                (group_id, binding_id),
            )
            if not cursor.rowcount:
                raise HTTPException(404, "输出绑定不存在。")
            updated = await self._refresh(db, group_id)
        self._emit(group_id, "group_updated")
        return updated

    async def messages(self, group_id: str, limit: int, before_id: int | None = None) -> dict:
        async with self.store.transaction() as db:
            if not await _one(db, "SELECT 1 FROM group_chats WHERE group_id=?", group_id):
                raise HTTPException(404, "群聊不存在。")
            rows = await db.execute_fetchall(
                """SELECT * FROM group_messages WHERE group_id=? AND (? IS NULL OR id<?)
                   ORDER BY id DESC LIMIT ?""",
                (group_id, before_id, before_id, limit + 1),
            )
        return {
            "group_id": group_id,
            "messages": [GroupMessage.from_row(r).public() for r in reversed(rows[:limit])],
            "has_more": len(rows) > limit,
        }

    async def _save_message(self, db, message: GroupMessage) -> None:
        data = message.model_dump(mode="json", exclude={"id", "deliveries"})
        for key in ("attachments", "mentioned_member_ids"):
            data[key + "_json"] = json.dumps(data.pop(key), ensure_ascii=False)
        message.id = await _insert(db, "group_messages", data)
        await db.execute(
            "UPDATE group_chats SET updated_at=? WHERE group_id=?",
            (message.created_at, message.group_id),
        )
        if message.member_id:
            await db.execute(
                "UPDATE group_members SET last_synced_msg_id=? WHERE member_id=?",
                (message.id, message.member_id),
            )

    @staticmethod
    def _mentions(group: GroupChat, text: str, ids: list[str]) -> list[str]:
        selected = set(ids)
        if selected - {m.member_id for m in group.members}:
            raise HTTPException(422, "提及的成员不在此群聊中。")
        names = sorted({m.display_name for m in group.members}, key=len, reverse=True)
        if names:
            pattern = r"(?<![\w@])@(" + "|".join(map(re.escape, names)) + r")(?![a-zA-Z0-9_])"
            matched = set(re.findall(pattern, text))
            selected.update(m.member_id for m in group.members if m.display_name in matched)
        return [m.member_id for m in group.members if m.member_id in selected]

    @staticmethod
    def _plan(group: GroupChat, mentions: list[str]) -> list[list[GroupMember]]:
        enabled = [m for m in group.members if m.enabled]
        active = [m for m in enabled if m.auto_reply]
        first = [m for m in enabled if m.member_id in mentions] if mentions else active
        if group.orchestration_mode == "round_robin":
            return [first] + [active] * (group.max_auto_rounds - 1)
        if group.orchestration_mode == "moderator" and enabled:
            moderator = next(
                (m for m in enabled if m.member_id == group.moderator_member_id), enabled[0]
            )
            return [[m for m in active if m != moderator], [moderator]]
        return [first]

    async def send_message(
        self,
        group_id: str,
        text: str,
        mentioned_member_ids: list[str] | None = None,
        attachments: list[Attachment] | None = None,
        *,
        source: GroupOutputBinding | None = None,
        sender_id: str = "",
        sender_name: str = "用户",
    ) -> dict:
        if not text.strip() and not attachments:
            raise HTTPException(400, "请输入消息或添加附件。")
        async with self.store.transaction() as db:
            self._idle(group_id)
            group = await self._group(db, group_id)
            if group.archived:
                raise HTTPException(409, "请先恢复已归档的群聊。")
            if source and source not in group.outputs:
                raise HTTPException(409, "输出绑定已更改。")
            mentions = self._mentions(group, text, mentioned_member_ids or [])
            plan = self._plan(group, mentions)
            triggered = list(dict.fromkeys(m.member_id for stage in plan for m in stage))
            message = GroupMessage(
                group_id=group_id,
                round_id=uuid4().hex,
                sender_type="im_user" if source else "user",
                sender_id=sender_id,
                sender_name=sender_name,
                text=text.strip(),
                mentioned_member_ids=mentions,
                attachments=attachments or [],
                source_binding_id=source.binding_id if source else None,
                source_channel=source.channel.value if source else None,
            )
            await self._save_message(db, message)

        self._rounds[group_id] = message.round_id
        self._emit(group_id, "message", message=message.public(), round_id=message.round_id)
        self._emit(
            group_id, "round_started", round_id=message.round_id, triggered_member_ids=triggered
        )
        task = asyncio.create_task(self._run(group, message, plan))
        self._tasks[group_id] = task
        # A task cancelled before its first instruction never enters a coroutine finally block.
        task.add_done_callback(lambda done: self._finished(group_id, done))
        return {
            "message": message.public(),
            "round_id": message.round_id,
            "triggered_member_ids": triggered,
        }

    def _finished(self, group_id: str, task: asyncio.Task) -> None:
        if self._tasks.get(group_id) is not task:
            return
        del self._tasks[group_id]
        self._thinking.pop(group_id, None)
        self._emit(
            group_id,
            "round_finished",
            round_id=self._rounds.pop(group_id),
            stopped=task.cancelled(),
        )
        if not task.cancelled() and (error := task.exception()):
            logger.error("Group round failed: %s", group_id, exc_info=error)

    async def stop_round(self, group_id: str) -> bool:
        task = self._tasks.get(group_id)
        if not task:
            return False
        stopped = task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self._finished(group_id, task)
        return stopped

    async def _run(
        self, group: GroupChat, trigger: GroupMessage, plan: list[list[GroupMember]]
    ) -> None:
        await self._sync(group, trigger)
        last = None
        moderator = group.orchestration_mode == "moderator"
        sent_attachments: set[str] = set()

        def attachments_for(member: GroupMember, summary: bool) -> list[Attachment] | None:
            if summary or not trigger.attachments or member.member_id in sent_attachments:
                return None
            sent_attachments.add(member.member_id)
            return trigger.attachments

        for index, members in enumerate(plan):
            summary = moderator and index == 1
            if group.reply_strategy == "parallel" and group.orchestration_mode != "round_robin":
                requests = [
                    (
                        member,
                        attachments_for(member, summary),
                    )
                    for member in members
                ]
                results = await asyncio.gather(
                    *(
                        self._turn(
                            group,
                            member,
                            trigger,
                            summary,
                            None if summary else trigger.id,
                            attachments=attachments,
                        )
                        for member, attachments in requests
                    )
                )
                last = max((m for m in results if m), key=lambda m: m.id, default=last)
            else:
                for member in members:
                    await asyncio.sleep(0)
                    result = await self._turn(
                        group,
                        member,
                        trigger,
                        summary,
                        attachments=attachments_for(member, summary),
                    )
                    last = result or last
        if last and not moderator:
            await self._deliver(
                last, [o for o in group.outputs if o.sync_mode == "final_summary_only"]
            )

    async def _prompt(
        self, group: GroupChat, member: GroupMember, summary: bool, cutoff: int | None
    ) -> str:
        async with self.store.transaction() as db:
            rows = await db.execute_fetchall(
                """SELECT sender_name, text, attachments_json FROM group_messages
                WHERE group_id=? AND id>? AND member_id IS NOT ? AND (? IS NULL OR id<=?)
                ORDER BY id""",
                (group.group_id, member.last_synced_msg_id, member.member_id, cutoff, cutoff),
            )
        lines = [f"群聊：{group.name}\n你的名字：{member.display_name}"]
        if member.role_prompt:
            lines.append(f"角色：{member.role_prompt}")
        lines.append("以下是群聊新增消息：")
        for row in rows:
            files = " ".join(
                f"[附件：{a['filename']}]" for a in json.loads(row["attachments_json"])
            )
            lines.append(f"[{row['sender_name']}] {row['text']} {files}".rstrip())
        lines.append("请以你的群成员身份直接回复，不要复述提示、身份或添加发言前缀。")
        if summary:
            lines.append("请作为主持人总结讨论，综合各方观点并给出结论。")
        return "\n".join(lines)

    async def _turn(
        self,
        group: GroupChat,
        member: GroupMember,
        trigger: GroupMessage,
        summary: bool,
        cutoff: int | None = None,
        *,
        attachments: list[Attachment] | None = None,
    ) -> GroupMessage | None:
        gid, mid = group.group_id, member.member_id
        event = dict(round_id=trigger.round_id, member_id=mid)
        self._thinking[gid].add(mid)
        self._emit(gid, "member_thinking", **event)
        try:
            async with self.accounts.use(member.account_id) as ctx:
                if not member.muse_session_id:
                    session = await ctx.muse.create_session(f"群聊: {group.name}")
                    if not session.session_id or session.is_main:
                        raise ValueError("创建群聊会话失败。")
                    member.muse_session_id = session.session_id
                    async with self.store.transaction() as db:
                        await db.execute(
                            "UPDATE group_members SET muse_session_id=? WHERE member_id=?",
                            (member.muse_session_id, mid),
                        )
                prompt = await self._prompt(group, member, summary, cutoff)
                reply = await ctx.router.send_from_web(
                    prompt,
                    session_id=member.muse_session_id,
                    attachments=attachments or None,
                )
            if not reply.text.strip() and not reply.attachments:
                raise ValueError("Muse 回复超时。" if reply.timed_out else "Muse 未返回内容。")
            message = GroupMessage(
                group_id=gid,
                round_id=trigger.round_id,
                sender_type="bot",
                sender_id=mid,
                sender_name=member.display_name,
                account_id=member.account_id,
                member_id=mid,
                accent_color=member.accent_color,
                text=reply.text,
                attachments=reply.attachments,
                is_summary=summary,
            )
            async with self.store.transaction() as db:
                await self._save_message(db, message)
                if cutoff is not None:
                    await db.execute(
                        "UPDATE group_members SET last_synced_msg_id=? WHERE member_id=?",
                        (cutoff, mid),
                    )
            member.last_synced_msg_id = cutoff if cutoff is not None else message.id
            self._emit(gid, "message", round_id=trigger.round_id, message=message.public())
        except Exception as exc:
            # Upstream errors can include private request URLs or credentials.
            logger.warning("Group member %s failed (%s)", mid, type(exc).__name__)
            self._emit(gid, "member_error", **event, error="群成员回复失败，请检查账号登录和连接。")
            return None
        finally:
            self._thinking[gid].discard(mid)
            self._emit(gid, "member_done", **event)
        await self._sync(group, message)
        return message

    async def _sync(self, group: GroupChat, message: GroupMessage) -> None:
        outputs = []
        for output in group.outputs:
            if output.sync_mode == "manual_push":
                continue
            if message.sender_type != "bot":
                if output.include_user_messages:
                    outputs.append(output)
            elif output.sync_mode == "all_bot_replies" or message.is_summary:
                outputs.append(output)
        await self._deliver(message, outputs)

    async def _send(self, output: GroupOutputBinding, text: str, attachments=None) -> Delivery:
        error = None
        try:
            await self.service.router.deliver_to_target(
                output.channel,
                output.scope,
                output.chat_id,
                text,
                attachments if output.include_attachments else None,
                thread_id=output.thread_id,
            )
        except Exception as exc:
            from muse_connect.channels.onebot_v11 import OneBotActionError
            from muse_connect.channels.qq_bot import QQBotAPIError

            if isinstance(exc, (QQBotAPIError, OneBotActionError)):
                error = str(exc)
            else:
                error = f"发送失败，请检查渠道连接和目标设置。({type(exc).__name__})"
        now = utc_now().isoformat()
        return Delivery(
            delivery_id=uuid4().hex,
            binding_id=output.binding_id,
            route_id=output.route_id,
            channel=output.channel.value,
            scope=output.scope.value,
            chat_id=output.chat_id,
            label=output.label,
            ok=error is None,
            error=error,
            delivered_at=now,
            created_at=now,
        )

    async def test_output(self, group_id: str, binding_id: str) -> dict:
        group = await self.get_group(group_id)
        output = _find(group.outputs, "binding_id", binding_id)
        result = await self._send(output, f"[{group.name}]\n网页群聊输出测试")
        return {"ok": result.ok, "error": result.error}

    async def _deliver(
        self, message: GroupMessage, outputs: list[GroupOutputBinding]
    ) -> list[Delivery]:
        eligible = [
            output
            for output in outputs
            if output.enabled and output.binding_id != message.source_binding_id
        ]
        if not eligible:
            return []
        text = f"[{message.sender_name}]\n{message.text}"
        results = await asyncio.gather(
            *(self._send(output, text, message.attachments) for output in eligible)
        )
        deliveries = []
        for result in results:
            async with self.store.transaction() as db:
                await db.execute(
                    """UPDATE group_messages SET deliveries_json=json_insert(deliveries_json,'$[#]',json(?))
                       WHERE group_id=? AND id=?""",
                    (result.model_dump_json(), message.group_id, message.id),
                )
                row = await _one(
                    db,
                    "SELECT deliveries_json FROM group_messages WHERE group_id=? AND id=?",
                    message.group_id,
                    message.id,
                )
            all_deliveries = json.loads(row["deliveries_json"]) if row else [result.model_dump(mode="json")]
            deliveries.append(result)
            self._emit(
                message.group_id,
                "delivery",
                round_id=message.round_id,
                message_id=message.id,
                delivery=result.model_dump(mode="json"),
                deliveries=all_deliveries,
            )
        return deliveries

    async def deliver_message(
        self, group_id: str, message_id: int, binding_ids: list[str] | None = None
    ) -> dict:
        async with self.store.transaction() as db:
            group = await self._group(db, group_id)
            row = await _one(
                db, "SELECT * FROM group_messages WHERE group_id=? AND id=?", group_id, message_id
            )
            if not row:
                raise HTTPException(404, "群消息不存在。")
            outputs = (
                group.outputs
                if binding_ids is None
                else [_find(group.outputs, "binding_id", key) for key in dict.fromkeys(binding_ids)]
            )
        results = await self._deliver(GroupMessage.from_row(row), outputs)
        return {"ok": bool(results) and all(r.ok for r in results), "deliveries": results}

    async def handle_inbound(self, message: InboundMessage) -> bool:
        text = message.text.strip()
        if text.startswith("/") or not (text or message.attachments):
            return False
        is_group = message.scope == ChatScope.GROUP
        admins, users, groups = self.service.router._allowlists(message.channel)
        if is_group:
            if message.chat_id not in groups:
                return False
        elif message.user_id not in users and message.user_id not in admins:
            return False
        route = make_route_id(
            message.channel, message.scope, message.chat_id, message.thread_id if is_group else None
        )
        async with self.store.transaction() as db:
            row = await _one(
                db,
                """SELECT b.* FROM group_output_bindings b JOIN group_chats g USING(group_id)
                WHERE route_id=? AND b.enabled=1 AND b.inbound_enabled=1 AND g.archived=0""",
                route,
            )
        if not row:
            return False
        binding = GroupOutputBinding(**row)
        if binding.inbound_trigger == "mention_or_prefix":
            if binding.inbound_prefix and text.startswith(binding.inbound_prefix):
                text = text[len(binding.inbound_prefix) :].strip()
            elif is_group and not message.mentioned_bot:
                return False
        if not (text or message.attachments):
            return False
        if message.message_id and not await self.store.mark_event_handled(
            f"group_in:{message.channel.value}:{message.chat_id}:"
            f"{message.thread_id or ''}:{message.message_id}",
            "group_chat",
        ):
            return True
        try:
            await self.send_message(
                binding.group_id,
                text,
                attachments=message.attachments,
                source=binding,
                sender_id=message.user_id,
                sender_name=message.user_name or message.user_id,
            )
        except HTTPException as exc:
            # A binding may have been removed, archived or reassigned during deduplication.
            if exc.status_code in (404, 409) and exc.detail != BUSY:
                return True
            if exc.detail != BUSY:
                raise
            await self._send(binding, "网页群聊正在讨论中，请稍后再发。")
        return True
