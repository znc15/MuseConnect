"""Authorize inbound messages, route conversations, and deliver Muse replies."""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from time import monotonic
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from muse_connect import __version__
from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.diagnostics import failure_fields
from muse_connect.core.formatter import (
    format_for_channel,
    split_telegram_markdown,
    telegram_approval_text,
)
from muse_connect.core.push import (
    PushConfigManager,
    make_route_id,
    normalize_push_route,
    parse_thread_id_from_conversation_key,
)
from muse_connect.media.tts import TTSAuthError, TTSError
from muse_connect.models import (
    IM_CHANNELS,
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    InboundMessage,
    MuseChoiceGroup,
    MuseCredentialCard,
    MuseMessage,
    MuseOverviewInfo,
    MuseReply,
    MuseSession,
    OutboundMessage,
    PollEventsResult,
    PushDeliveryItem,
    PushRoute,
    ReactionEvent,
    SessionBinding,
    VoiceMode,
    utc_now,
)
from muse_connect.muse.approvals import ApprovalChoiceError, ApprovalMonitor, retry_delay
from muse_connect.muse.base import (
    MuseAuthError,
    MuseClient,
    MuseError,
    MuseGatewayError,
    interjection_scope,
)
from muse_connect.muse.credentials import format_credential_cards_for_im
from muse_connect.muse.followups import FollowupMessage, FollowupTarget, followup_target
from muse_connect.proxy import (
    ALL_PROXY_SCOPES,
    ProxyManager,
    ProxyRequiredError,
    ProxyValidationError,
    mask_account_proxy,
    mask_proxy_url,
)
from muse_connect.store import StateStore

if TYPE_CHECKING:
    from muse_connect.core.settings_manager import RuntimeSettingsManager
    from muse_connect.media.stt import STTClient
    from muse_connect.media.tts import TTSClient

_PRIVATE_ADMIN_COMMANDS = {"/main", "/chats", "/thread", "/open", "/use"}
_ADMIN_COMMANDS = _PRIVATE_ADMIN_COMMANDS | {
    "/status",
    "/approve",
    "/proxy",
    "/sync",
    "/push",
    "/yolo",
    "/recall",
    "/kick",
}
_ADMIN_GROUP_COMMANDS = {"/push", "/recall", "/kick"}
_KNOWN_COMMANDS = _ADMIN_COMMANDS | {"/help", "/start", "/info", "/new", "/pick", "/voice"}
_GROUP_CONTEXT_CHANNELS = {ChannelType.QQ, ChannelType.QQ_BOT}
_GROUP_CONTEXT_MAX_CHATS = 200
_MENTION_TOKEN = re.compile(r"^<@!?([^<>\s]+)>$")
_CQ_AT_TOKEN = re.compile(r"^\[CQ:at,[^\]]*qq=(\d+)[^\]]*\]$")
_INFO_ALIASES = {
    "overview": "",
    "account": "muse",
    "emails": "mail",
    "会话": "session",
    "文件": "files",
    "账号": "muse",
    "任务": "tasks",
    "目标": "goals",
    "邮件": "mail",
    "连接器": "connectors",
    "动态": "activity",
    "搜索": "search",
}
_INFO_ACCOUNT = {
    "status",
    "muse",
    "memory",
    "tasks",
    "goals",
    "mail",
    "connectors",
    "activity",
    "search",
    "approvals",
    "usage",
}
_INFO_PUBLIC_HINT = "session | files"
_INFO_ADMIN_HINT = f"{_INFO_PUBLIC_HINT} | muse | tasks | goals | mail | connectors [all] | activity | search <关键词>"
_INFO_BUTTONS = (
    (("状态", "status"), ("账号", "account"), ("任务", "tasks"), ("目标", "goals")),
    (("邮件", "emails"), ("文件", "files"), ("审批", "approvals"), ("动态", "activity")),
)
_AUDIO_KINDS = {AttachmentKind.VOICE, AttachmentKind.AUDIO}
_DECISIONS = dict.fromkeys(("yes", "y", "同意", "approve"), "approve") | dict.fromkeys(
    ("no", "n", "拒绝", "deny"), "deny"
)
_APPROVAL_STATUS = {
    "approved": "已同意",
    "denied": "已拒绝",
    "expired": "已过期",
    "pending": "待处理",
}
_APPROVAL_REACTIONS = {"👍", "👌", "🔥", "🎉", "❤", "❤️"}
_REJECTION_REACTIONS = {"👎", "🤬", "😢", "💩"}
_APPROVAL_CARD_LIMIT = 200
# Channels whose buttons come back as callbacks and whose cards can be edited in place.
_BUTTON_CHANNELS = frozenset({ChannelType.TELEGRAM, ChannelType.FEISHU})
_THINKING = "Muse 正在思考…"
_AUTH_ALERT = "Muse Cookie 已失效或未配置。请在 Web 控制台更新 hatch_sess。"
_MUSE_FAILURE = "Muse 请求失败，请稍后重试或在 Web 控制台检查连接。"
_PUSH_PREFIX = "[Muse 主动消息]"
_LABEL_ESCAPES = str.maketrans({char: "\\" + char for char in "\\`*_[]~"})
_PUSH_USAGE = (
    "/push on｜off · /push here [标签] · /push unbind\n"
    "/push mode all｜proactive · /push test [内容]"
)


def _outbound_chunks(text: str, channel: ChannelType) -> list[str]:
    if not text.strip():
        return []
    return format_for_channel(text, channel)


def _uptime_text(started_at: datetime) -> str:
    minutes, seconds = divmod(max(0, int((utc_now() - started_at).total_seconds())), 60)
    if minutes == 0:
        return f"{seconds} 秒"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [
        f"{value} {unit}"
        for value, unit in ((days, "天"), (hours, "小时"), (minutes, "分"))
        if value
    ]
    return " ".join(parts[:2])


def _literal_label(value: str) -> str:
    """Protect literal names from Markdown parsing in channel message bodies."""
    return value.translate(_LABEL_ESCAPES)


def _info_list(label: str, rows: list[str]) -> str:
    if not rows:
        return f"暂无{label}。"
    return "\n".join([f"{label}：", *(f"{i}. {row}" for i, row in enumerate(rows, 1))])


def _muse_info_text(info: MuseOverviewInfo) -> str:
    return (
        f"Muse 账号：{info.identity or '—'}\n"
        f"VM ID：{info.vm_id or '—'}\n"
        f"会话：{info.session_count} · 未读：{info.unread_count} · 待审批：{info.pending_approvals_count}\n"
        f"Muse 音色：{info.active_voice or '—'}"
    )


