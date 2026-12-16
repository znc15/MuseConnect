"""LINE Messaging API webhook, reply, and push adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import re
from collections import OrderedDict
from time import monotonic
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx

from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.core.formatter import split_message
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    OutboundMessage,
)
from muse_connect.proxy import ProxyManager, ProxyRequiredError

logger = logging.getLogger(__name__)

_API_ROOT = "https://api.line.me/v2/bot"
_DATA_ROOT = "https://api-data.line.me/v2/bot"
_TEXT_LIMIT = 4500
_MAX_MEDIA_BYTES = 20 * 1024 * 1024
_REPLY_TOKEN_TTL_SEC = 45.0


class _LineError(RuntimeError):
    """Sanitized LINE Messaging API error."""


def verify_line_signature(channel_secret: str, raw_body: bytes, signature: str) -> bool:
    if not channel_secret or not signature:
        return False
    expected = base64.b64encode(
        hmac.new(channel_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    ).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", base).strip(" .")
    return cleaned or fallback


def _split_text(text: str, limit: int) -> list[str]:
    try:
        return split_message(text, limit)
    except ValueError:
        return [text[i : i + limit] for i in range(0, len(text), limit)]


class LineAdapter(ChannelAdapter):
    """LINE Messaging API adapter (HMAC-SHA256 webhook + Reply/Push API)."""

    channel_type = ChannelType.LINE

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._connected = False
        self._last_error: str | None = None
        self.bot_user_id: str = ""
        self.bot_name: str = ""
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._reply_tokens: dict[str, tuple[str, float]] = {}
        self._inbound_tasks: set[asyncio.Task[None]] = set()

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("line", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _LineError("LINE HTTP 代理配置无效。") from None

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    def _headers(self) -> dict[str, str]:
        token = self._settings.line_channel_access_token.strip()
        if not token:
            raise _LineError("请配置 LINE Channel Access Token。")
        return {"Authorization": f"Bearer {token}"}

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if not self._settings.line_enabled:
                return
            if not self._settings.line_channel_access_token.strip():
                self._last_error = "请配置 LINE Channel Access Token。"
                return
            if not self._settings.line_channel_secret.strip():
                self._last_error = "请配置 LINE Channel Secret。"
                return
            url = f"{_API_ROOT}/info"
            try:
                resp = await self._client_for(url).get(url, headers=self._headers(), timeout=15)
                data = resp.json() if resp.content else {}
                if not resp.is_success:
                    raise _LineError(f"LINE 凭证检查失败（HTTP {resp.status_code}）。")
                if isinstance(data, dict):
                    self.bot_user_id = str(data.get("userId") or "")
                    self.bot_name = str(data.get("displayName") or "")
                self._connected = True
                self._last_error = None
            except Exception as exc:
                self._connected = False
                self._last_error = str(exc)
                logger.warning("LINE startup check failed: %s", exc)

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            tasks = tuple(self._inbound_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._connected = False
            self._reply_tokens.clear()

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            await self._close_clients()

    def _dedup(self, event_id: str) -> bool:
        if not event_id:
            return False
        if event_id in self._seen:
            return True
        self._seen[event_id] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return False

    def _store_reply_token(self, chat_id: str, token: str) -> None:
        if chat_id and token:
            self._reply_tokens[chat_id] = (token, monotonic() + _REPLY_TOKEN_TTL_SEC)

    def _pop_reply_token(self, chat_id: str) -> str | None:
        entry = self._reply_tokens.pop(chat_id, None)
        if not entry:
            return None
        token, expires = entry
        return token if monotonic() < expires else None

    async def _download_media(
        self, message_id: str, kind: AttachmentKind, filename: str
    ) -> Attachment | None:
        if not message_id:
            return None
        url = f"{_DATA_ROOT}/message/{quote(message_id, safe='')}/content"
        try:
            resp = await self._client_for(url).get(url, headers=self._headers(), timeout=30)
        except (httpx.RequestError, _LineError):
            return None
        if not resp.is_success or len(resp.content) > _MAX_MEDIA_BYTES:
            return None
        mime = resp.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        ext = mimetypes.guess_extension(mime) or ""
        clean_name = _safe_filename(filename or f"{uuid4().hex}{ext}")
        dest_dir = self._settings.media_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / f"line_{uuid4().hex}_{clean_name}"
        await asyncio.to_thread(target.write_bytes, resp.content)
        return Attachment(
            kind=kind,
            filename=clean_name,
            mime_type=mime,
            local_path=str(target),
            size_bytes=len(resp.content),
            source_ref=message_id,
        )

    async def handle_webhook(
        self,
        raw_body: bytes,
        headers: dict[str, str],
        query_params: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        if not self._settings.line_enabled:
            return 404, {"detail": "LINE 渠道未启用。"}

        secret = self._settings.line_channel_secret.strip()
        lowered = {k.lower(): v for k, v in headers.items()}
        sig = lowered.get("x-line-signature", "")
        if not verify_line_signature(secret, raw_body, sig):
            return 403, {"detail": "LINE Webhook 签名校验失败。"}

        try:
            body = json.loads(raw_body)
        except ValueError:
            return 400, {"detail": "无效的 JSON 报文。"}
        if not isinstance(body, dict):
            return 400, {"detail": "无效的报文结构。"}

        self._connected = True
        self._last_error = None

        events = body.get("events")
        if not isinstance(events, list):
            return 200, {"ok": True}

        for ev in events:
            if not isinstance(ev, dict) or ev.get("type") != "message":
                continue
            msg = ev.get("message")
            source = ev.get("source")
            if not isinstance(msg, dict) or not isinstance(source, dict):
                continue
            event_id = str(ev.get("webhookEventId") or msg.get("id") or "")
            if self._dedup(event_id):
                continue
            source_type = str(source.get("type") or "user")
            user_id = str(source.get("userId") or "")
            if source_type == "group":
                chat_id = str(source.get("groupId") or "")
                scope = ChatScope.GROUP
            elif source_type == "room":
                chat_id = str(source.get("roomId") or "")
                scope = ChatScope.GROUP
            else:
                chat_id = user_id
                scope = ChatScope.PRIVATE
            if not chat_id or not user_id:
                continue

            reply_token = str(ev.get("replyToken") or "")
            if reply_token and reply_token != "00000000000000000000000000000000":
                self._store_reply_token(chat_id, reply_token)

            task = asyncio.create_task(self._process_event(msg, chat_id, user_id, scope))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)

        return 200, {"ok": True}

    async def _process_event(
        self, msg: dict[str, Any], chat_id: str, user_id: str, scope: ChatScope
    ) -> None:
        msg_type = str(msg.get("type") or "")
        msg_id = str(msg.get("id") or "")
        text = ""
        attachments: list[Attachment] = []
        is_voice = False
        mentioned = scope == ChatScope.PRIVATE

        if msg_type == "text":
            raw_text = str(msg.get("text") or "")
            mention = msg.get("mention")
            if isinstance(mention, dict):
                mentionees = mention.get("mentionees")
                if isinstance(mentionees, list):
                    for m in mentionees:
                        if isinstance(m, dict) and (
                            m.get("isSelf") is True
                            or (self.bot_user_id and m.get("userId") == self.bot_user_id)
                        ):
                            mentioned = True
            text = raw_text.strip()
            if mentioned and self.bot_name and text.startswith(f"@{self.bot_name}"):
                text = text[len(self.bot_name) + 1 :].strip()
        elif msg_type in ("image", "audio", "video", "file"):
            kind = {
                "image": AttachmentKind.IMAGE,
                "audio": AttachmentKind.VOICE,
                "video": AttachmentKind.VIDEO,
                "file": AttachmentKind.FILE,
            }[msg_type]
            is_voice = kind == AttachmentKind.VOICE
            att = await self._download_media(msg_id, kind, str(msg.get("fileName") or ""))
            if att is not None:
                attachments.append(att)
        else:
            return

        if not text and not attachments:
            return

        inbound = InboundMessage(
            channel=ChannelType.LINE,
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_id,
            scope=scope,
            message_id=msg_id,
            text=text,
            attachments=attachments,
            mentioned_bot=mentioned,
            is_voice_input=is_voice,
        )
        await self.emit_inbound(inbound)

    async def _post_messages(self, chat_id: str, messages: list[dict[str, Any]]) -> None:
        if not messages:
            return
        reply_token = self._pop_reply_token(chat_id)
        if reply_token:
            reply_url = f"{_API_ROOT}/message/reply"
            try:
                resp = await self._client_for(reply_url).post(
                    reply_url,
                    headers=self._headers(),
                    json={"replyToken": reply_token, "messages": messages},
                    timeout=20,
                )
                if resp.is_success:
                    return
            except httpx.RequestError:
                pass
        push_url = f"{_API_ROOT}/message/push"
        try:
            resp = await self._client_for(push_url).post(
                push_url,
                headers=self._headers(),
                json={"to": chat_id, "messages": messages},
                timeout=20,
            )
        except httpx.RequestError as exc:
            raise _LineError(f"LINE 推送请求失败（{type(exc).__name__}）。") from None
        if not resp.is_success:
            raise _LineError(f"LINE 发送失败（HTTP {resp.status_code}）。")

    async def send(self, message: OutboundMessage) -> str | None:
        items: list[dict[str, Any]] = []
        has_text = bool(message.text.strip())
        if has_text:
            for chunk in _split_text(message.text, _TEXT_LIMIT):
                items.append({"type": "text", "text": chunk})
        unsupported: list[str] = []
        for att in message.attachments:
            if att.url and att.url.startswith("https://"):
                if att.kind == AttachmentKind.IMAGE:
                    items.append(
                        {
                            "type": "image",
                            "originalContentUrl": att.url,
                            "previewImageUrl": att.url,
                        }
                    )
                else:
                    items.append({"type": "text", "text": f"[{att.filename}] {att.url}"})
            else:
                unsupported.append(att.filename or "未命名附件")
                logger.warning(
                    "LINE attachment %s cannot be sent directly without a public https:// URL",
                    att.filename or "(unnamed)",
                )
        if not has_text and unsupported:
            items.append(
                {
                    "type": "text",
                    "text": (
                        f"无法直接发送本地附件：{'、'.join(unsupported)}。"
                        "LINE 需要可公网访问的 https:// 链接。"
                    ),
                }
            )

        # LINE allows up to 5 message objects per API request
        for start in range(0, len(items), 5):
            await self._post_messages(message.chat_id, items[start : start + 5])
        return None

    def status(self) -> ChannelStatus:
        return ChannelStatus(
            channel=ChannelType.LINE,
            enabled=self._settings.line_enabled,
            connected=self._connected,
            detail=self._last_error or (f"Webhook 就绪 ({self.bot_name})" if self._connected and self.bot_name else ("Webhook 就绪" if self._connected else "等待配置或回调")),
            extra={"webhook_path": "/webhooks/line", "bot_user_id": self.bot_user_id},
        )
