"""Authorize inbound messages, route conversations, and deliver Muse replies."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.formatter import format_for_channel
from muse_connect.models import (
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    InboundMessage,
    MuseMessage,
    MuseReply,
    MuseSession,
    OutboundMessage,
    SessionBinding,
    VoiceMode,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError, MuseGatewayError
from muse_connect.proxy import (
    ALL_PROXY_SCOPES,
    ProxyManager,
    ProxyRequiredError,
    ProxyValidationError,
    mask_proxy_url,
)
from muse_connect.store import StateStore

if TYPE_CHECKING:
    from muse_connect.media.stt import STTClient
    from muse_connect.media.tts import TTSClient

_PRIVATE_ADMIN_COMMANDS = {"/main", "/chats", "/thread", "/open"}
_ADMIN_COMMANDS = _PRIVATE_ADMIN_COMMANDS | {"/status", "/approve", "/proxy"}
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
_THINKING = "Muse 正在思考…"
_AUTH_ALERT = "Muse Cookie 已失效或未配置。请在 Web 控制台更新 hatch_sess。"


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
    ) -> None:
        self.settings = settings
        self.muse = muse
        self.store = store
        self.channels = channels
        self.stt = stt
        self.tts = tts
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._main_chat_lock = asyncio.Lock()
        self._main_requests = 0
        self._conversation_locks: dict[str, asyncio.Lock] = {}
        self._session_lists: dict[str, list[MuseSession]] = {}

    def _allowlists(self, channel: ChannelType) -> tuple[set[str], set[str], set[str]]:
        if channel == ChannelType.QQ:
            return self.settings.qq_admins, self.settings.qq_users, self.settings.qq_groups
        if channel == ChannelType.TELEGRAM:
            return (
                self.settings.telegram_admins,
                self.settings.telegram_users,
                self.settings.telegram_groups,
            )
        return set(), set(), set()

    async def handle_inbound(self, message: InboundMessage) -> None:
        admins, users, groups = self._allowlists(message.channel)
        is_admin = message.user_id in admins
        is_group = message.scope == ChatScope.GROUP
        text = message.text.strip()
        command, argument = "", ""
        if text.startswith("/"):
            words = text.split(maxsplit=1)
            command = words[0].partition("@")[0].lower()
            argument = words[1] if len(words) > 1 else ""

        allowed = (
            message.chat_id in groups and (message.mentioned_bot or bool(command))
            if is_group
            else message.user_id in users
        )
        key = self.store.make_conversation_key(message.channel, message.scope, message.chat_id)
        adapter = self.channels.get(message.channel)
        if not allowed:
            await self.store.record_activity(
                level="warn",
                kind="channel",
                title="已忽略消息",
                detail=key,
                channel=message.channel.value,
            )
            return
        if adapter is None:
            return
        if command in _ADMIN_COMMANDS and (
            not is_admin or (is_group and command in _PRIVATE_ADMIN_COMMANDS)
        ):
            await self._say(
                adapter,
                message,
                "此命令仅供管理员使用。" if not is_admin else "请在私聊使用此命令。",
            )
            return

        try:
            # An in-flight message may be waiting for this very approval.
            if command == "/approve":
                await self._say(adapter, message, await self._approve(argument, message.channel))
                return
            if command == "/proxy":
                response = await self._proxy_command(argument, message.channel)
                await self._say(adapter, message, response)
                return
            if command == "/status":
                await self._say(adapter, message, await self._status_reply())
                return
            lock = self._conversation_locks.setdefault(key, asyncio.Lock())
            async with lock:
                binding = await self.store.get_binding(key)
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
                    await self._say(adapter, message, f"已创建并绑定：{session.title}")
                    return
                if (is_group or not is_admin) and await self._needs_side_chat(binding):
                    label = "群聊" if is_group else "私聊"
                    await self._new_side_chat(
                        binding, f"{message.channel.value} {label} {message.chat_id}"
                    )
                elif new_binding:
                    await self.store.upsert_binding(binding)

                if command:
                    await self._handle_command(
                        adapter, message, binding, is_admin, command, argument
                    )
                else:
                    await self._relay(adapter, message, binding)
        except MuseAuthError as exc:
            await self.handle_auth_error(str(exc))
            await self._say(adapter, message, _AUTH_ALERT)
        except (MuseError, ProxyRequiredError) as exc:
            proxy_error = exc if isinstance(exc, ProxyRequiredError) else exc.__cause__
            if isinstance(proxy_error, ProxyRequiredError):
                await self._record_proxy_block(proxy_error, message.channel)
                await self._say(adapter, message, str(proxy_error))
                return
            await self.store.record_activity(
                level="error",
                kind="message",
                title="Muse 请求失败",
                channel=message.channel.value,
            )
            await self._say(adapter, message, "Muse 请求失败，请稍后重试或在 Web 控制台检查连接。")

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
    ) -> None:
        match command:
            case "/help":
                lines = ["/help 帮助 · /new [标题] 新建会话 · /voice [auto|on|off] 语音模式"]
                if is_admin:
                    lines.append("/status 服务状态 · /approve <ID> <yes|no|选项ID> 处理审批")
                    lines.append("/proxy 查看代理 · /proxy only on|off 切换仅走代理")
                    if message.scope == ChatScope.PRIVATE:
                        lines.append(
                            "/main 主对话 · /chats 会话列表 · /thread 或 /open <序号|ID> 切换会话"
                        )
                lines.extend(
                    (
                        f"当前会话：{binding.muse_session_title}",
                        f"语音模式：{binding.voice_mode.value}",
                    )
                )
                response = "\n".join(lines)
            case "/main":
                await self._bind(binding, MuseSession(is_main=True))
                response = "已切换到主对话（Main Chat）。"
            case "/chats":
                sessions = await self.muse.list_sessions()
                self._session_lists[binding.conversation_key] = sessions
                response = (
                    "\n".join(
                        f"{index}. {session.title}"
                        + (
                            f" [{session.session_id}]"
                            if session.session_id is not None
                            else " · 主对话"
                        )
                        for index, session in enumerate(sessions, 1)
                    )
                    or "暂无会话。"
                )
            case "/thread" | "/open":
                response = await self._open_session(binding, argument)
            case "/voice":
                if argument:
                    try:
                        binding.voice_mode = VoiceMode(argument.lower())
                    except ValueError:
                        await self._say(adapter, message, "用法：/voice [auto|on|off]")
                        return
                    await self.store.upsert_binding(binding)
                response = f"语音模式：{binding.voice_mode.value}"
            case _:
                response = "未知命令。发送 /help 查看可用命令。"
        await self._say(adapter, message, response)

    async def _status_reply(self) -> str:
        gateway = await self.muse.get_status()
        proxy = self._proxy_manager.summary()
        mode = "仅走代理" if proxy.proxy_only else ("已启用" if proxy.enabled else "直连")
        online = "、".join(
            status.channel.value
            for status in self.channels.statuses()
            if status.enabled and status.connected
        )
        return (
            f"Muse 网关：{'已连接' if gateway.connected else '未连接'}，"
            f"{'已验证' if gateway.authenticated else '待验证'}\n"
            f"VM ID：{gateway.vm_id or '—'}\n在线频道：{online or '无'}\n"
            f"STT：{'已配置' if self.stt is not None and self.stt.is_configured() else '未配置'}"
            f" · TTS：{self.settings.tts_voice if self.tts is not None else '未配置'}\n"
            f"代理：{mode}"
        )

    async def _proxy_command(self, argument: str, channel: ChannelType) -> str:
        parts = argument.lower().split()
        if parts:
            if parts not in (["only", "on"], ["only", "off"]):
                return "用法：/proxy 或 /proxy only on|off"
            try:
                view = await self._proxy_manager.set_proxy_only(self.store, parts[1] == "on")
            except ProxyValidationError as exc:
                return str(exc)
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
            lines.append(f"{scope}：{route}")
        return "\n".join(lines)

    async def _record_proxy_block(self, error: ProxyRequiredError, channel: ChannelType) -> None:
        await self.store.record_activity(
            level="warn",
            kind="network",
            title="已拦截直连请求",
            detail=str(error),
            channel=channel.value,
        )

    async def _open_session(self, binding: SessionBinding, argument: str) -> str:
        if not argument:
            return "用法：/thread <序号|会话ID>。发送 /chats 查看会话。"
        numeric = argument.isascii() and argument.isdecimal() and len(argument) < 10
        sessions = self._session_lists.get(binding.conversation_key) if numeric else None
        if sessions is None:
            sessions = await self.muse.list_sessions()
        index = int(argument) if numeric else 0
        session = (
            sessions[index - 1]
            if 1 <= index <= len(sessions)
            else next((s for s in sessions if s.session_id == argument), None)
        )
        if session is None:
            return "未找到该会话。发送 /chats 刷新列表。"
        if session.session_id is not None:
            await self.store.set_kv(self._admin_link_key(binding, session.session_id), "1")
        await self._bind(binding, session)
        return f"已切换到：{session.title}"

    async def _approve(self, argument: str, channel: ChannelType) -> str:
        parts = argument.split()
        if len(parts) != 2:
            return "用法：/approve <审批ID> <yes|no|选项ID>"
        approval_id, choice = parts
        approval = await self.decide_approval(
            approval_id, _DECISIONS.get(choice.lower(), choice), channel=channel
        )
        return f"审批 {approval.approval_id}：{_APPROVAL_STATUS[approval.status]}"

    async def _typing_and_progress(
        self, adapter: ChannelAdapter, message: InboundMessage
    ) -> str | None:
        with suppress(Exception):
            await adapter.send_typing(message.chat_id, message.scope)
        try:
            return await adapter.send_progress(
                message.chat_id,
                _THINKING,
                scope=message.scope,
                reply_to_message_id=message.message_id or None,
            )
        except Exception:
            return None

    async def _relay(
        self, adapter: ChannelAdapter, message: InboundMessage, binding: SessionBinding
    ) -> None:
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
                return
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
                return
            text = "\n".join(part for part in (text.strip(), f"[语音转写] {transcript}") if part)
            attachments = [a for a in attachments if a not in voice]
        if not text.strip() and not attachments:
            return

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
            chunks = format_for_channel(f"{_THINKING}\n{detail}", message.channel)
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
                    flush_task = None
                await _apply_progress(detail)
            elif flush_task is None:
                flush_task = asyncio.create_task(_flush_later(min_edit_interval - elapsed))

        try:
            reply = await self._send_to_muse(
                text, binding.muse_session_id, attachments or None, message.channel, on_progress
            )
        except (MuseError, ProxyRequiredError, asyncio.CancelledError):
            if flush_task is not None:
                flush_task.cancel()
                with suppress(asyncio.CancelledError):
                    await flush_task
            if progress_id:
                with suppress(Exception):
                    await adapter.delete_message(message.chat_id, progress_id)
            raise
        finally:
            if flush_task is not None:
                flush_task.cancel()
                with suppress(asyncio.CancelledError):
                    await flush_task

        outbound = list(reply.attachments)
        reply_text = reply.text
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
                outbound.append(
                    Attachment(
                        kind=AttachmentKind.VOICE,
                        filename=path.name,
                        local_path=str(path),
                        mime_type="audio/ogg" if path.suffix.lower() == ".ogg" else "audio/mpeg",
                    )
                )
            except ProxyRequiredError as exc:
                await self._record_proxy_block(exc, message.channel)
                reply_text = f"{reply.text}\n\n语音合成：{exc}"
            except Exception:
                await self.store.record_activity(
                    level="warn", kind="media", title="语音合成失败", channel=message.channel.value
                )
        if not reply_text.strip() and not outbound:
            reply_text = (
                "Muse 回复超时，请稍后查看会话。" if reply.timed_out else "Muse 暂未返回内容。"
            )
        await self._say(adapter, message, reply_text, attachments=outbound, progress_id=progress_id)

    @staticmethod
    async def _edit(
        adapter: ChannelAdapter, chat_id: str, progress_id: str, text: str, scope: ChatScope
    ) -> bool:
        try:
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
    ) -> None:
        try:
            await self._deliver(
                adapter,
                message.chat_id,
                text,
                attachments,
                scope=message.scope,
                reply_to=message.message_id or None,
                progress_id=progress_id,
            )
        except Exception as exc:
            proxy_error = exc if isinstance(exc, ProxyRequiredError) else exc.__cause__
            if not isinstance(proxy_error, ProxyRequiredError):
                raise
            await self._record_proxy_block(proxy_error, message.channel)

    async def _deliver(
        self,
        adapter: ChannelAdapter,
        chat_id: str,
        text: str,
        attachments: list[Attachment] | None = None,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        reply_to: str | None = None,
        progress_id: str | None = None,
    ) -> None:
        chunks = format_for_channel(text, adapter.channel_type) if text.strip() else []
        if progress_id:
            if (
                not attachments
                and chunks
                and await self._edit(adapter, chat_id, progress_id, chunks[0], scope)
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
                    text=chunk,
                    attachments=(attachments or []) if index == 0 else [],
                    reply_to_message_id=reply_to,
                )
            )

    async def _send_to_muse(
        self,
        text: str,
        session_id: str | None,
        attachments: list[Attachment] | None,
        channel: ChannelType,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> MuseReply:
        async def send() -> MuseReply:
            return await self.muse.send_message(
                text, session_id=session_id, attachments=attachments, on_progress=on_progress
            )

        if session_id is None:
            self._main_requests += 1
            try:
                async with self._main_chat_lock:
                    reply = await send()
                    seqs = {m.seq for m in reply.messages if m.role == "assistant"} | {
                        reply.last_seq
                    }
                    for seq in sorted(seqs):
                        await self.store.mark_event_handled(
                            f"main:seq:{seq}", origin_channel=channel.value
                        )
            finally:
                self._main_requests -= 1
        else:
            reply = await send()
        await self.store.record_activity(
            level="warn" if reply.timed_out else "success",
            kind="message",
            title="Muse 回复超时" if reply.timed_out else "Muse 已回复",
            channel=channel.value,
            session_id=session_id,
            metadata={"last_seq": reply.last_seq},
        )
        return reply

    async def poll_main_for_watcher(self, after_seq: int) -> list[MuseMessage]:
        # Hold Main Chat reads until the router has attributed every reply sequence.
        # The watcher can still poll approvals during an outstanding chat request.
        if self._main_requests:
            return []
        async with self._main_chat_lock:
            return await self.muse.poll_main_events(after_seq)

    async def send_from_web(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
    ) -> MuseReply:
        return await self._send_to_muse(text, session_id, attachments, ChannelType.WEB)

    async def decide_approval(
        self, approval_id: str, decision: str, *, channel: ChannelType
    ) -> ApprovalRequest:
        approval = await self.muse.decide_approval(approval_id, decision)
        await self.store.record_activity(
            kind="approval",
            title="已提交审批决定",
            detail=approval.title,
            channel=channel.value,
            session_id=approval.session_id,
            metadata={"approval_id": approval.approval_id, "status": approval.status},
        )
        return approval

    async def _notify_admins(
        self,
        deliver: Callable[[ChannelAdapter, str], Awaitable[object]],
        *,
        push_only: bool = False,
    ) -> None:
        for adapter in self.channels.all():
            channel = adapter.channel_type
            if push_only and channel.value not in self.settings.push_targets:
                continue
            status = adapter.status()
            if not status.enabled or not status.connected:
                continue
            admins, _, _ = self._allowlists(channel)
            for chat_id in sorted(admins):
                try:
                    await deliver(adapter, chat_id)
                except Exception:
                    await self.store.record_activity(
                        level="warn",
                        kind="channel",
                        title="频道通知发送失败",
                        channel=channel.value,
                    )

    async def handle_proactive_message(self, message: MuseMessage) -> None:
        await self._notify_admins(
            lambda adapter, chat_id: self._deliver(
                adapter, chat_id, message.text, message.attachments
            ),
            push_only=True,
        )
        await self.store.record_activity(
            kind="push",
            title="Muse 主动消息",
            detail=message.text[:200],
            session_id=message.session_id,
            metadata={"seq": message.seq, "message_id": message.message_id},
        )

    async def handle_approval_event(self, approval: ApprovalRequest) -> None:
        await self._notify_admins(lambda adapter, chat_id: adapter.send_approval(chat_id, approval))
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