class MessageRouter:
    def __init__(
        self,
        settings: Settings,
        muse: MuseClient,
        store: StateStore,
        channels: ChannelRegistry,
        *,
        stt: STTClient | None = None,
        tts: TTSClient | None = None,
        proxy_manager: ProxyManager | None = None,
        started_at: datetime | None = None,
        push_manager: PushConfigManager | None = None,
        settings_manager: RuntimeSettingsManager | None = None,
        wake_watcher: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.muse = muse
        self.store = store
        self.channels = channels
        self.stt = stt
        self.tts = tts
        self.push_manager = push_manager or PushConfigManager(settings)
        self.settings_manager = settings_manager
        self.config_store = store
        self.group_inbound: Callable[[InboundMessage], Awaitable[bool]] | None = None
        self.im_dispatch: Callable[[InboundMessage | ReactionEvent], Awaitable[bool]] | None = None
        self.owns_channel: Callable[[ChannelType], bool] = lambda _: True
        self.save_yolo: Callable[[bool], Awaitable[None]] | None = None
        self.wake_watcher = wake_watcher
        self.started_at = started_at if started_at is not None else utc_now()
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._main_chat_lock = asyncio.Lock()
        self._main_requests = 0
        self._active_sessions: dict[str | None, int] = {}
        self._conversation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._session_lists: dict[str, list[MuseSession]] = {}
        self._session_list_seen: dict[str, float] = {}
        self._approval_messages: dict[tuple[ChannelType, str, str], str] = {}
        self._approval_requests: dict[str, ApprovalRequest] = {}
        self._deciding_approvals: set[str] = set()
        self._settled_approvals: dict[str, str] = {}
        self._notified_approvals: dict[str, None] = {}
        self._yolo_retries: dict[str, tuple[int, float]] = {}
        self.approval_monitor: ApprovalMonitor | None = None
        self._pick_tokens: dict[str, tuple[str, str, str, str, str | None]] = {}
        self._chat_choices: dict[str, tuple[str | None, list[str]]] = {}
        self._group_context: OrderedDict[str, deque[tuple[str, str]]] = OrderedDict()

    def _allowlists(self, channel: ChannelType) -> tuple[set[str], set[str], set[str]]:
        if channel not in IM_CHANNELS:
            return set(), set(), set()
        prefix = channel.value
        return (
            getattr(self.settings, f"{prefix}_admins"),
            getattr(self.settings, f"{prefix}_users"),
            getattr(self.settings, f"{prefix}_groups"),
        )

    def _is_admin(self, channel: ChannelType, user_id: str) -> bool:
        return user_id in self._allowlists(channel)[0]

    def _conversation_key(self, message: InboundMessage) -> str:
        thread_id = message.thread_id if message.scope == ChatScope.GROUP else None
        return make_route_id(message.channel, message.scope, message.chat_id, thread_id)

    def _conversation_lock(self, key: str) -> asyncio.Lock:
        lock = self._conversation_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._conversation_locks[key] = lock
        return lock

    _SESSION_CACHE_LIMIT = 32
    _SESSION_CACHE_TTL = 3600.0

    def _remember_sessions(self, key: str, sessions: list[MuseSession]) -> None:
        now = monotonic()
        self._session_list_seen[key] = now
        self._session_lists[key] = sessions
        cutoff = now - self._SESSION_CACHE_TTL
        expired = [k for k, seen in self._session_list_seen.items() if seen < cutoff]
        for stale in expired:
            self._session_list_seen.pop(stale, None)
            self._session_lists.pop(stale, None)
        while len(self._session_lists) > self._SESSION_CACHE_LIMIT:
            oldest = min(self._session_list_seen, key=self._session_list_seen.__getitem__)
            self._session_list_seen.pop(oldest, None)
            self._session_lists.pop(oldest, None)

    def _cached_sessions(self, key: str) -> list[MuseSession] | None:
        seen = self._session_list_seen.get(key)
        if seen is None or monotonic() - seen > self._SESSION_CACHE_TTL:
            self._session_list_seen.pop(key, None)
            self._session_lists.pop(key, None)
            return None
        return self._session_lists.get(key)

    @staticmethod
    async def _react(adapter: ChannelAdapter, message: InboundMessage, emoji: str) -> None:
        if not adapter.supports_reactions:
            return
        with suppress(Exception):
            await adapter.set_reaction(
                message.chat_id, message.message_id, emoji, scope=message.scope
            )

    def _group_trigger_config(self, channel: ChannelType) -> tuple[str, tuple[str, ...], int]:
        if channel == ChannelType.QQ:
            return (
                self.settings.qq_group_trigger_mode,
                self.settings.qq_group_keywords,
                self.settings.qq_group_context_messages,
            )
        if channel == ChannelType.QQ_BOT:
            return (
                self.settings.qq_bot_group_trigger_mode,
                self.settings.qq_bot_group_keywords,
                self.settings.qq_bot_group_context_messages,
            )
        return ("mention_or_keyword", (), 0)

    def _group_triggered(self, channel: ChannelType, text: str) -> bool:
        mode, keywords, _ = self._group_trigger_config(channel)
        if mode.strip().lower() == "all":
            return True
        if not text:
            return False
        lowered = text.casefold()
        return any(keyword.casefold() in lowered for keyword in keywords)

    def _remember_group_context(self, key: str, message: InboundMessage) -> None:
        limit = max(0, int(self._group_trigger_config(message.channel)[2]))
        if limit <= 0:
            return
        snippet = message.text.strip()
        if not snippet and message.attachments:
            snippet = " ".join(f"[附件:{a.filename}]" for a in message.attachments[:3])
        if not snippet:
            return
        sender = (message.user_name or message.user_id or "群成员").strip()
        buf = self._group_context.get(key)
        if buf is None or buf.maxlen != limit:
            buf = deque(buf or (), maxlen=limit)
            self._group_context[key] = buf
        else:
            self._group_context.move_to_end(key)
        buf.append((sender, snippet[:300]))
        while len(self._group_context) > _GROUP_CONTEXT_MAX_CHATS:
            self._group_context.popitem(last=False)

    def _drain_group_context(self, key: str) -> str:
        buf = self._group_context.pop(key, None)
        if not buf:
            return ""
        return "\n".join(f"{sender}: {content}" for sender, content in buf)

    async def handle_inbound(self, message: InboundMessage) -> None:
        admins, users, groups = self._allowlists(message.channel)
        is_admin = message.user_id in admins
        is_group = message.scope == ChatScope.GROUP
        text = message.text.strip()
        command, argument = "", ""
        if text.startswith("/"):
            words = text.split(maxsplit=1)
            candidate = words[0].partition("@")[0].lower()
            if (
                not is_group
                or message.channel not in _GROUP_CONTEXT_CHANNELS
                or message.mentioned_bot
                or candidate in _KNOWN_COMMANDS
            ):
                command = candidate
                argument = words[1] if len(words) > 1 else ""

        ambient_group = (
            is_group
            and message.channel in _GROUP_CONTEXT_CHANNELS
            and message.chat_id in groups
            and not message.mentioned_bot
            and not command
        )
        group_triggered = ambient_group and self._group_triggered(message.channel, text)

        # An administrator can subscribe or moderate a group without allowing conversation in it.
        allowed = (command in _ADMIN_GROUP_COMMANDS and is_admin) or (
            message.chat_id in groups
            and (message.mentioned_bot or bool(command) or group_triggered)
            if is_group
            else message.user_id in users
        )
        key = self._conversation_key(message)
        adapter = self.channels.get(message.channel)
        # Group bindings can accept a prefix or all messages, even without an @mention.
        if adapter and (text or message.attachments) and self.group_inbound:
            if await self.group_inbound(message):
                return
        if ambient_group and not group_triggered:
            self._remember_group_context(key, message)
            return
        if not allowed:
            await self.store.record_activity(
                level="warn",
                kind="channel",
                title="已忽略消息",
                detail=key,
                channel=message.channel.value,
            )
            return
        if adapter is None or not (
            text or message.attachments or message.reply_to_text.strip() or message.is_voice_input
        ):
            return
        if self.im_dispatch and await self.im_dispatch(message):
            return
        # A callback's message_id refers to our own keyboard card, not a user message.
        react = (
            adapter.supports_reactions
            and bool(message.message_id)
            and "callback_query" not in message.raw
        )
        if react:
            await self._react(adapter, message, "👀")
        success = False
        try:
            success = await self._route_message(adapter, message, key, is_admin, command, argument)
        except MuseAuthError as exc:
            await self.handle_auth_error(str(exc))
            await self._say(adapter, message, _AUTH_ALERT)
        except (MuseError, ProxyRequiredError) as exc:
            proxy_error = exc if isinstance(exc, ProxyRequiredError) else exc.__cause__
            if isinstance(proxy_error, ProxyRequiredError):
                await self._record_proxy_block(proxy_error, message.channel)
                await self._say(adapter, message, str(proxy_error))
            else:
                await self.store.record_activity(
                    level="error",
                    kind="message",
                    title="Muse 请求失败",
                    channel=message.channel.value,
                    metadata={"code": "MUSE_REQUEST_FAILED", **failure_fields(exc)},
                )
                await self._say(adapter, message, _MUSE_FAILURE)
        except asyncio.CancelledError:
            react = False
            raise
        finally:
            if react:
                await self._react(adapter, message, "👍" if success else "😢")

    async def _route_message(
        self,
        adapter: ChannelAdapter,
        message: InboundMessage,
        key: str,
        is_admin: bool,
        command: str,
        argument: str,
    ) -> bool:
        is_group = message.scope == ChatScope.GROUP
        if command in _ADMIN_COMMANDS and (
            not is_admin or (is_group and command in _PRIVATE_ADMIN_COMMANDS)
        ):
            if not is_admin and command in ("/recall", "/kick"):
                await self.store.record_activity(
                    level="warn",
                    kind="moderation",
                    title="已拒绝非管理员群管操作",
                    detail=f"{command} ({message.chat_id})",
                    channel=message.channel.value,
                    metadata={
                        "action": command.lstrip("/"),
                        "group_id": message.chat_id,
                        "operator": message.user_id,
                    },
                )
            await self._say(
                adapter,
                message,
                "此命令仅供管理员使用。" if not is_admin else "请在私聊使用此命令。",
            )
            return False

        # A turn holding the conversation lock may be waiting for this very approval.
        if command == "/approve":
            return await self._approve(adapter, message, argument)
        if command == "/proxy":
            response, ok = await self._proxy_command(argument, message.channel)
            return await self._say(adapter, message, response) and ok
        if command == "/status":
            return await self._say(adapter, message, await self._status_reply())
        if command == "/push":
            return await self._push_command(adapter, message, key, argument)
        if command == "/recall":
            return await self._recall_command(adapter, message, argument)
        if command == "/kick":
            return await self._kick_command(adapter, message, argument)
        if command == "/yolo":
            response, ok = await self._yolo_command(argument, message.channel)
            return await self._say(adapter, message, response) and ok
        if command == "/sync":
            if message.channel != ChannelType.TELEGRAM:
                await self._say(adapter, message, "请在 Telegram 使用 /sync 同步命令菜单。")
                return False
            result = await adapter.sync_commands()
            detail = result["detail"]
            scopes = result["scopes"]
            if is_group:
                # Group feedback should not list the IDs of private admin chats.
                if not result["ok"]:
                    detail = "Telegram 命令菜单同步失败。请在私聊查看详情。"
                scopes = list(
                    dict.fromkeys("管理员私聊" if s.startswith("admin:") else s for s in scopes)
                )
            if scopes:
                detail += f"\n范围：{'、'.join(scopes)}"
            return await self._say(adapter, message, detail) and bool(
                result["ok"] and result["synced"]
            )

        lock = self._conversation_lock(key)
        prepared = None
        if (
            self.settings.muse_interject_enabled
            and lock.locked()
            and not command
            and "callback_query" not in message.raw
        ):
            current = await self.store.get_binding(key)
            if current is not None and (
                (is_admin and not is_group) or not await self._needs_side_chat(current)
            ):
                prepared = await self._prepare_inbound(adapter, message)
                if prepared is None:
                    return False
                text, attachments = prepared
                if await self._interject_muse(
                    text, current.muse_session_id, attachments or None, message.channel, key
                ):
                    return True

        async with lock:
            binding = await self.store.get_binding(key)
            if command == "/info":
                words = argument.split(maxsplit=1)
                subcommand = words[0].casefold() if words else ""
                value = words[1].strip() if len(words) > 1 else ""
                subcommand = _INFO_ALIASES.get(subcommand, subcommand)
                admin_private = is_admin and not is_group
                if subcommand in _INFO_ACCOUNT and not admin_private:
                    await self._say(adapter, message, "此信息查询仅供管理员私聊使用。")
                    return False
                response = await self._info_reply(
                    message, binding, admin_private, subcommand, value
                )
                buttons = None
                if not subcommand and admin_private and message.channel == ChannelType.TELEGRAM:
                    buttons = [
                        [{"text": title, "callback_data": f"info:{name}"} for title, name in row]
                        for row in _INFO_BUTTONS
                    ]
                return await self._say(adapter, message, response, buttons=buttons)

            new_binding = binding is None
            if binding is None:
                binding = SessionBinding(
                    conversation_key=key,
                    channel=message.channel,
                    chat_id=message.chat_id,
                    scope=message.scope,
                    voice_mode=self.settings.tts_default_mode,
                )
            if command == "/new":
                session = await self._new_side_chat(binding, argument)
                return await self._say(adapter, message, f"已创建并绑定：{_literal_label(session.title)}")
            if (is_group or not is_admin) and await self._needs_side_chat(binding):
                label = "群聊" if is_group else "私聊"
                title = f"{message.channel.value} {label} {message.chat_id}"
                if is_group and message.thread_id:
                    title += f" / 话题 {message.thread_id}"
                await self._new_side_chat(binding, title)
            elif new_binding:
                await self.store.upsert_binding(binding)

            if command == "/pick":
                picked, base_text, is_token, asked_in = self._resolve_pick(
                    key, argument, alias_key=self._pick_alias_key(message)
                )
                if picked is not None and asked_in != binding.muse_session_id:
                    if is_admin and not is_group:
                        # Answer the session that asked (a push comes from the main chat),
                        # without switching the chat's own binding. Admins may open any session.
                        binding = binding.model_copy(update={"muse_session_id": asked_in})
                    else:
                        picked = None
                if picked is None:
                    notice = "该选项已失效或编号无效，请直接回复选项文字。"
                    if base_text:
                        notice = "这些选项来自另一个 Muse 会话，未提交。请切回原会话后直接回复选项文字。"
                        if "callback_query" in message.raw and message.message_id:
                            await self._edit(
                                adapter,
                                message.chat_id,
                                message.message_id,
                                f"{base_text}\n\n已失效：会话已切换",
                                message.scope,
                                buttons=[],
                            )
                    await self._say(adapter, message, notice)
                    return False
                if (
                    is_token
                    and message.channel in _BUTTON_CHANNELS
                    and "callback_query" in message.raw
                    and message.message_id
                ):
                    settled = f"{base_text}\n\n✓ 已选择：{picked}" if base_text else f"✓ 已选择：{picked}"
                    await self._edit(
                        adapter,
                        message.chat_id,
                        message.message_id,
                        settled,
                        message.scope,
                        buttons=[],
                    )
                # Feishu needs the card's ID to keep the answer inside a group thread.
                keep_id = "callback_query" not in message.raw or (
                    message.channel == ChannelType.FEISHU
                )
                synthetic = message.model_copy(
                    update={
                        "text": picked,
                        "message_id": message.message_id if keep_id else "",
                        "reply_to_message_id": None,
                        "reply_to_text": "",
                        "reply_to_sender": "",
                    }
                )
                return await self._relay(adapter, synthetic, binding)

            if command:
                return await self._handle_command(
                    adapter, message, binding, is_admin, command, argument
                )
            return await self._relay(adapter, message, binding, prepared=prepared)

    async def _needs_side_chat(self, binding: SessionBinding) -> bool:
        if binding.muse_session_id is None:
            return True
        if binding.scope == ChatScope.GROUP:
            return False
        # A former admin may still be linked to an externally selected chat.
        return (
            await self.store.get_kv(self._admin_link_key(binding, binding.muse_session_id))
            is not None
        )

    @staticmethod
    def _admin_link_key(binding: SessionBinding, session_id: str) -> str:
        return f"router:admin_link:{binding.conversation_key}:{session_id}"

    async def _bind(self, binding: SessionBinding, session: MuseSession) -> None:
        binding.muse_session_id = session.session_id
        binding.muse_session_title = session.title
        await self.store.upsert_binding(binding)

    def session_busy(self, session_id: str) -> bool:
        return session_id in self._active_sessions

    async def sync_console_session(self, session: MuseSession) -> None:
        # Preserve the slot numbers already shown by /chats, including archived slots.
        for snapshot in self._session_lists.values():
            for index, previous in enumerate(snapshot):
                if previous.session_id == session.session_id:
                    snapshot[index] = session
        if session.archived or not session.session_id:
            return
        for binding in await self.store.list_bindings():
            if binding.muse_session_id != session.session_id or binding.muse_session_title == session.title:
                continue
            key = binding.conversation_key
            async with self._conversation_lock(key):
                # The IM user may have switched conversations or voice mode while we waited.
                current = await self.store.get_binding(key)
                if current and current.muse_session_id == session.session_id:
                    await self._bind(current, session)

    async def _new_side_chat(self, binding: SessionBinding, title: str) -> MuseSession:
        session = await self.muse.create_session(title)
        if not session.session_id:
            raise MuseGatewayError("Muse did not return a side chat ID")
        await self._bind(binding, session)
        return session

    async def _handle_command(
        self,
        adapter: ChannelAdapter,
        message: InboundMessage,
        binding: SessionBinding,
        is_admin: bool,
        command: str,
        argument: str,
    ) -> bool:
        telegram = message.channel == ChannelType.TELEGRAM
        buttons = None
        ok = True
        match command:
            case "/help" | "/start":
                lines = [
                    "/help 帮助 · /new [标题] 新建会话 · /voice [auto|on|off] 语音模式",
                    "/info [子项] 信息查询",
                ]
                if is_admin:
                    lines.append("/status 服务状态 · /approve <ID> <yes|no|选项ID> 处理审批")
                    lines.append("/yolo [on|off|status] 自动批准 Muse 审批（YOLO 模式）")
                    lines.append("/proxy 查看代理 · /proxy only on|off 切换仅走代理")
                    lines.append("/push 查看推送状态 · /push here 订阅当前聊天")
                    if message.channel in _GROUP_CONTEXT_CHANNELS:
                        member_hint = "成员QQ号" if message.channel == ChannelType.QQ else "成员OpenID"
                        lines.append("/recall <消息ID|last|recent> 撤回群消息")
                        lines.append(f"/kick <{member_hint}|@成员> 移出群成员")
                    if telegram:
                        lines.append("/sync 同步 Telegram 命令菜单")
                    if message.scope == ChatScope.PRIVATE:
                        switch = "/use <会话ID>" if telegram else "/thread 或 /open <序号|ID>"
                        lines.append(f"/main 主对话 · /chats 会话列表 · {switch} 切换会话")
                lines.extend(
                    (
                        f"当前会话：{_literal_label(binding.muse_session_title)}",
                        f"语音模式：{binding.voice_mode.value}",
                    )
                )
                response = "\n".join(lines)
            case "/main":
                await self._bind(binding, MuseSession(is_main=True))
                response = "已切换到主对话（Main Chat）。"
            case "/chats":
                sessions = await self.muse.list_sessions()
                self._remember_sessions(binding.conversation_key, sessions)
                response = (
                    "\n".join(
                        f"{index}. {_literal_label(session.title)}"
                        + (
                            f" [{_literal_label(session.session_id)}]"
                            if session.session_id is not None
                            else " · 主对话"
                        )
                        for index, session in enumerate(sessions, 1)
                    )
                    or "暂无会话。"
                )
                if telegram:
                    recent = sorted(
                        sessions, key=lambda session: session.updated_at_ms, reverse=True
                    )
                    options = [{"text": "主对话", "callback_data": "thread:main"}]
                    options.extend(
                        [
                            {"text": session.title, "callback_data": f"thread:{session.session_id}"}
                            for session in recent
                            if session.session_id
                            and not session.archived
                            and len(f"thread:{session.session_id}".encode()) <= 64
                        ][:6]
                    )
                    buttons = [options[i : i + 2] for i in range(0, len(options), 2)]
            case "/thread" | "/open" | "/use":
                response, ok = await self._open_session(binding, argument, by_id=command == "/use")
            case "/voice":
                if argument:
                    try:
                        binding.voice_mode = VoiceMode(argument.lower())
                    except ValueError:
                        await self._say(adapter, message, "用法：/voice [auto|on|off]")
                        return False
                    await self.store.upsert_binding(binding)
                response = f"语音模式：{binding.voice_mode.value}"
                if telegram:
                    labels = {VoiceMode.AUTO: "自动", VoiceMode.ON: "开启", VoiceMode.OFF: "关闭"}
                    buttons = [
                        [
                            {
                                "text": f"✓ {label}" if mode == binding.voice_mode else label,
                                "callback_data": f"voice:{mode.value}",
                            }
                            for mode, label in labels.items()
                        ]
                    ]
            case _:
                response = "未知命令。发送 /help 查看可用命令。"
                ok = False
        return await self._say(adapter, message, response, buttons=buttons) and ok

    async def _push_command(
        self, adapter: ChannelAdapter, message: InboundMessage, route_id: str, argument: str
    ) -> bool:
        words = argument.split(maxsplit=1)
        subcommand = words[0].lower() if words else "status"
        value = words[1] if len(words) > 1 else ""
        manager = self.push_manager
        if subcommand == "status" and not value:
            bindings = await self.store.list_bindings()
            config = manager.config
            subscribed = any(route.route_id == route_id and route.enabled for route in config.routes)
            targets = manager.resolve_targets(self.channels, known_bindings=bindings)
            buttons = None
            if message.channel == ChannelType.TELEGRAM:
                buttons = [
                    [
                        {
                            "text": "关闭推送" if config.enabled else "开启推送",
                            "callback_data": "push:off" if config.enabled else "push:on",
                        },
                        {
                            "text": "取消订阅" if subscribed else "订阅此处",
                            "callback_data": "push:unbind" if subscribed else "push:here",
                        },
                        {"text": "发送测试", "callback_data": "push:test"},
                    ]
                ]
            response = (
                f"Muse 主动推送：{'已开启' if config.enabled else '已关闭'}\n"
                f"转发模式：{config.forward_mode}\n"
                f"推送频道：{'、'.join(config.channels) or '未选择'}\n"
                f"可达接收目标：{len(targets)}\n"
                f"当前聊天：{'已订阅' if subscribed else '未订阅'}"
            )
            if message.channel != ChannelType.TELEGRAM:
                response += f"\n{_PUSH_USAGE}"
            return await self._say(adapter, message, response, buttons=buttons)

        try:
            if subcommand == "test":
                result = await self.send_proactive_manual(
                    value or "系统测试通知：Muse 主动推送通道已就绪",
                    include_prefix=manager.config.include_source_prefix,
                )
                summary = f"测试发送：成功 {result['sent_count']} 个，失败 {result['failed_count']} 个。"
                errors = [
                    str(item.get("error") or "").strip()
                    for item in result.get("deliveries", [])
                    if not item.get("ok") and item.get("error")
                ]
                if errors:
                    summary += "\n失败原因：" + "；".join(errors[:2])
                return await self._say(adapter, message, summary) and result["ok"]
            if subcommand in ("on", "off") and not value:
                config = await manager.update(self.config_store, {"enabled": subcommand == "on"})
                response = f"Muse 主动推送已{'开启' if config.enabled else '关闭'}。"
            elif subcommand == "here":
                route, created = await manager.add_route(
                    self.config_store,
                    PushRoute(
                        route_id=route_id,
                        channel=message.channel,
                        scope=message.scope,
                        chat_id=message.chat_id,
                        thread_id=parse_thread_id_from_conversation_key(route_id),
                        label=value,
                    ),
                )
                label = f"：{route.label}" if route.label else ""
                response = f"{'已订阅' if created else '已更新'}当前聊天{label}。"
            elif subcommand == "unbind" and not value:
                if not await manager.remove_route(self.config_store, route_id):
                    return await self._say(adapter, message, "当前聊天未订阅。")
                response = "已取消当前聊天的订阅。"
            elif subcommand == "mode" and value.lower() in ("all", "proactive"):
                mode = "all_unhandled" if value.lower() == "all" else "proactive_only"
                await manager.update(self.config_store, {"forward_mode": mode})
                response = f"转发模式已切换为 {mode}。"
            else:
                await self._say(adapter, message, f"用法：/push status\n{_PUSH_USAGE}")
                return False
        except ValueError as exc:
            await self._say(adapter, message, str(exc))
            return False

        await self.store.record_activity(
            kind="push", title="已更新主动推送配置", detail=response, channel=message.channel.value
        )
        return await self._say(adapter, message, response)

    @staticmethod
    def _mentioned_member_ids(message: InboundMessage) -> list[str]:
        raw = message.raw if isinstance(message.raw, dict) else {}
        if message.channel == ChannelType.QQ:
            from muse_connect.channels.onebot_v11 import extract_at_targets

            return extract_at_targets(raw)
        data = raw.get("d") if isinstance(raw.get("d"), dict) else {}
        mentions = data.get("mentions")
        if not isinstance(mentions, list):
            return []
        ids: list[str] = []
        for entry in mentions:
            if not isinstance(entry, dict):
                continue
            if entry.get("is_you") is True or entry.get("bot") is True:
                continue
            member_id = entry.get("member_openid") or entry.get("id")
            if isinstance(member_id, str) and member_id.strip():
                ids.append(member_id.strip())
        return list(dict.fromkeys(ids))

    async def _recall_command(
        self, adapter: ChannelAdapter, message: InboundMessage, argument: str
    ) -> bool:
        arg = argument.strip()
        is_group = message.scope == ChatScope.GROUP
        if is_group:
            target_group = message.chat_id
            if arg.lower() == "recent":
                recent = [
                    item
                    for item in adapter.recent_group_messages(target_group, limit=10)
                    if item.get("message_id") and item.get("message_id") != message.message_id
                ][-5:]
                if not recent:
                    await self._say(adapter, message, "当前群暂无可查询的近期消息缓存。")
                    return True
                lines = ["当前群近期消息（可使用 /recall <消息ID> 撤回）："]
                for idx, item in enumerate(reversed(recent), 1):
                    preview = (item.get("text") or "[无文本]").replace("\n", " ")[:40]
                    if item.get("is_bot"):
                        tag = f"{item.get('user_name') or '机器人'}（机器人）"
                    else:
                        sender = item.get("user_name") or item.get("user_id") or "群成员"
                        uid = item.get("user_id") or ""
                        tag = f"{sender} / {uid}" if uid and uid != sender else sender
                    lines.append(f"{idx}. {item['message_id']} [{tag}]: {preview}")
                return await self._say(adapter, message, "\n".join(lines))
            if arg.lower() == "last":
                recent = [
                    item
                    for item in adapter.recent_group_messages(target_group, limit=10)
                    if item.get("message_id") and item.get("message_id") != message.message_id
                ]
                target_msg = recent[-1]["message_id"] if recent else ""
                if not target_msg:
                    await self._say(
                        adapter,
                        message,
                        "未找到可撤回的上一条群消息，请提供消息 ID（/recall <消息ID>）。",
                    )
                    return False
            elif arg:
                target_msg = arg.split()[0]
            elif message.reply_to_message_id:
                target_msg = message.reply_to_message_id
            else:
                await self._say(
                    adapter,
                    message,
                    "用法：/recall <消息ID|last|recent>（或引用目标消息后直接发送 /recall）",
                )
                return False
        else:
            parts = arg.split()
            if len(parts) < 2:
                group_label = "群号" if message.channel == ChannelType.QQ else "group_openid"
                await self._say(adapter, message, f"私聊用法：/recall <{group_label}> <消息ID>")
                return False
            target_group, target_msg = parts[0], parts[1]

        result = await adapter.recall_message(target_group, target_msg, scope=ChatScope.GROUP)
        ok = bool(result.get("ok"))
        detail = str(result.get("detail") or ("已撤回消息。" if ok else "撤回失败。"))
        meta: dict[str, Any] = {
            "action": "recall",
            "group_id": target_group,
            "message_id": target_msg,
            "operator": message.user_id,
        }
        for key in ("code", "err_code", "http_status", "trace_id"):
            if result.get(key) is not None and result.get(key) != "":
                meta[key] = result[key]
        await self.store.record_activity(
            level="success" if ok else "error",
            kind="moderation",
            title="已撤回群消息" if ok else "撤回群消息失败",
            detail=f"{target_group} / {target_msg}: {detail}",
            channel=message.channel.value,
            metadata=meta,
        )
        reply = f"已撤回消息 {target_msg}。" if ok else f"撤回消息失败：{detail}"
        return await self._say(adapter, message, reply) and ok

    async def _kick_command(
        self, adapter: ChannelAdapter, message: InboundMessage, argument: str
    ) -> bool:
        arg = argument.strip()
        is_group = message.scope == ChatScope.GROUP
        member_ids: list[str] = []
        if is_group:
            target_group = message.chat_id
            tokens = [tok for tok in re.split(r"[\s,，]+", arg) if tok] if arg else []
            for token in tokens:
                if matched := (_MENTION_TOKEN.fullmatch(token) or _CQ_AT_TOKEN.fullmatch(token)):
                    member_ids.append(matched.group(1))
                elif not token.startswith("@"):
                    member_ids.append(token)
            member_ids.extend(self._mentioned_member_ids(message))
            if not member_ids and message.reply_to_message_id:
                referenced = adapter.lookup_group_message(target_group, message.reply_to_message_id)
                if referenced and not referenced.get("is_bot") and referenced.get("user_id"):
                    member_ids.append(str(referenced["user_id"]))
            if not member_ids:
                id_label = "成员QQ号" if message.channel == ChannelType.QQ else "member_openid"
                await self._say(
                    adapter,
                    message,
                    f"用法：/kick <{id_label}|@成员>（可传多个，或引用成员消息后发送 /kick）",
                )
                return False
        else:
            tokens = [tok for tok in re.split(r"[\s,，]+", arg) if tok] if arg else []
            if len(tokens) < 2:
                if message.channel == ChannelType.QQ:
                    usage = "私聊用法：/kick <群号> <成员QQ号> [成员QQ号2 ...]"
                else:
                    usage = "私聊用法：/kick <group_openid> <member_openid> [member_openid2 ...]"
                await self._say(adapter, message, usage)
                return False
            target_group = tokens[0]
            for token in tokens[1:]:
                matched = _MENTION_TOKEN.fullmatch(token) or _CQ_AT_TOKEN.fullmatch(token)
                member_ids.append(matched.group(1) if matched else token)

        unique_members = list(dict.fromkeys(mid.strip() for mid in member_ids if mid.strip()))
        admins, _, _ = self._allowlists(message.channel)
        protected = [mid for mid in unique_members if mid == message.user_id or mid in admins]
        if protected:
            await self._say(adapter, message, "不能移出当前操作者或配置中的管理员账号。")
            return False

        result = await adapter.remove_group_members(target_group, unique_members)
        ok = bool(result.get("ok"))
        detail = str(result.get("detail") or ("已移出群成员。" if ok else "移出群成员失败。"))
        meta: dict[str, Any] = {
            "action": "kick",
            "group_id": target_group,
            "member_ids": unique_members,
            "removed": result.get("removed", []),
            "failed": result.get("failed", []),
            "operator": message.user_id,
        }
        for key in ("code", "err_code", "http_status", "trace_id"):
            if result.get(key) is not None and result.get(key) != "":
                meta[key] = result[key]
        await self.store.record_activity(
            level="success" if ok else "error",
            kind="moderation",
            title="已移出群成员" if ok else "移出群成员失败",
            detail=f"{target_group} ({len(unique_members)} 人): {detail}",
            channel=message.channel.value,
            metadata=meta,
        )
        reply = detail if ok else f"移出群成员失败：{detail}"
        return await self._say(adapter, message, reply) and ok

    async def _info_reply(
        self,
        message: InboundMessage,
        binding: SessionBinding | None,
        admin_private: bool,
        subcommand: str,
        value: str,
    ) -> str:
        def usage() -> str:
            return f"用法：/info [{_INFO_ADMIN_HINT if admin_private else _INFO_PUBLIC_HINT}]"

        if subcommand in ("", "session", "files"):
            # A read-only query leaves new chats unbound and hides old admin bindings
            # until normal routing gives the caller a dedicated side chat.
            if binding is not None and not admin_private:
                if not (binding.muse_session_id or "").strip() or await self._needs_side_chat(
                    binding
                ):
                    binding = None
            title = (
                _literal_label(binding.muse_session_title)
                if binding
                else ("Main Chat" if admin_private else "未绑定")
            )
            voice_mode = binding.voice_mode if binding else self.settings.tts_default_mode
            session_id = binding.muse_session_id if binding else None
            if subcommand == "session":
                identifier = _literal_label(session_id) if session_id else ("主对话" if admin_private else "—")
                updated = binding.updated_at.isoformat(timespec="seconds") if binding else "—"
                scope = "群聊" if message.scope == ChatScope.GROUP else "私聊"
                is_admin = self._is_admin(message.channel, message.user_id)
                return (
                    f"渠道：{message.channel.value} · 范围：{scope} · 角色：{'管理员' if is_admin else '成员'}\n"
                    f"当前会话：{title}\n会话 ID：{identifier}\n"
                    f"语音模式：{voice_mode.value}\n更新时间：{updated}"
                )
            if subcommand == "files":
                if not admin_private and session_id is None:
                    return "当前聊天尚未绑定会话。发送消息后可查询文件。"
                files = await self.muse.list_session_files(session_id)
                return _info_list("会话文件", [_literal_label(file.filename) for file in files])

            summary = f"MuseConnect v{__version__}\n当前会话：{title}\n语音模式：{voice_mode.value}"
            if not admin_private:
                return f"{summary}\n{usage()}"

            muse_info = await self.muse.get_overview_info()
            proxy = self._proxy_manager.summary()
            proxy_mode = "仅走代理" if proxy.proxy_only else ("已启用" if proxy.enabled else "直连")
            online = "、".join(
                status.channel.value
                for status in self.channels.statuses()
                if status.enabled and status.connected
            )
            hint = "" if message.channel == ChannelType.TELEGRAM else f"\n{usage()}"
            return (
                f"{summary}\n运行时长：{_uptime_text(self.started_at)}\n"
                f"在线渠道：{online or '无'}\n代理：{proxy_mode}\n"
                f"{_muse_info_text(muse_info)}{hint}"
            )

        match subcommand:
            case "status":
                return await self._status_reply()
            case "muse":
                return _muse_info_text(await self.muse.get_overview_info())
            case "memory":
                return "MuseConnect 暂未接入记忆查询。"
            case "usage":
                return "MuseConnect 暂未接入用量查询。"
            case "approvals":
                approvals = (
                    await self.approval_monitor.read(self.muse)
                    if self.approval_monitor
                    else await self.muse.list_pending_approvals()
                )
                return _info_list("待审批", [f"{a.title} · {a.approval_id}" for a in approvals])
            case "tasks":
                rows = []
                for task in await self.muse.list_tasks():
                    state = "已暂停" if task.paused else ("已启用" if task.enabled else "已停用")
                    fields = (task.title, state, task.schedule, task.next_run_at)
                    rows.append(" · ".join(filter(None, fields)))
                return _info_list("任务", rows)
            case "goals":
                goals = await self.muse.list_goals()
                return _info_list(
                    "目标",
                    [" · ".join(filter(None, (g.title, g.status, g.summary))) for g in goals],
                )
            case "mail":
                mail = await self.muse.get_mail_info()
                if not mail.available:
                    return mail.note or "Muse Mail 暂不可用。"
                rows = [
                    " · ".join(
                        filter(None, (t.subject, t.sender, "未读" if t.unread else "", t.snippet))
                    )
                    for t in mail.threads
                ]
                inbox = f"Muse Mail：{mail.address}" if mail.address else "Muse Mail"
                return f"{inbox}\n{_info_list('邮件', rows)}"
            case "connectors":
                connected_only = value.casefold() != "all"
                connectors = await self.muse.list_connectors(connected_only=connected_only)
                states = {"connected": "已连接", "disconnected": "未连接"}
                return _info_list(
                    "已连接的连接器" if connected_only else "连接器",
                    [f"{item.name} · {states.get(item.state, item.state)}" for item in connectors],
                )
            case "activity":
                activities = await self.muse.list_cloud_activity()
                return _info_list(
                    "云端动态",
                    [
                        " · ".join(filter(None, (a.title, a.status, a.detail, a.created_at)))
                        for a in activities
                    ],
                )
            case "search":
                if not value:
                    return "用法：/info search <关键词>"
                hits = await self.muse.search_messages(value)
                return _info_list(
                    "搜索结果",
                    [
                        f"{_literal_label(h.session_title or h.session_id or 'Main Chat')} · {h.snippet}"
                        for h in hits
                    ],
                )
            case _:
                return usage()

    async def _status_reply(self) -> str:
        gateway = await self.muse.get_status()
        proxy = self._proxy_manager.summary()
        mode = "仅走代理" if proxy.proxy_only else ("已启用" if proxy.enabled else "直连")
        online = "、".join(
            status.channel.value
            for status in self.channels.statuses()
            if status.enabled and status.connected
        )
        tts_status = "未配置"
        if self.tts is not None:
            provider = self.tts.provider_name()
            voice = self.tts.effective_voice()
            tts_status = " · ".join(filter(None, ("" if provider == "edge" else provider, voice)))
        return (
            f"Muse 网关：{'已连接' if gateway.connected else '未连接'}，"
            f"{'已验证' if gateway.authenticated else '待验证'}\n"
            f"VM ID：{gateway.vm_id or '—'}\n在线频道：{online or '无'}\n"
            f"STT：{'已配置' if self.stt is not None and self.stt.is_configured() else '未配置'}"
            f" · TTS：{tts_status or '未配置'}\n"
            f"代理：{mode}"
        )

    async def _proxy_command(self, argument: str, channel: ChannelType) -> tuple[str, bool]:
        parts = argument.lower().split()
        if parts:
            if parts not in (["only", "on"], ["only", "off"]):
                return "用法：/proxy 或 /proxy only on|off", False
            try:
                view = await self._proxy_manager.set_proxy_only(self.config_store, parts[1] == "on")
            except ProxyValidationError as exc:
                return str(exc), False
            await self.store.record_activity(
                kind="network",
                title="已切换仅走代理模式",
                detail=f"仅走代理：{'开启' if view.proxy_only else '关闭'}",
                channel=channel.value,
            )

        summary = self._proxy_manager.summary()
        lines = [
            f"代理：{'启用' if summary.enabled else '关闭'}",
            f"仅走代理：{'开启' if summary.proxy_only else '关闭'}",
            f"全局代理：{summary.default_proxy_masked or '未配置'}",
            f"来源：{'运行时' if summary.source == 'runtime' else '环境变量'}",
        ]
        targets = {
            "muse": "https://muse.ai/",
            "telegram": "https://api.telegram.org/",
            "stt": self.settings.stt_api_base_url.strip(),
            "tts": "https://speech.platform.bing.com",
        }
        for scope in ALL_PROXY_SCOPES:
            try:
                proxy = self._proxy_manager.resolve(scope, target_url=targets.get(scope))
            except (ProxyRequiredError, ProxyValidationError):
                route = "已拦截"
            else:
                route = f"代理 {mask_proxy_url(proxy)}" if proxy else "直连"
            own = getattr(self.muse, "account_proxy", None) if scope == "muse" else None
            if isinstance(own, str) and own:
                route = f"账号代理 {mask_account_proxy(own)}"
            lines.append(f"{scope}：{route}")
        return "\n".join(lines), True

    async def _record_proxy_block(self, error: ProxyRequiredError, channel: ChannelType) -> None:
        await self.store.record_activity(
            level="warn",
            kind="network",
            title="已拦截直连请求",
            detail=str(error),
            channel=channel.value,
        )

    async def _open_session(
        self, binding: SessionBinding, argument: str, *, by_id: bool = False
    ) -> tuple[str, bool]:
        if not argument:
            command = "/use <会话ID>" if by_id else "/thread <序号|会话ID>"
            return f"用法：{command}。发送 /chats 查看会话。", False
        numeric = not by_id and argument.isascii() and argument.isdecimal() and len(argument) < 10
        sessions = self._cached_sessions(binding.conversation_key) if numeric else None
        if sessions is None:
            sessions = await self.muse.list_sessions()
        index = int(argument) if numeric else 0
        session = (
            sessions[index - 1]
            if 1 <= index <= len(sessions)
            else next((s for s in sessions if s.session_id == argument), None)
        )
        if session is None or session.archived:
            return "未找到该会话。发送 /chats 刷新列表。", False
        if session.session_id is not None:
            await self.store.set_kv(self._admin_link_key(binding, session.session_id), "1")
        await self._bind(binding, session)
        return f"已切换到：{_literal_label(session.title)}", True

    async def _approve(
        self, adapter: ChannelAdapter, message: InboundMessage, argument: str
    ) -> bool:
        parts = argument.split()
        if len(parts) != 2:
            await self._say(adapter, message, "用法：/approve <审批ID> <yes|no|选项ID>")
            return False
        approval_id, choice = parts
        callback = message if "callback_query" in message.raw else None
        try:
            result = await self._resolve_approval(
                approval_id,
                _DECISIONS.get(choice.lower(), choice),
                channel=message.channel,
                source=callback,
            )
        except ApprovalChoiceError as exc:
            await self._say(adapter, message, str(exc))
            return False
        if result is None:
            if callback is None:
                await self._say(adapter, message, "正在处理这条审批。")
            return False
        approval, edited = result
        ok = approval.status in ("approved", "denied")
        if edited:
            return ok
        return await self._say(adapter, message, self._approval_result(approval)) and ok

    async def _typing_and_progress(
        self, adapter: ChannelAdapter, message: InboundMessage
    ) -> str | None:
        if not adapter.supports_typing_heartbeat:
            with suppress(Exception):
                await adapter.send_typing(
                    message.chat_id, message.scope, thread_id=message.thread_id
                )
        try:
            return await adapter.send_progress(
                message.chat_id,
                _THINKING,
                scope=message.scope,
                reply_to_message_id=message.message_id or None,
                thread_id=message.thread_id,
            )
        except Exception:
            return None

    async def _prepare_inbound(
        self, adapter: ChannelAdapter, message: InboundMessage
    ) -> tuple[str, list[Attachment]] | None:
        text = message.text
        attachments = message.attachments
        voice = [a for a in attachments if a.kind in _AUDIO_KINDS]
        if message.is_voice_input and not voice:
            voice = [a for a in attachments if a.mime_type.startswith("audio/")]
        if voice or message.is_voice_input:
            if self.stt is None or not self.stt.is_configured():
                await self._say(
                    adapter,
                    message,
                    "语音转写尚未启用。请配置 STT_API_BASE_URL 和 STT_API_KEY，或改发文字。",
                )
                return None
            try:
                transcripts = [
                    await self.stt.transcribe(Path(a.local_path)) for a in voice if a.local_path
                ]
                transcript = "\n".join(part.strip() for part in transcripts if part.strip())
                if not transcript:
                    raise ValueError("No audio transcript")
            except ProxyRequiredError:
                raise
            except Exception:
                await self.store.record_activity(
                    level="warn", kind="media", title="语音转写失败", channel=message.channel.value
                )
                await self._say(adapter, message, "语音转写失败，请重发语音或改发文字。")
                return None
            text = "\n".join(part for part in (text.strip(), f"[语音转写] {transcript}") if part)
            attachments = [a for a in attachments if a not in voice]
        if quoted := message.reply_to_text.strip():
            sender = message.reply_to_sender.strip() or "原消息"
            text = f"[引用 {sender}]: {quoted[:500]}\n\n{text}"
        if not text.strip() and not attachments:
            return None
        if message.scope == ChatScope.GROUP:
            context = self._drain_group_context(self._conversation_key(message))
            if context:
                sender = (message.user_name or message.user_id or "群成员").strip()
                current = f"{sender}: {text.strip()}" if text.strip() else f"{sender}: [附件]"
                text = f"[群聊近期上下文]\n{context}\n\n[当前消息]\n{current}"
        return text, attachments

    async def _relay(
        self,
        adapter: ChannelAdapter,
        message: InboundMessage,
        binding: SessionBinding,
        *,
        prepared: tuple[str, list[Attachment]] | None = None,
    ) -> bool:
        if prepared is None:
            prepared = await self._prepare_inbound(adapter, message)
            if prepared is None:
                return False
        text, attachments = prepared
        progress_id = await self._typing_and_progress(adapter, message)
        last_edit = float("-inf")
        last_detail = ""
        pending_detail = ""
        flush_task: asyncio.Task[None] | None = None
        min_edit_interval = 0.8

        async def _apply_progress(detail: str) -> None:
            nonlocal last_edit, last_detail
            if not progress_id or not detail or detail == last_detail:
                return
            last_edit, last_detail = monotonic(), detail
            chunks = _outbound_chunks(f"{_THINKING}\n{detail}", message.channel)
            if chunks:
                await self._edit(adapter, message.chat_id, progress_id, chunks[0], message.scope)

        async def _flush_later(delay: float) -> None:
            nonlocal flush_task
            try:
                await asyncio.sleep(delay)
                if pending_detail and pending_detail != last_detail:
                    await _apply_progress(pending_detail)
            except asyncio.CancelledError:
                return
            finally:
                if flush_task is asyncio.current_task():
                    flush_task = None

        async def on_progress(detail: str) -> None:
            nonlocal pending_detail, flush_task
            detail = detail.strip()
            if not progress_id or not detail or detail == last_detail:
                return
            pending_detail = detail
            elapsed = monotonic() - last_edit
            if elapsed >= min_edit_interval:
                if flush_task is not None:
                    flush_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await flush_task
                    flush_task = None
                await _apply_progress(detail)
            elif flush_task is None:
                flush_task = asyncio.create_task(_flush_later(min_edit_interval - elapsed))

        try:
            try:
                reply = await self._send_to_muse(
                    text,
                    binding.muse_session_id,
                    attachments or None,
                    message.channel,
                    on_progress,
                    message=message,
                    origin=binding.conversation_key,
                )
            finally:
                if flush_task is not None:
                    flush_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await flush_task
        except (Exception, asyncio.CancelledError):
            if progress_id:
                with suppress(Exception):
                    await adapter.delete_message(message.chat_id, progress_id)
            raise

        messages = []
        if adapter.split_assistant_messages:
            messages = sorted(
                (
                    item for item in [*reply.messages, *reply.commentary_messages]
                    if item.role == "assistant"
                ),
                key=lambda item: item.seq,
            )
        last_index = next(
            (i for i in reversed(range(len(messages))) if not messages[i].is_commentary), None
        )
        if last_index is None:
            last_answer = MuseMessage(
                text=reply.text,
                attachments=reply.attachments,
                choices=reply.choices,
                credential_cards=reply.credential_cards,
            )
            messages.append(last_answer)
        else:
            # Retain reply-level output for clients that don't attach it to a specific bubble.
            last_answer = messages[last_index].model_copy()
            attachments_in_messages = [file for item in messages for file in item.attachments]
            last_answer.attachments = [
                *last_answer.attachments,
                *(file for file in reply.attachments if file not in attachments_in_messages),
            ]
            if not any(item.choices for item in messages if not item.is_commentary):
                last_answer.choices = reply.choices
            if not any(item.credential_cards for item in messages if not item.is_commentary):
                last_answer.credential_cards = reply.credential_cards
            messages[last_index] = last_answer

        ok = not reply.timed_out
        if (
            self.tts is not None
            and reply.text.strip()
            and (
                binding.voice_mode == VoiceMode.ON
                or (binding.voice_mode == VoiceMode.AUTO and message.is_voice_input)
            )
        ):
            fmt = "ogg" if message.channel == ChannelType.TELEGRAM else "mp3"
            try:
                path = await self.tts.synthesize(reply.text, self.settings.media_dir, fmt=fmt)
                last_answer.attachments.append(
                    Attachment(
                        kind=AttachmentKind.VOICE,
                        filename=path.name,
                        local_path=str(path),
                        mime_type={".ogg": "audio/ogg", ".wav": "audio/wav", ".flac": "audio/flac"}.get(
                            path.suffix.lower(), "audio/mpeg"
                        ),
                    )
                )
            except ProxyRequiredError as exc:
                await self._record_proxy_block(exc, message.channel)
                last_answer.text += f"\n\n语音合成：{exc}"
                ok = False
            except TTSAuthError as exc:
                await self.store.record_activity(
                    level="error",
                    kind="media",
                    title="TTS 密钥无效或已失效",
                    detail=str(exc),
                    channel=message.channel.value,
                    metadata={"provider": exc.provider, "status_code": exc.status_code},
                )
                last_answer.text += f"\n\n语音合成：{exc}"
                ok = False
            except TTSError as exc:
                await self.store.record_activity(
                    level="warn",
                    kind="media",
                    title="语音合成失败",
                    detail=str(exc),
                    channel=message.channel.value,
                    metadata={"provider": exc.provider, "status_code": exc.status_code},
                )
            except Exception:
                await self.store.record_activity(
                    level="warn", kind="media", title="语音合成失败", channel=message.channel.value
                )
        if (
            not last_answer.text.strip()
            and not last_answer.attachments
            and not last_answer.choices
            and not last_answer.credential_cards
        ):
            last_answer.text = (
                "Muse 回复超时，请稍后查看会话。" if reply.timed_out else "Muse 暂未返回内容。"
            )
        for item in messages:
            item_text = self._append_credential_notice(
                item.text,
                None if item.is_commentary else item.credential_cards,
                session_id=binding.muse_session_id,
            )
            reply_text, choice_buttons = self._format_choices_for_channel(
                message.channel,
                binding.conversation_key,
                item_text,
                None if item.is_commentary else item.choices,
                session_id=binding.muse_session_id,
            )
            try:
                if not await self._say(
                    adapter,
                    message,
                    reply_text,
                    attachments=item.attachments,
                    progress_id=progress_id,
                    buttons=choice_buttons,
                ):
                    return False
                if not item.is_commentary:
                    self._remember_choices(
                        binding.conversation_key, item.choices, session_id=binding.muse_session_id
                    )
            except Exception as exc:
                if message.channel != ChannelType.DINGTALK:
                    await self.store.record_activity(
                        level="error",
                        kind="channel",
                        title="消息发送失败",
                        channel=message.channel.value,
                        session_id=binding.muse_session_id,
                        metadata={"code": "DELIVERY_FAILED", **failure_fields(exc)},
                    )
                    raise
                await self._report_reply_failure(message.channel, item, exc)
                ok = False
            progress_id = None
        return ok

    @staticmethod
    def _append_credential_notice(
        text: str,
        cards: list[MuseCredentialCard] | None,
        *,
        session_id: str | None = None,
    ) -> str:
        notice = format_credential_cards_for_im(cards, session_id=session_id)
        if not notice:
            return text
        base = text.strip()
        return f"{base}\n\n{notice}" if base else notice

    @staticmethod
    def _open_options(choices: list[MuseChoiceGroup] | None) -> list[str]:
        options: list[str] = []
        for group in choices or []:
            if group.selected:
                continue
            for item in group.options:
                cleaned = item.strip()
                if cleaned and cleaned not in options:
                    options.append(cleaned)
        return options

    def _remember_choices(
        self,
        conversation_key: str,
        choices: list[MuseChoiceGroup] | None,
        *,
        session_id: str | None,
    ) -> None:
        """Let `/pick N` refer to these options. Call only once they were delivered."""
        options = self._open_options(choices)
        if not options:
            return
        self._chat_choices.pop(conversation_key, None)
        self._chat_choices[conversation_key] = (session_id, options)
        if len(self._chat_choices) > _APPROVAL_CARD_LIMIT:
            self._chat_choices.pop(next(iter(self._chat_choices)))

    def _format_choices_for_channel(
        self,
        channel: ChannelType,
        conversation_key: str,
        text: str,
        choices: list[MuseChoiceGroup] | None,
        *,
        session_id: str | None,
    ) -> tuple[str, list[list[dict[str, str]]] | None]:
        options = self._open_options(choices)
        if not options:
            return text, None

        base_text = text.strip() or "请选择以下选项："
        if channel in _BUTTON_CHANNELS:
            # Random, so a card from before a restart can never match a newer batch.
            batch_id = f"b{token_hex(4)}"
            buttons: list[list[dict[str, str]]] = []
            for idx, option in enumerate(options, 1):
                token = f"{batch_id}_{idx}"
                self._pick_tokens[token] = (
                    conversation_key,
                    batch_id,
                    option,
                    base_text,
                    session_id,
                )
                if len(self._pick_tokens) > _APPROVAL_CARD_LIMIT * 2:
                    self._pick_tokens.pop(next(iter(self._pick_tokens)))
                buttons.append([{"text": option, "callback_data": f"pick:{token}"}])
            return base_text, buttons

        numbered = "\n".join(f"{idx}. {option}" for idx, option in enumerate(options, 1))
        suffix = f"可选项（直接回复选项文字，或发送 /pick 序号）：\n{numbered}"
        return f"{base_text}\n\n{suffix}", None

    @staticmethod
    def _pick_alias_key(message: InboundMessage) -> str | None:
        """Feishu pushes address a private chat by open_id, but its callbacks by chat ID."""
        if message.channel == ChannelType.FEISHU and message.scope == ChatScope.PRIVATE:
            return make_route_id(message.channel, message.scope, message.user_id, None)
        return None

    def _resolve_pick(
        self, conversation_key: str, argument: str, *, alias_key: str | None = None
    ) -> tuple[str | None, str, bool, str | None]:
        """Return the option, its message, whether a button was used, and the session that asked."""
        raw = argument.strip()
        if not raw:
            return None, "", False, None
        entry = self._pick_tokens.get(raw)
        if entry is not None:
            owner_key, batch_id, option, base_text, session_id = entry
            if owner_key not in (conversation_key, alias_key):
                return None, "", True, None
            for token in [k for k, v in self._pick_tokens.items() if v[1] == batch_id]:
                self._pick_tokens.pop(token, None)
            return option, base_text, True, session_id
        if raw.isascii() and raw.isdecimal():
            index = int(raw)
            # Entries are re-inserted when shown, so the last match is what the user saw last.
            session_id, options = next(
                (
                    entry
                    for owner, entry in reversed(self._chat_choices.items())
                    if owner in (conversation_key, alias_key)
                ),
                (None, []),
            )
            if 1 <= index <= len(options):
                return options[index - 1], "", False, session_id
        return None, "", False, None

    @staticmethod
    async def _edit(
        adapter: ChannelAdapter,
        chat_id: str,
        progress_id: str,
        text: str,
        scope: ChatScope,
        *,
        buttons: list[list[dict[str, str]]] | None = None,
    ) -> bool:
        try:
            if buttons is not None:
                return await adapter.edit_progress(
                    chat_id, progress_id, text, scope=scope, buttons=buttons
                )
            return await adapter.edit_progress(chat_id, progress_id, text, scope=scope)
        except Exception:
            return False

    async def _say(
        self,
        adapter: ChannelAdapter,
        message: InboundMessage,
        text: str,
        *,
        attachments: list[Attachment] | None = None,
        progress_id: str | None = None,
        buttons: list[list[dict[str, str]]] | None = None,
    ) -> bool:
        try:
            await self._deliver(
                adapter,
                message.chat_id,
                text,
                attachments,
                scope=message.scope,
                thread_id=message.thread_id,
                reply_to=message.message_id or None,
                progress_id=progress_id,
                buttons=buttons,
            )
        except Exception as exc:
            proxy_error = exc if isinstance(exc, ProxyRequiredError) else exc.__cause__
            if not isinstance(proxy_error, ProxyRequiredError):
                raise
            await self._record_proxy_block(proxy_error, message.channel)
            return False
        return True

    async def _deliver(
        self,
        adapter: ChannelAdapter,
        chat_id: str,
        text: str,
        attachments: list[Attachment] | None = None,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        thread_id: str | None = None,
        reply_to: str | None = None,
        progress_id: str | None = None,
        buttons: list[list[dict[str, str]]] | None = None,
    ) -> None:
        chunks = _outbound_chunks(text, adapter.channel_type)
        if progress_id:
            if (
                not attachments
                and chunks
                and await self._edit(
                    adapter,
                    chat_id,
                    progress_id,
                    chunks[0],
                    scope,
                    buttons=buttons if len(chunks) == 1 else None,
                )
            ):
                chunks = chunks[1:]
            else:
                with suppress(Exception):
                    await adapter.delete_message(chat_id, progress_id)
        if not chunks and attachments:
            chunks = [""]
        for index, chunk in enumerate(chunks):
            await adapter.send(
                OutboundMessage(
                    channel=adapter.channel_type,
                    chat_id=chat_id,
                    scope=scope,
                    thread_id=thread_id,
                    text=chunk,
                    attachments=(attachments or []) if index == 0 else [],
                    buttons=(buttons or []) if index == len(chunks) - 1 else [],
                    reply_to_message_id=reply_to,
                )
            )

    @staticmethod
    async def _typing_heartbeat(adapter: ChannelAdapter, message: InboundMessage) -> None:
        while True:
            with suppress(Exception):
                await adapter.send_chat_action(
                    message.chat_id, "typing", scope=message.scope, thread_id=message.thread_id
                )
            await asyncio.sleep(4.0)

    async def _send_to_muse(
        self,
        text: str,
        session_id: str | None,
        attachments: list[Attachment] | None,
        channel: ChannelType,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
        *,
        message: InboundMessage | None = None,
        origin: str | None = None,
    ) -> MuseReply:
        async def send_and_attribute() -> MuseReply:
            target = None
            if origin and channel in (ChannelType.DINGTALK, ChannelType.TELEGRAM):
                target = FollowupTarget(origin, links_only=channel == ChannelType.TELEGRAM)
            direct = followup_target.set(target)
            try:
                with interjection_scope(origin):
                    reply = await self.muse.send_message(
                        text, session_id=session_id, attachments=attachments, on_progress=on_progress
                    )
            finally:
                followup_target.reset(direct)
            seqs = {
                item.seq
                for item in [*reply.messages, *reply.commentary_messages]
                if item.role == "assistant" and item.seq > 0
            }
            if session_id is None and reply.last_seq:
                seqs.add(reply.last_seq)
            prefix = "main" if session_id is None else f"session:{session_id}"
            for seq in sorted(seqs):
                await self.store.mark_event_handled(
                    f"{prefix}:seq:{seq}", origin_channel=channel.value
                )
            return reply

        started = monotonic()
        heartbeat = None
        adapter = self.channels.get(channel)
        if (
            message is not None
            and adapter is not None
            and adapter.supports_typing_heartbeat
        ):
            heartbeat = asyncio.create_task(self._typing_heartbeat(adapter, message))
        self._active_sessions[session_id] = self._active_sessions.get(session_id, 0) + 1
        if session_id is None:
            self._main_requests += 1
        try:
            if session_id is None:
                async with self._main_chat_lock:
                    reply = await send_and_attribute()
            else:
                reply = await send_and_attribute()
        finally:
            if session_id is None:
                self._main_requests -= 1
            if remaining := self._active_sessions[session_id] - 1:
                self._active_sessions[session_id] = remaining
            else:
                del self._active_sessions[session_id]
            if heartbeat is not None:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
        await self.store.record_activity(
            level="warn" if reply.timed_out else "success",
            kind="message",
            title="Muse 回复超时" if reply.timed_out else "Muse 已回复",
            channel=channel.value,
            session_id=session_id,
            metadata={
                "last_seq": reply.last_seq,
                "duration_ms": round((monotonic() - started) * 1000),
                "code": "MUSE_REPLY_TIMEOUT" if reply.timed_out else "MUSE_REPLY_OK",
            },
        )
        return reply

    async def poll_main_for_watcher(self, after_seq: int) -> list[MuseMessage]:
        return (await self.poll_session_for_watcher(None, after_seq, include_quoted=False)).messages

    async def poll_session_for_watcher(
        self, session_id: str | None, after_seq: int, *, include_quoted: bool = True
    ) -> PollEventsResult:
        # Hold Main Chat reads until the router has attributed every reply sequence.
        # The watcher can still poll approvals during an outstanding chat request.
        if session_id is None:
            if self._main_requests:
                return PollEventsResult(messages=[], safe_cursor=after_seq)
            async with self._main_chat_lock:
                return await self.muse.poll_session_events(
                    None, after_seq, include_quoted=include_quoted
                )
        if self._active_sessions.get(session_id, 0):
            return PollEventsResult(messages=[], safe_cursor=after_seq)
        result = await self.muse.poll_session_events(
            session_id, after_seq, include_quoted=include_quoted
        )
        # A turn can start while the side-chat poll awaits the gateway response.
        if self._active_sessions.get(session_id, 0):
            return PollEventsResult(messages=[], safe_cursor=after_seq)
        return result

    async def _interject_muse(
        self,
        text: str,
        session_id: str | None,
        attachments: list[Attachment] | None,
        channel: ChannelType,
        origin: str,
    ) -> bool:
        if not self.settings.muse_interject_enabled:
            return False
        with interjection_scope(origin):
            if not await self.muse.interject(text, session_id=session_id, attachments=attachments):
                return False
        await self.store.record_activity(
            level="success",
            kind="message",
            title="已插话",
            channel=channel.value,
            session_id=session_id,
        )
        return True

    async def send_from_web(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        interject: bool = False,
    ) -> MuseReply:
        session_id = session_id or None
        origin = ChannelType.WEB.value if interject else None
        if origin and await self._interject_muse(
            text, session_id, attachments, ChannelType.WEB, origin
        ):
            return MuseReply(session_id=session_id, interjected=True)
        return await self._send_to_muse(text, session_id, attachments, ChannelType.WEB, origin=origin)

    async def decide_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        channel: ChannelType,
        credential_id: str | None = None,
        captured_credential: bool = False,
    ) -> ApprovalRequest:
        if credential_id:
            approval = await self.muse.decide_approval(
                approval_id, decision, credential_id=credential_id
            )
        else:
            approval = await self.muse.decide_approval(approval_id, decision)
        if captured_credential and credential_id and approval.status == "approved":
            await self.muse.record_approval_credential_capture(approval_id, credential_id)
        if approval.status != "pending":
            if self.approval_monitor:
                self.approval_monitor.resolved(approval_id)
            self._settled_approvals[approval_id] = approval.status
            if len(self._settled_approvals) > _APPROVAL_CARD_LIMIT:
                del self._settled_approvals[next(iter(self._settled_approvals))]
        await self.store.record_activity(
            kind="approval",
            title="已提交审批决定",
            detail=approval.title,
            channel=channel.value,
            session_id=approval.session_id,
            metadata={"approval_id": approval.approval_id, "status": approval.status},
        )
        return approval

    @staticmethod
    def _approval_result(approval: ApprovalRequest) -> str:
        return f"审批 {approval.approval_id}：{_APPROVAL_STATUS[approval.status]}"

    @staticmethod
    def _settled_card_text(approval: ApprovalRequest, status: str) -> str:
        body = split_telegram_markdown(telegram_approval_text(approval))[-1]
        return f"{body.rstrip()}\n\n**{_APPROVAL_STATUS[status]}**"

    async def _resolve_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        channel: ChannelType,
        source: InboundMessage | ReactionEvent | None,
    ) -> tuple[ApprovalRequest, bool] | None:
        if approval_id in self._deciding_approvals:
            return None
        source_key = (source.channel, source.chat_id, source.message_id) if source else None
        if source_key is not None:
            if approval_id in self._settled_approvals:
                return None  # A callback already queued before the keyboard was removed.
            if self._approval_messages.get(source_key, approval_id) != approval_id:
                return None
        self._deciding_approvals.add(approval_id)
        try:
            approval = await self.decide_approval(approval_id, decision, channel=channel)
            if approval.status == "pending":
                return approval, False
            cards = (
                {source_key: source.scope} if source is not None and source_key is not None else {}
            )
            for key, pending in tuple(self._approval_messages.items()):
                if pending == approval_id:
                    del self._approval_messages[key]
                    if source_key and key[0] == source_key[0] == ChannelType.FEISHU:
                        if key[2] == source_key[2]:
                            continue  # Same card, addressed by open_id instead of chat ID.
                    if key[0] in _BUTTON_CHANNELS:
                        cards.setdefault(key, ChatScope.PRIVATE)
            original = self._approval_requests.pop(approval_id, None)
            edited = False
            result = self._settled_card_text(original or approval, approval.status)
            for (card_channel, chat_id, msg_id), scope in cards.items():
                if adapter := self.channels.get(card_channel):
                    card_edited = await self._edit(
                        adapter, chat_id, msg_id, result, scope, buttons=[]
                    )
                    if (card_channel, chat_id, msg_id) == source_key:
                        edited = card_edited
            return approval, edited
        finally:
            self._deciding_approvals.discard(approval_id)

    @staticmethod
    def _reaction_choice(approval: ApprovalRequest | None, approve: bool) -> str:
        if approval:
            # Prefer a one-time approval; a reaction does not choose a standing permission.
            candidates = []
            for choice in approval.choices:
                kind = choice.id.partition(":")[0].partition("@")[0].casefold()
                if approve:
                    if choice.style != "danger" and kind in ("allow_once", "approve", "yes"):
                        return choice.id
                    if choice.style == "primary" and "always" not in kind:
                        candidates.append(choice.id)
                elif choice.style == "danger" or kind in ("deny", "reject", "no"):
                    return choice.id
            if candidates:
                return candidates[0]
        return "yes" if approve else "no"

    async def handle_reaction(self, reaction: ReactionEvent) -> None:
        adapter = self.channels.get(reaction.channel)
        if (
            not adapter
            or not adapter.supports_reactions
            or (reaction.channel == ChannelType.TELEGRAM and not self.settings.telegram_reaction_approvals)
            or not reaction.added_emojis
            or not self._is_admin(reaction.channel, reaction.user_id)
        ):
            return
        if self.im_dispatch and await self.im_dispatch(reaction):
            return
        key = (reaction.channel, reaction.chat_id, reaction.message_id)
        if not (approval_id := self._approval_messages.get(key)):
            return
        emojis = set(reaction.added_emojis)
        approve = bool(emojis & _APPROVAL_REACTIONS)
        if approve == bool(emojis & _REJECTION_REACTIONS):
            return  # No decision emoji, or conflicting decisions in the same update.

        decision = self._reaction_choice(self._approval_requests.get(approval_id), approve)
        try:
            result = await self._resolve_approval(
                approval_id, decision, channel=reaction.channel, source=reaction
            )
        except MuseAuthError as exc:
            await self.handle_auth_error(str(exc))
            return
        except (MuseError, ProxyRequiredError) as exc:
            proxy_error = exc if isinstance(exc, ProxyRequiredError) else exc.__cause__
            if isinstance(proxy_error, ProxyRequiredError):
                await self._record_proxy_block(proxy_error, reaction.channel)
                feedback = str(proxy_error)
            else:
                feedback = "审批提交失败，请重试。"
        else:
            if result is None or result[1]:
                return
            feedback = self._approval_result(result[0])

        if adapter := self.channels.get(reaction.channel):
            with suppress(Exception):
                await self._deliver(
                    adapter,
                    reaction.chat_id,
                    feedback,
                    scope=reaction.scope,
                    thread_id=reaction.thread_id,
                    reply_to=reaction.message_id,
                )

    async def _notify_admins(
        self,
        deliver: Callable[[ChannelAdapter, str], Awaitable[object]],
    ) -> None:
        for adapter in self.channels.all():
            channel = adapter.channel_type
            if not self.owns_channel(channel):
                continue
            status = adapter.status()
            if not status.enabled or not status.connected:
                continue
            admins, _, _ = self._allowlists(channel)
            for chat_id in sorted(admins):
                if not self.owns_channel(channel):
                    break
                try:
                    await deliver(adapter, chat_id)
                except Exception as exc:
                    await self.store.record_activity(
                        level="warn",
                        kind="channel",
                        title="频道通知发送失败",
                        channel=channel.value,
                        metadata={"code": "DELIVERY_FAILED", **failure_fields(exc)},
                    )

    def _connected_adapter(self, channel: ChannelType) -> ChannelAdapter | None:
        if adapter := self.channels.get(channel):
            status = adapter.status()
            if status.enabled and status.connected:
                return adapter
        return None

    async def deliver_to_target(
        self,
        channel: ChannelType,
        scope: ChatScope,
        chat_id: str,
        text: str,
        attachments: list[Attachment] | None = None,
        *,
        thread_id: str | None = None,
    ) -> None:
        adapter = self._connected_adapter(channel)
        if adapter is None:
            raise ValueError(f"{channel} 频道未启用或未连接。")
        await self._deliver(adapter, chat_id, text, attachments, scope=scope, thread_id=thread_id)

    async def _deliver_push(
        self,
        targets: list[dict[str, Any]],
        text: str,
        attachments: list[Attachment] | None = None,
        *,
        choices: list[MuseChoiceGroup] | None = None,
        session_id: str | None = None,
        manual: bool = False,
    ) -> dict[str, Any]:
        async def deliver(target: dict[str, Any]) -> PushDeliveryItem:
            error = None
            try:
                adapter = self._connected_adapter(target["channel"])
                if adapter is None:
                    raise ValueError(f"{target['channel']} 频道未启用或未连接。")
                target_thread = target["thread_id"] if target["scope"] == ChatScope.GROUP else None
                target_key = make_route_id(
                    target["channel"], target["scope"], target["chat_id"], target_thread
                )
                delivery_text, choice_buttons = self._format_choices_for_channel(
                    target["channel"], target_key, text, choices, session_id=session_id
                )
                await self._deliver(
                    adapter,
                    target["chat_id"],
                    delivery_text,
                    attachments,
                    scope=target["scope"],
                    thread_id=target["thread_id"],
                    buttons=choice_buttons,
                )
                self._remember_choices(target_key, choices, session_id=session_id)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            return PushDeliveryItem(**target, ok=error is None, error=error)

        eligible = [
            target
            for target in targets
            if manual or self.owns_channel(target["channel"])
        ]
        deliveries: list[PushDeliveryItem] = list(
            await asyncio.gather(*(deliver(target) for target in eligible))
        )
        sent = sum(item.ok for item in deliveries)
        failed = len(deliveries) - sent
        return {
            "ok": sent > 0 and failed == 0,
            "sent_count": sent,
            "failed_count": failed,
            "deliveries": [item.model_dump(mode="json") for item in deliveries],
        }

    async def _record_push(
        self,
        title: str,
        result: dict[str, Any],
        *,
        message: MuseMessage | None = None,
        binding: SessionBinding | None = None,
    ) -> None:
        sent, failed = result["sent_count"], result["failed_count"]
        detail = (
            f"已发送 {sent} 个，失败 {failed} 个。"
            if result["deliveries"]
            else "未找到可达的 IM 接收对象。"
        )
        metadata = {"sent_count": sent, "failed_count": failed, "targets": result["deliveries"]}
        if message is not None:
            metadata.update(seq=message.seq, message_id=message.message_id)
            if message.text:
                preview = message.text[:200]
                detail = preview if result["ok"] else f"{detail} {preview}"
        session_id = message.session_id if message is not None else None
        await self.store.record_activity(
            level="info" if result["ok"] else "warn",
            kind="push",
            title=title,
            detail=detail,
            channel=binding.channel.value if binding else None,
            session_id=binding.muse_session_id if binding else session_id,
            metadata=metadata,
        )

    async def _report_reply_failure(
        self, channel: ChannelType, item: MuseMessage, exc: Exception
    ) -> None:
        # A transport timeout can follow a successful write. Never replay the bubble
        # (or expose its signed webhook URL); keep the other replies deliverable.
        await self.store.record_activity(
            level="error",
            kind="message",
            channel=channel.value,
            title="钉钉回复未确认送达"
            if channel == ChannelType.DINGTALK
            else "Telegram 回复未确认送达",
            detail="请在对话台查看原文。",
            session_id=item.session_id,
            metadata={
                "seq": item.seq,
                "error": type(exc).__name__,
                "code": "DELIVERY_FAILED",
                **failure_fields(exc),
            },
        )

    async def deliver_followup(self, message: FollowupMessage) -> bool:
        """Deliver a continuation as a reply, never as a broadcast. False defers it."""
        binding = await self.store.get_binding(message.origin)
        if not binding or binding.muse_session_id != message.session_id:
            return True
        channel = binding.channel
        if not self.owns_channel(channel):
            return True
        admins, users, groups = self._allowlists(channel)
        if binding.scope == ChatScope.GROUP:
            allowed = binding.chat_id in groups
        else:
            allowed = binding.chat_id in users and (
                binding.chat_id in admins or not await self._needs_side_chat(binding)
            )
        if not allowed:
            return True
        adapter = self._connected_adapter(channel)
        lock = self._conversation_locks.get(binding.conversation_key)
        if not adapter or (lock and lock.locked()):
            return False
        base_text = self._append_credential_notice(
            message.text, message.credential_cards, session_id=message.session_id
        )
        text, buttons = self._format_choices_for_channel(
            channel, binding.conversation_key, base_text, message.choices, session_id=binding.muse_session_id
        )
        try:
            await self._deliver(
                adapter,
                binding.chat_id,
                text,
                message.attachments,
                scope=binding.scope,
                thread_id=parse_thread_id_from_conversation_key(binding.conversation_key),
                buttons=buttons,
            )
            self._remember_choices(
                binding.conversation_key, message.choices, session_id=binding.muse_session_id
            )
        except Exception as exc:
            await self._report_reply_failure(channel, message, exc)
            return True
        await self.store.record_activity(
            kind="message",
            title="已发送 Muse 后续回复",
            channel=channel.value,
            session_id=message.session_id,
            metadata={"seq": message.seq},
        )
        return True

    async def handle_proactive_message(self, message: MuseMessage) -> None:
        if not self.push_manager.config.enabled:
            return
        bindings = await self.store.list_bindings()
        config = self.push_manager.config
        if not config.enabled:
            return
        targets = self.push_manager.resolve_targets(self.channels, known_bindings=bindings)
        if not any(self.owns_channel(c) for c in IM_CHANNELS):
            return
        text = self._append_credential_notice(
            message.text, message.credential_cards, session_id=message.session_id
        )
        if config.include_source_prefix and text:
            text = f"{_PUSH_PREFIX}\n{text}"
        result = await self._deliver_push(
            targets, text, message.attachments, choices=message.choices, session_id=message.session_id
        )
        await self._record_push("Muse 主动消息", result, message=message)

    async def handle_bound_session_message(self, binding: SessionBinding, message: MuseMessage) -> None:
        config = self.push_manager.config
        if (
            not config.enabled
            or not self.owns_channel(binding.channel)
            or binding.channel.value not in config.channels
            or self._connected_adapter(binding.channel) is None
        ):
            return
        target = dict(
            channel=binding.channel,
            scope=binding.scope,
            chat_id=binding.chat_id,
            thread_id=parse_thread_id_from_conversation_key(binding.conversation_key),
            label=binding.muse_session_title,
            source="binding",
        )
        text = self._append_credential_notice(
            message.text, message.credential_cards, session_id=message.session_id
        )
        if config.include_source_prefix and text:
            text = f"[Muse 子对话推送 · {_literal_label(binding.muse_session_title)}]\n{text}"
        result = await self._deliver_push(
            [target], text, message.attachments, choices=message.choices, session_id=message.session_id
        )
        await self._record_push("Muse 子对话主动消息", result, message=message, binding=binding)

    async def send_proactive_manual(
        self,
        text: str,
        *,
        channels: list[str] | None = None,
        route_ids: list[str] | None = None,
        include_prefix: bool = False,
        target: dict[str, Any] | None = None,
        known_bindings: list[SessionBinding] | None = None,
    ) -> dict[str, Any]:
        if not text.strip():
            raise ValueError("请输入要发送的消息。")
        if target is not None:
            fields = ("channel", "scope", "chat_id", "thread_id")
            destination = normalize_push_route(
                {key: target[key] for key in fields if key in target}
            )
            if self._connected_adapter(destination.channel) is None:
                raise ValueError(f"{destination.channel.value} 频道未启用或未连接，请检查连接。")
            targets = [
                destination.model_dump(include={"channel", "scope", "chat_id", "thread_id"})
                | {"label": "", "source": "manual"}
            ]
        else:
            targets = self.push_manager.resolve_targets(
                self.channels,
                only_channels=channels,
                only_route_ids=route_ids,
                known_bindings=known_bindings
                if known_bindings is not None
                else await self.store.list_bindings(),
            )
        if not targets:
            raise ValueError(
                "未找到可达的 IM 接收对象。请检查频道连接，或添加接收对象（/push here）。"
            )
        if include_prefix:
            text = f"{_PUSH_PREFIX}\n{text}"
        result = await self._deliver_push(targets, text, manual=True)
        await self._record_push("主动发送 IM 消息", result)
        return result

    async def _yolo_command(self, argument: str, channel: ChannelType) -> tuple[str, bool]:
        arg = argument.strip().lower()
        if arg in ("", "status"):
            state = "已开启（自动批准 Muse 审批请求）" if self.settings.muse_yolo_mode else "已关闭"
            return f"YOLO 模式：{state}\n用法：/yolo [on|off|status]", True
        if arg not in ("on", "off"):
            return "用法：/yolo [on|off|status]", False
        enabled = arg == "on"
        if self.save_yolo is not None:
            await self.save_yolo(enabled)
        elif self.settings_manager is not None:
            await self.settings_manager.update(self.store, {"muse": {"yolo_mode": enabled}})
        else:
            self.settings.muse_yolo_mode = enabled
        if enabled and self.wake_watcher is not None:
            self.wake_watcher()
        await self.store.record_activity(
            kind="approval",
            title=f"已{'开启' if enabled else '关闭'} YOLO 自动审批模式",
            channel=channel.value,
            metadata={"yolo_mode": enabled},
        )
        return (
            "YOLO 模式已开启：当前账号的 Muse 审批请求将全部自动放行。"
            if enabled
            else "YOLO 模式已关闭：Muse 审批请求将恢复人工确认。",
            True,
        )

    @staticmethod
    def _yolo_choice(approval: ApprovalRequest) -> str | None:
        # Prefer allowing this request, so switching YOLO off still takes effect.
        allowed = {}
        for item in approval.choices:
            if item.style != "danger":
                kind = item.id.partition(":")[0].partition("@")[0].casefold()
                allowed.setdefault(kind, item.id)
        for kind in ("allow_once", "approve", "yes", "allow", "allow_session", "allow_always"):
            if kind in allowed:
                return allowed[kind]
        return "yes" if not approval.choices else None

    async def _auto_approve(self, approval: ApprovalRequest) -> None:
        aid = approval.approval_id
        failures, due = self._yolo_retries.get(aid, (0, 0))
        if aid in self._deciding_approvals or monotonic() < due:
            return
        decision = self._yolo_choice(approval)
        started = monotonic()
        result = None
        failure_code = "YOLO_UNCONFIRMED" if decision else "YOLO_NO_ALLOW"
        failure = {}
        if decision:
            try:
                result = await self._resolve_approval(
                    aid, decision, channel=ChannelType.WEB, source=None
                )
            except MuseAuthError as exc:
                await self.handle_auth_error(str(exc))
                return
            except (MuseError, ProxyRequiredError, TimeoutError) as exc:
                failure = failure_fields(exc)
                if failure.get("failure") == "timeout":
                    failure_code = "YOLO_SUBMIT_TIMEOUT"
                proxy_error = exc if isinstance(exc, ProxyRequiredError) else exc.__cause__
                if isinstance(proxy_error, ProxyRequiredError) and not failures:
                    await self._record_proxy_block(proxy_error, ChannelType.WEB)

        status = result[0].status if result else "unknown"
        meta = {
            "approval_id": aid,
            "yolo": True,
            "status": status,
            "duration_ms": round((monotonic() - started) * 1000),
        }
        if status in ("approved", "denied", "expired"):
            self._yolo_retries.pop(aid, None)
            await self.store.record_activity(
                kind="approval",
                level="success" if status == "approved" else "warn",
                title={
                    "approved": "YOLO 模式已自动批准",
                    "denied": "Muse 未允许此操作",
                    "expired": "Muse 审批请求已过期",
                }[status],
                detail=approval.title,
                session_id=approval.session_id,
                metadata={**meta, "code": "YOLO_" + status.upper(), "failures": failures},
            )
            return

        # A timeout may follow a successful write. Only a fresh list AND a fresh
        # detail read showing the same pending ID can trigger another decision.
        failures += 1
        delay = retry_delay(failures)
        self._yolo_retries[aid] = (failures, monotonic() + delay)
        if len(self._yolo_retries) > _APPROVAL_CARD_LIMIT:
            self._yolo_retries.pop(next(iter(self._yolo_retries)))
        if failures & (failures - 1) == 0:
            await self.store.record_activity(
                level="warn",
                kind="approval",
                title="YOLO 正在等待审批确认" if decision else "Muse 未提供允许选项",
                detail="下次检查时将重新核对请求状态。",
                session_id=approval.session_id,
                metadata={
                    **meta,
                    "code": failure_code,
                    **failure,
                    "failures": failures,
                    "retry_sec": delay,
                },
            )

    async def handle_approval_event(self, approval: ApprovalRequest) -> None:
        if approval.approval_id in self._settled_approvals:
            if self.approval_monitor:
                self.approval_monitor.resolved(approval.approval_id)
            return
        if self.settings.muse_yolo_mode:
            await self._auto_approve(approval)
            return

        self._yolo_retries.pop(approval.approval_id, None)

        if approval.approval_id in self._notified_approvals:
            return
        self._notified_approvals[approval.approval_id] = None
        if len(self._notified_approvals) > _APPROVAL_CARD_LIMIT:
            del self._notified_approvals[next(iter(self._notified_approvals))]

        async def send_card(adapter: ChannelAdapter, chat_id: str) -> None:
            if approval.approval_id in self._settled_approvals:
                return
            # Watcher approvals are private admin notifications, without an inbound topic.
            message_id = await adapter.send_approval(chat_id, approval, thread_id=None)
            if message_id is None:
                return
            if status := self._settled_approvals.get(approval.approval_id):
                # Another admin can decide while this copy is still being delivered.
                if adapter.channel_type in _BUTTON_CHANNELS:
                    await self._edit(
                        adapter,
                        chat_id,
                        message_id,
                        self._settled_card_text(approval, status),
                        ChatScope.PRIVATE,
                        buttons=[],
                    )
                return
            key = (adapter.channel_type, chat_id, message_id)
            evicted = self._approval_messages.pop(key, None)
            self._approval_messages[key] = approval.approval_id
            self._approval_requests[approval.approval_id] = approval
            if len(self._approval_messages) > _APPROVAL_CARD_LIMIT:
                evicted = self._approval_messages.pop(next(iter(self._approval_messages)))
            if evicted and evicted not in self._approval_messages.values():
                self._approval_requests.pop(evicted, None)

        await self._notify_admins(send_card)
        await self.store.record_activity(
            kind="approval",
            title="Muse 请求审批",
            detail=approval.title,
            session_id=approval.session_id,
            metadata={"approval_id": approval.approval_id},
        )

    async def handle_auth_error(self, error_detail: str) -> None:
        await self._notify_admins(
            lambda adapter, chat_id: self._deliver(adapter, chat_id, _AUTH_ALERT)
        )
        await self.store.record_activity(
            level="error", kind="auth", title=_AUTH_ALERT, detail=error_detail
        )
