"""Telegram Bot API channel with long polling, rich messages, and inline controls."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.core.formatter import (
    markdown_to_telegram_html,
    split_telegram_markdown,
    telegram_approval_text,
)
from muse_connect.models import (
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    OutboundMessage,
    ReactionEvent,
)
from muse_connect.proxy import ProxyManager, ProxyRequiredError

logger = logging.getLogger(__name__)

_API_ROOT = "https://api.telegram.org"
_BOT_TOKEN_URL = re.compile(r"(https://api\.telegram\.org/(?:file/)?bot)[^/\s]+")
_INITIAL_BACKOFF = 1.0
_MEDIA_FIELDS = {
    "document": AttachmentKind.FILE,
    "voice": AttachmentKind.VOICE,
    "audio": AttachmentKind.AUDIO,
    "animation": AttachmentKind.FILE,
    "video": AttachmentKind.FILE,
    "video_note": AttachmentKind.FILE,
}
_UPLOAD_ACTIONS = {
    AttachmentKind.IMAGE: "upload_photo",
    AttachmentKind.VOICE: "upload_voice",
}
_USER_COMMANDS = {
    "start": "开始使用 MuseConnect",
    "help": "查看帮助和当前会话",
    "new": "新建独立会话",
    "chats": "查看最近会话",
    "use": "切换到指定会话",
    "main": "返回主对话",
    "voice": "设置语音回复模式",
    "status": "查看服务状态",
    "info": "查看会话与 Muse 信息",
}
_GROUP_COMMANDS = {
    name: desc for name, desc in _USER_COMMANDS.items() if name not in {"start", "info"}
}
_ADMIN_COMMANDS = _USER_COMMANDS | {
    "approve": "处理 Muse 审批",
    "proxy": "查看或设置代理",
    "sync": "同步 Telegram 命令菜单",
    "push": "管理 Muse 主动推送转发",
}
_CALLBACK_COMMANDS = {"sync", "status", "chats", "new", "help", "push"}


class _BotTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # HTTPX logs request URLs at INFO; Telegram places the bot token in the path.
        message = record.getMessage()
        redacted = _BOT_TOKEN_URL.sub(r"\1<redacted>", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


_BOT_TOKEN_FILTER = _BotTokenFilter()


class _TelegramAPIError(RuntimeError):
    def __init__(
        self, message: str, *, status_code: int | None = None, retry_after: int = 0
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _chat_scope(chat: dict[str, Any]) -> ChatScope | None:
    if chat.get("type") == "private":
        return ChatScope.PRIVATE
    if chat.get("type") in ("group", "supergroup"):
        return ChatScope.GROUP
    return None


def _chat_id(chat_id: str) -> int | str:
    return int(chat_id) if chat_id.removeprefix("-").isdecimal() else chat_id


def _message_id(result: Any) -> str | None:
    if isinstance(result, dict) and result.get("message_id") is not None:
        return str(result["message_id"])
    return None


def _thread_id(message: dict[str, Any]) -> str | None:
    value = message.get("message_thread_id")
    return str(value) if value is not None else None


def _thread_params(thread_id: str | None) -> dict[str, int]:
    if thread_id and re.fullmatch(r"[+-]?[0-9]+", thread_id):
        with suppress(ValueError):
            return {"message_thread_id": int(thread_id)}
    return {}


def _reply_params(message_id: str | None) -> dict[str, Any]:
    if message_id is None:
        return {}
    return {
        "reply_parameters": {"message_id": int(message_id), "allow_sending_without_reply": True}
    }


def _display_name(sender: dict[str, Any]) -> str:
    return (
        " ".join(filter(None, (sender.get("first_name"), sender.get("last_name"))))
        or sender.get("full_name")
        or sender.get("title")
        or sender.get("username")
        or ""
    )


def _reaction_emojis(reactions: list[dict[str, Any]]) -> dict[str, None]:
    return dict.fromkeys(
        reaction["emoji"]
        for reaction in reactions
        if reaction.get("type") == "emoji" and reaction.get("emoji")
    )


def _callback_command(data: str) -> str | None:
    prefix, _, body = data.partition(":")
    if prefix == "approve":
        approval_id, _, choice = body.partition(":")
        if approval_id and choice:
            return f"/approve {approval_id} {choice}"
    if prefix == "thread" and body:
        return "/main" if body == "main" else f"/use {body}"
    if prefix == "info" and body:
        return "/info" if body == "overview" else f"/info {body}"
    if prefix == "voice" and body in ("auto", "on", "off"):
        return f"/voice {body}"
    if prefix == "push" and body in ("status", "on", "off", "here", "unbind", "test"):
        return f"/push {body}"
    if prefix == "pick" and body:
        return f"/pick {body}"
    if prefix == "cmd" and body in _CALLBACK_COMMANDS:
        return f"/{body}"
    return None


class TelegramAdapter(ChannelAdapter):
    channel_type = ChannelType.TELEGRAM
    supports_reactions = True
    supports_typing_heartbeat = True

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self.bot_id: int | None = None
        self.bot_username: str | None = None
        self._connected = False
        self._last_error: str | None = None
        self._offset = 0
        self._client: httpx.AsyncClient | None = None
        self._client_config = self._proxy_manager.config
        self._poll_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        if settings.telegram_bot_token:
            logging.getLogger("httpx").addFilter(_BOT_TOKEN_FILTER)

    def _new_client(self) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs(
                "telegram", target_url=_API_ROOT, timeout=45.0
            )
            return httpx.AsyncClient(**kwargs)
        except ProxyRequiredError as exc:
            error = _TelegramAPIError(str(exc))
            self._connection_error(error)
            raise error from exc
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _TelegramAPIError("Telegram 代理配置无效。") from None

    def _open_client(self) -> None:
        self._client = self._new_client()
        self._client_config = self._proxy_manager.config

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def reload_proxy(self, _config: Any = None) -> None:
        self._connected = False
        old_client, self._client = self._client, None
        try:
            if self._poll_task is not None and not self._poll_task.done():
                self._open_client()
        except _TelegramAPIError as exc:
            self._connection_error(exc)
        finally:
            if old_client is not None and not old_client.is_closed:
                await old_client.aclose()

    @asynccontextmanager
    async def _http(self) -> AsyncIterator[httpx.AsyncClient]:
        if (
            self._client is not None
            and not self._client.is_closed
            and self._client_config is self._proxy_manager.config
        ):
            yield self._client
        else:
            async with self._new_client() as client:
                yield client

    async def _api(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        files: dict[str, tuple[str, bytes | BinaryIO, str]] | None = None,
    ) -> Any:
        token = self._settings.telegram_bot_token
        if not token:
            raise _TelegramAPIError("Telegram bot token is not configured")
        url = f"{_API_ROOT}/bot{token}/{method}"
        try:
            async with self._http() as client:
                if files is None:
                    response = await client.post(url, json=params or {})
                else:
                    data = {
                        key: json.dumps(value) if isinstance(value, (dict, list)) else value
                        for key, value in (params or {}).items()
                    }
                    response = await client.post(url, data=data, files=files)
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            raise _TelegramAPIError(f"Telegram {method}: {type(exc).__name__}") from None

        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not response.is_success or not isinstance(payload, dict) or not payload.get("ok"):
            error = payload if isinstance(payload, dict) else {}
            detail = str(error.get("description") or f"HTTP {response.status_code}").replace(
                token, "<redacted>"
            )
            retry_after = (error.get("parameters") or {}).get("retry_after", 0)
            code = error.get("error_code") if response.is_success else response.status_code
            raise _TelegramAPIError(
                f"Telegram {method}: {detail}",
                status_code=code if isinstance(code, int) else None,
                retry_after=retry_after if isinstance(retry_after, int) else 0,
            )
        return payload.get("result")

    async def sync_commands(self) -> dict[str, Any]:
        if not self.status().connected or not self._settings.telegram_bot_token:
            return {
                "ok": False,
                "synced": False,
                "detail": "Telegram 渠道未连接或未配置。",
                "scopes": [],
            }

        menus = [
            ("default", {"type": "default"}, _USER_COMMANDS),
            ("group", {"type": "all_group_chats"}, _GROUP_COMMANDS),
        ]
        admins = set()
        for admin in self._settings.telegram_admins:
            with suppress(ValueError):
                if admin.isdecimal() and (chat_id := int(admin)) > 0:
                    admins.add(chat_id)
        for admin in sorted(admins):
            menus.append((f"admin:{admin}", {"type": "chat", "chat_id": admin}, _ADMIN_COMMANDS))

        scopes: list[str] = []
        errors: list[str] = []
        for name, scope, commands in menus:
            try:
                if not await self._api(
                    "setMyCommands",
                    {
                        "scope": scope,
                        "commands": [
                            {"command": command, "description": description}
                            for command, description in commands.items()
                        ],
                    },
                ):
                    raise _TelegramAPIError("Telegram 未确认命令菜单更新。")
            except _TelegramAPIError as exc:
                errors.append(f"{name}：{exc}")
            else:
                scopes.append(name)
        try:
            if not await self._api("setChatMenuButton", {"menu_button": {"type": "commands"}}):
                raise _TelegramAPIError("Telegram 未确认菜单按钮更新。")
        except _TelegramAPIError as exc:
            errors.append(str(exc))
        return {
            "ok": not errors,
            "synced": not errors,
            "detail": "；".join(errors) if errors else "已同步管理员与默认命令菜单",
            "scopes": scopes,
        }

    async def _identify(self) -> None:
        me = await self._api("getMe")
        if not isinstance(me, dict) or not isinstance(me.get("id"), int):
            raise _TelegramAPIError("Telegram getMe returned no bot ID")
        self.bot_id = me["id"]
        self.bot_username = me.get("username")
        self._connected = True
        self._last_error = None
        if self._settings.telegram_sync_commands:
            try:
                result = await self.sync_commands()
                if not result["ok"]:
                    logger.warning("Could not sync Telegram commands: %s", result["detail"])
            except Exception:
                logger.warning("Could not sync Telegram commands", exc_info=True)

    async def start(self) -> None:
        if not self._settings.telegram_enabled or (self._poll_task and not self._poll_task.done()):
            return
        if not self._settings.telegram_bot_token:
            self._last_error = "Telegram bot token is not configured"
            return
        self.bot_id = None
        self.bot_username = None
        first_retry = 0.0
        try:
            self._open_client()
            await self._identify()
        except _TelegramAPIError as exc:
            self._connection_error(exc)
            first_retry = max(_INITIAL_BACKOFF, exc.retry_after)
        except (Exception, asyncio.CancelledError):
            await self._close_client()
            raise
        self._poll_task = asyncio.create_task(self._poll_updates(first_retry))

    async def stop(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
        tasks = tuple(self._inbound_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._poll_task is not None:
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        await self._close_client()
        self._connected = False

    def _connection_error(self, exc: _TelegramAPIError) -> None:
        self._connected = False
        self._last_error = str(exc)

    async def _poll_updates(self, first_retry: float) -> None:
        delay = _INITIAL_BACKOFF
        if first_retry:
            await asyncio.sleep(first_retry)
            delay *= 2
        try:
            while True:
                try:
                    if self.bot_id is None:
                        await self._identify()
                        delay = _INITIAL_BACKOFF
                    updates = await self._api(
                        "getUpdates",
                        {
                            "offset": self._offset,
                            "timeout": 30,
                            "allowed_updates": ["message", "callback_query", "message_reaction"],
                        },
                    )
                    if not isinstance(updates, list):
                        raise _TelegramAPIError(
                            "Telegram getUpdates returned an invalid update list"
                        )
                except _TelegramAPIError as exc:
                    self._connection_error(exc)
                    await asyncio.sleep(max(delay, exc.retry_after))
                    delay = min(delay * 2, 30.0)
                    continue

                self._connected = True
                self._last_error = None
                delay = _INITIAL_BACKOFF
                for update in updates:
                    update_id = update.get("update_id") if isinstance(update, dict) else None
                    if not isinstance(update_id, int) or update_id < self._offset:
                        continue
                    self._offset = update_id + 1
                    # A slow Muse turn must not block polling for approval clicks.
                    task = asyncio.create_task(self._handle_update(update))
                    self._inbound_tasks.add(task)
                    task.add_done_callback(self._inbound_tasks.discard)
        finally:
            self._connected = False

    def _strip_mention(self, text: str) -> tuple[str, bool]:
        if not self.bot_username:
            return text.strip(), False
        username = re.escape(self.bot_username)
        pattern = re.compile(
            rf"(?:(?P<command>(?<!\S)/[a-z0-9_]+)|(?<![a-z0-9_@/]))"
            rf"@{username}(?![a-z0-9_])(?P<space>[ \t]*)",
            re.IGNORECASE | re.ASCII,
        )
        cleaned, count = pattern.subn(
            lambda match: (match["command"] + match["space"]) if match["command"] else "", text
        )
        if count and pattern.match(text.lstrip()):
            cleaned = cleaned.lstrip(" ,，:：\t")
        return cleaned.strip(), bool(count)

    async def _handle_update(self, update: dict[str, Any]) -> None:
        try:
            if "callback_query" in update:
                await self._handle_callback_query(update)
            elif "message" in update:
                await self._handle_message(update)
            elif "message_reaction" in update:
                await self._handle_reaction(update)
        except Exception:
            logger.exception("Error processing Telegram update")

    async def _handle_message(self, update: dict[str, Any]) -> None:
        message = update["message"]
        chat, user = message["chat"], message.get("from") or {}
        scope = _chat_scope(chat)
        if scope is None or user.get("id") is None or user["id"] == self.bot_id:
            return

        text, mentioned = self._strip_mention(message.get("text") or message.get("caption") or "")
        reply = message.get("reply_to_message") or {}
        reply_sender = reply.get("from") or {}
        mentioned |= self.bot_id is not None and reply_sender.get("id") == self.bot_id
        media = []
        if photos := message.get("photo"):
            largest = max(
                photos,
                key=lambda photo: (
                    photo.get("width", 0) * photo.get("height", 0),
                    photo.get("file_size", 0),
                ),
            )
            media.append((AttachmentKind.IMAGE, largest))
        has_animation = bool((message.get("animation") or {}).get("file_id"))
        for field, kind in _MEDIA_FIELDS.items():
            file_info = message.get(field) or {}
            if not file_info.get("file_id"):
                continue
            if field == "document" and has_animation:
                # Telegram also sends a document representation of an animation.
                continue
            if field in ("video", "video_note"):
                file_info = {**file_info, "mime_type": "video/mp4"}
            media.append((kind, file_info))

        if sticker := message.get("sticker"):
            emoji = sticker.get("emoji")
            hint = f"[贴纸 {emoji}]" if emoji else "[贴纸]"
            text = f"{text}\n{hint}" if text else hint
            if sticker.get("file_id") and not (
                sticker.get("is_animated") or sticker.get("is_video")
            ):
                media.append((AttachmentKind.IMAGE, {**sticker, "mime_type": "image/webp"}))
            elif (thumbnail := sticker.get("thumbnail")) and thumbnail.get("file_id"):
                media.append((AttachmentKind.IMAGE, thumbnail))

        attachments = []
        for kind, file_info in media:
            try:
                attachments.append(await self._download_attachment(kind, file_info))
            except (OSError, _TelegramAPIError) as exc:
                logger.warning("Could not download Telegram %s: %s", kind.value, exc)
        await self.emit_inbound(
            InboundMessage(
                channel=self.channel_type,
                chat_id=str(chat["id"]),
                user_id=str(user["id"]),
                user_name=_display_name(user),
                scope=scope,
                thread_id=_thread_id(message),
                message_id=str(message["message_id"]),
                text=text,
                reply_to_message_id=_message_id(reply),
                reply_to_text=(reply.get("text") or reply.get("caption") or "").strip(),
                reply_to_sender=_display_name(reply_sender),
                attachments=attachments,
                mentioned_bot=mentioned,
                is_voice_input="voice" in message,
                raw=update,
            )
        )

    async def _handle_callback_query(self, update: dict[str, Any]) -> None:
        query = update["callback_query"]
        try:
            await self._api("answerCallbackQuery", {"callback_query_id": query["id"]})
        except _TelegramAPIError as exc:
            logger.warning("Could not acknowledge Telegram callback: %s", exc)

        command = _callback_command(query.get("data") or "")
        if command is None:
            return
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        scope = _chat_scope(chat)
        if scope is None:
            return
        user = query["from"]
        await self.emit_inbound(
            InboundMessage(
                channel=self.channel_type,
                chat_id=str(chat["id"]),
                user_id=str(user["id"]),
                user_name=_display_name(user),
                scope=scope,
                thread_id=_thread_id(message),
                message_id=str(message["message_id"]),
                text=command,
                mentioned_bot=True,
                raw=update,
            )
        )

    async def _handle_reaction(self, update: dict[str, Any]) -> None:
        reaction = update["message_reaction"]
        chat = reaction["chat"]
        scope = _chat_scope(chat)
        sender = reaction.get("user") or reaction.get("actor_chat") or {}
        user_id = sender.get("id")
        if scope is None or user_id is None or user_id == self.bot_id:
            return
        old = _reaction_emojis(reaction.get("old_reaction") or [])
        new = _reaction_emojis(reaction.get("new_reaction") or [])
        added = [emoji for emoji in new if emoji not in old]
        removed = [emoji for emoji in old if emoji not in new]
        if added or removed:
            await self.emit_reaction(
                ReactionEvent(
                    channel=self.channel_type,
                    chat_id=str(chat["id"]),
                    scope=scope,
                    thread_id=_thread_id(reaction),
                    message_id=str(reaction["message_id"]),
                    user_id=str(user_id),
                    added_emojis=added,
                    removed_emojis=removed,
                    raw=update | {"user_name": _display_name(sender)},
                )
            )

    async def _download_attachment(
        self, kind: AttachmentKind, file_info: dict[str, Any]
    ) -> Attachment:
        file_id = file_info["file_id"]
        remote = await self._api("getFile", {"file_id": file_id})
        file_path = remote.get("file_path") if isinstance(remote, dict) else None
        if not isinstance(file_path, str) or not file_path:
            raise _TelegramAPIError("Telegram getFile returned no download path")
        url = (
            f"{_API_ROOT}/file/bot{self._settings.telegram_bot_token}/{quote(file_path, safe='/')}"
        )
        try:
            async with self._http() as client:
                response = await client.get(url)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _TelegramAPIError(
                f"Telegram file download: HTTP {exc.response.status_code}"
            ) from None
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            raise _TelegramAPIError(f"Telegram file download: {type(exc).__name__}") from None

        filename = (file_info.get("file_name") or file_path).replace("\\", "/").rsplit("/", 1)[-1]
        suffix = Path(filename).suffix.lower() or Path(file_path).suffix.lower()
        if kind == AttachmentKind.VOICE and suffix in ("", ".oga"):
            suffix = ".ogg"  # Telegram's .oga voice files contain Ogg/Opus audio.
            filename = Path(filename).stem + suffix
        content_type = response.headers.get("content-type", "").partition(";")[0]
        mime_type = (
            file_info.get("mime_type")
            or (content_type if content_type != "application/octet-stream" else "")
            or mimetypes.guess_type(f"media{suffix}")[0]
            or "application/octet-stream"
        )
        suffix = suffix or mimetypes.guess_extension(mime_type) or ".bin"
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            suffix = ".bin"
        media_dir = self._settings.media_dir
        media_dir.mkdir(parents=True, exist_ok=True)
        path = media_dir / f"{uuid4().hex}{suffix}"
        content = response.content
        await asyncio.to_thread(path.write_bytes, content)
        return Attachment(
            kind=kind,
            filename=filename if filename not in ("", ".", "..") else path.name,
            mime_type=mime_type,
            local_path=str(path),
            size_bytes=len(content),
            duration_sec=file_info.get("duration"),
            source_ref=file_id,
        )

    async def send(self, message: OutboundMessage) -> str | None:
        params = {
            "chat_id": _chat_id(message.chat_id),
            **_thread_params(message.thread_id),
            **_reply_params(message.reply_to_message_id),
        }
        text = message.text
        caption = message.metadata.get("caption")
        if not isinstance(caption, str) or not caption.strip() or not message.attachments:
            caption = None
        elif len(caption) > 1024:
            # Keep long captions as full text instead of clipping attachment context.
            text = "\n\n".join(filter(None, (text, caption)))
            caption = None
        chunks = [chunk for chunk in split_telegram_markdown(text) if chunk.strip()]
        keyboard = {"reply_markup": {"inline_keyboard": message.buttons}} if message.buttons else {}

        first_id = interactive_id = None
        for index, chunk in enumerate(chunks):
            markup = keyboard if index == len(chunks) - 1 else {}
            sent_id = _message_id(
                await self._formatted_api("sendMessage", {**params, **markup, "text": chunk})
            )
            first_id = first_id or sent_id
            if markup:
                interactive_id = sent_id
        for index, attachment in enumerate(message.attachments):
            with suppress(Exception):
                await self.send_chat_action(
                    message.chat_id,
                    _UPLOAD_ACTIONS.get(attachment.kind, "upload_document"),
                    scope=message.scope,
                    thread_id=message.thread_id,
                )
            media_params = params.copy()
            markup = keyboard if not chunks and index == len(message.attachments) - 1 else {}
            media_params.update(markup)
            if index == 0 and caption is not None:
                media_params["caption"] = caption
            sent_id = await self._send_attachment(media_params, attachment)
            first_id = first_id or sent_id
            if markup:
                interactive_id = sent_id
        # Interactive callers need the ID of the card that holds the keyboard.
        return interactive_id or first_id

    async def _formatted_api(
        self,
        method: str,
        params: dict[str, Any],
        *,
        field: str = "text",
        files: dict[str, tuple[str, bytes | BinaryIO, str]] | None = None,
    ) -> Any:
        kwargs = {"files": files} if files is not None else {}
        if not params.get(field) or self._settings.telegram_parse_mode.upper() != "HTML":
            return await self._api(method, params, **kwargs)
        formatted = {
            **params,
            field: markdown_to_telegram_html(params[field]),
            "parse_mode": "HTML",
        }
        try:
            return await self._api(method, formatted, **kwargs)
        except _TelegramAPIError as exc:
            detail = str(exc).lower()
            if "message is not modified" in detail or (
                exc.status_code != 400 and "pars" not in detail
            ):
                raise
            logger.debug("Telegram rejected HTML for %s; retrying as plain text", method)
            for _, content, _ in (files or {}).values():
                if not isinstance(content, bytes):
                    content.seek(0)
            return await self._api(method, params, **kwargs)

    async def _send_attachment(self, params: dict[str, Any], attachment: Attachment) -> str | None:
        path = Path(attachment.local_path) if attachment.local_path else None
        if path is not None and not path.is_file():
            path = None
        filename = attachment.filename
        if path is not None and filename == "attachment":
            filename = path.name
        suffix = (path.suffix if path else Path(filename).suffix).lower()
        if not suffix and attachment.url:
            suffix = Path(urlsplit(attachment.url).path).suffix.lower()
        if attachment.kind == AttachmentKind.IMAGE:
            method, field = "sendPhoto", "photo"
        elif attachment.kind == AttachmentKind.VOICE and suffix == ".ogg":
            method, field = "sendVoice", "voice"
        elif attachment.kind in (AttachmentKind.VOICE, AttachmentKind.AUDIO):
            method, field = "sendAudio", "audio"
        else:
            method, field = "sendDocument", "document"

        mime_type = mimetypes.guess_type(f"media{suffix}")[0] or attachment.mime_type
        if path is not None:
            with path.open("rb") as file:
                result = await self._formatted_api(
                    method, params, field="caption", files={field: (filename, file, mime_type)}
                )
        elif attachment.data_b64:
            content = base64.b64decode(attachment.data_b64, validate=True)
            result = await self._formatted_api(
                method, params, field="caption", files={field: (filename, content, mime_type)}
            )
        elif attachment.url:
            result = await self._formatted_api(
                method, {**params, field: attachment.url}, field="caption"
            )
        else:
            raise ValueError(f"No file or URL for {filename}")
        return _message_id(result)

    async def send_chat_action(
        self,
        chat_id: str,
        action: str = "typing",
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        thread_id: str | None = None,
    ) -> None:
        await self._api(
            "sendChatAction",
            {"chat_id": _chat_id(chat_id), "action": action, **_thread_params(thread_id)},
        )

    async def send_typing(
        self,
        chat_id: str,
        scope: ChatScope = ChatScope.PRIVATE,
        *,
        thread_id: str | None = None,
    ) -> None:
        await self.send_chat_action(chat_id, "typing", scope=scope, thread_id=thread_id)

    async def set_reaction(
        self,
        chat_id: str,
        message_id: str,
        emoji: str | None,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
    ) -> bool:
        if not self._settings.telegram_reactions_enabled:
            return False
        try:
            return bool(
                await self._api(
                    "setMessageReaction",
                    {
                        "chat_id": _chat_id(chat_id),
                        "message_id": int(message_id),
                        "reaction": [{"type": "emoji", "emoji": emoji}]
                        if emoji is not None
                        else [],
                    },
                )
            )
        except Exception as exc:
            logger.debug("Could not set Telegram reaction: %s", exc)
            return False

    async def send_progress(
        self,
        chat_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
    ) -> str | None:
        return _message_id(
            await self._formatted_api(
                "sendMessage",
                {
                    "chat_id": _chat_id(chat_id),
                    "text": text,
                    **_thread_params(thread_id),
                    **_reply_params(reply_to_message_id),
                },
            )
        )

    async def edit_progress(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        buttons: list[list[dict[str, str]]] | None = None,
    ) -> bool:
        params = {"chat_id": _chat_id(chat_id), "message_id": int(message_id), "text": text}
        if buttons is not None:
            params["reply_markup"] = {"inline_keyboard": buttons}
        try:
            return bool(await self._formatted_api("editMessageText", params))
        except _TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return True
            raise

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        return bool(
            await self._api(
                "deleteMessage",
                {
                    "chat_id": _chat_id(chat_id),
                    "message_id": int(message_id),
                },
            )
        )

    async def send_approval(
        self,
        chat_id: str,
        approval: ApprovalRequest,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        thread_id: str | None = None,
    ) -> str | None:
        choices = [(choice.id, choice.label) for choice in approval.choices] or [
            ("approve", "Approve"),
            ("deny", "Deny"),
        ]
        buttons = [
            {"text": label, "callback_data": f"approve:{approval.approval_id}:{choice_id}"}
            for choice_id, label in choices
        ]
        if any(len(button["callback_data"].encode()) > 64 for button in buttons):
            return await super().send_approval(chat_id, approval, scope=scope, thread_id=thread_id)
        return await self.send(
            OutboundMessage(
                channel=self.channel_type,
                chat_id=chat_id,
                scope=scope,
                thread_id=thread_id,
                text=telegram_approval_text(approval),
                buttons=[buttons[i : i + 2] for i in range(0, len(buttons), 2)],
            )
        )

    def status(self) -> ChannelStatus:
        enabled = self._settings.telegram_enabled
        connected = enabled and self._connected
        if not enabled:
            detail = "Disabled"
        elif connected:
            detail = f"Polling as @{self.bot_username}" if self.bot_username else "Polling Telegram"
        else:
            detail = self._last_error or "Waiting for Telegram"
        return ChannelStatus(
            channel=self.channel_type,
            enabled=enabled,
            connected=connected,
            detail=detail,
            extra={
                "bot_id": self.bot_id,
                "bot_username": self.bot_username,
                "last_error": self._last_error,
            },
        )
