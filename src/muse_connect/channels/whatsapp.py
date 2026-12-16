"""Meta WhatsApp Cloud API webhook and Graph API adapter."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import re
from collections import OrderedDict
from pathlib import Path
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

_GRAPH_ROOT = "https://graph.facebook.com"
_TEXT_LIMIT = 3800
_MAX_MEDIA_BYTES = 16 * 1024 * 1024
_VERSION_RE = re.compile(r"^v\d+\.\d+$")


class _WhatsAppError(RuntimeError):
    """Sanitized WhatsApp Cloud API error."""


def verify_whatsapp_signature(app_secret: str, raw_body: bytes, header_value: str) -> bool:
    if not app_secret or not header_value:
        return False
    prefix, _, sig_hex = header_value.strip().partition("=")
    if prefix.lower() != "sha256" or not sig_hex:
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig_hex.lower())


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", base).strip(" .")
    return cleaned or fallback


def _split_text(text: str, limit: int) -> list[str]:
    try:
        return split_message(text, limit)
    except ValueError:
        return [text[i : i + limit] for i in range(0, len(text), limit)]


class WhatsAppAdapter(ChannelAdapter):
    """Meta WhatsApp Cloud API adapter (webhook + Graph API)."""

    channel_type = ChannelType.WHATSAPP

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._connected = False
        self._last_error: str | None = None
        self._display_phone: str = ""
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._inbound_tasks: set[asyncio.Task[None]] = set()

    def _api_version(self) -> str:
        raw = (self._settings.whatsapp_api_version or "v21.0").strip()
        return raw if _VERSION_RE.fullmatch(raw) else "v21.0"

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("whatsapp", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _WhatsAppError("WhatsApp HTTP 代理配置无效。") from None

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    def _headers(self) -> dict[str, str]:
        token = self._settings.whatsapp_access_token.strip()
        if not token:
            raise _WhatsAppError("请配置 WhatsApp Access Token。")
        return {"Authorization": f"Bearer {token}"}

    def _phone_id(self) -> str:
        pid = self._settings.whatsapp_phone_number_id.strip()
        if not pid:
            raise _WhatsAppError("请配置 WhatsApp Phone Number ID。")
        return pid

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if not self._settings.whatsapp_enabled:
                return
            if not self._settings.whatsapp_phone_number_id.strip():
                self._last_error = "请配置 WhatsApp Phone Number ID。"
                return
            if not self._settings.whatsapp_access_token.strip():
                self._last_error = "请配置 WhatsApp Access Token。"
                return
            if not self._settings.whatsapp_verify_token.strip():
                self._last_error = "请配置 WhatsApp Verify Token。"
                return
            url = (
                f"{_GRAPH_ROOT}/{self._api_version()}/"
                f"{quote(self._phone_id(), safe='')}?fields=id,display_phone_number"
            )
            try:
                resp = await self._client_for(url).get(url, headers=self._headers(), timeout=15)
                data = resp.json() if resp.content else {}
                if not resp.is_success:
                    raise _WhatsAppError(f"WhatsApp 凭证检查失败（HTTP {resp.status_code}）。")
                if isinstance(data, dict):
                    self._display_phone = str(data.get("display_phone_number") or "")
                self._connected = True
                self._last_error = None
            except Exception as exc:
                self._connected = False
                self._last_error = str(exc)
                logger.warning("WhatsApp startup check failed: %s", exc)

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            tasks = tuple(self._inbound_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._connected = False

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            await self._close_clients()

    def _dedup(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        if msg_id in self._seen:
            return True
        self._seen[msg_id] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return False

    async def handle_webhook_verify(self, query_params: dict[str, str]) -> tuple[int, str]:
        if not self._settings.whatsapp_enabled:
            return 404, "WhatsApp 渠道未启用。"
        mode = query_params.get("hub.mode", "")
        token = query_params.get("hub.verify_token", "")
        challenge = query_params.get("hub.challenge", "")
        expected = self._settings.whatsapp_verify_token.strip()
        if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
            self._connected = True
            self._last_error = None
            return 200, challenge
        return 403, "verification failed"

    async def _download_media(
        self, media_id: str, kind: AttachmentKind, filename: str, mime_hint: str
    ) -> Attachment | None:
        if not media_id:
            return None
        meta_url = f"{_GRAPH_ROOT}/{self._api_version()}/{quote(media_id, safe='')}"
        try:
            meta_resp = await self._client_for(meta_url).get(
                meta_url, headers=self._headers(), timeout=20
            )
            meta = meta_resp.json()
            media_url = str(meta.get("url") or "") if isinstance(meta, dict) else ""
            if not media_url.startswith("https://"):
                return None
            resp = await self._client_for(media_url).get(
                media_url, headers=self._headers(), timeout=30
            )
        except (httpx.RequestError, ValueError, _WhatsAppError):
            return None
        if not resp.is_success or len(resp.content) > _MAX_MEDIA_BYTES:
            return None
        mime = mime_hint or resp.headers.get("content-type", "application/octet-stream").split(";")[0]
        ext = mimetypes.guess_extension(mime) or ""
        clean_name = _safe_filename(filename or f"{uuid4().hex}{ext}")
        dest_dir = self._settings.media_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / f"whatsapp_{uuid4().hex}_{clean_name}"
        await asyncio.to_thread(target.write_bytes, resp.content)
        return Attachment(
            kind=kind,
            filename=clean_name,
            mime_type=mime,
            local_path=str(target),
            size_bytes=len(resp.content),
            source_ref=media_id,
        )

    async def handle_webhook(
        self,
        raw_body: bytes,
        headers: dict[str, str],
        query_params: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        if not self._settings.whatsapp_enabled:
            return 404, {"detail": "WhatsApp 渠道未启用。"}

        app_secret = self._settings.whatsapp_app_secret.strip()
        if not app_secret:
            return 403, {"detail": "WhatsApp Webhook 未配置 App Secret，已拒绝请求。"}
        lowered = {k.lower(): v for k, v in headers.items()}
        sig = lowered.get("x-hub-signature-256", "")
        if not verify_whatsapp_signature(app_secret, raw_body, sig):
            return 403, {"detail": "WhatsApp Webhook 签名校验失败。"}

        try:
            body = json.loads(raw_body)
        except ValueError:
            return 400, {"detail": "无效的 JSON 报文。"}
        if not isinstance(body, dict):
            return 400, {"detail": "无效的报文结构。"}

        self._connected = True
        self._last_error = None

        entries = body.get("entry")
        if not isinstance(entries, list):
            return 200, {"status": "ok"}

        for entry in entries:
            changes = entry.get("changes") if isinstance(entry, dict) else None
            if not isinstance(changes, list):
                continue
            for change in changes:
                value = change.get("value") if isinstance(change, dict) else None
                if not isinstance(value, dict):
                    continue
                contacts: dict[str, str] = {}
                for c in value.get("contacts") or []:
                    if isinstance(c, dict) and c.get("wa_id"):
                        profile = c.get("profile") if isinstance(c.get("profile"), dict) else {}
                        contacts[str(c["wa_id"])] = str(profile.get("name") or c["wa_id"])
                messages = value.get("messages")
                if not isinstance(messages, list):
                    continue
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    msg_id = str(msg.get("id") or "")
                    if self._dedup(msg_id):
                        continue
                    sender = str(msg.get("from") or "")
                    if not sender:
                        continue
                    task = asyncio.create_task(
                        self._process_message(msg, sender, contacts.get(sender, sender))
                    )
                    self._inbound_tasks.add(task)
                    task.add_done_callback(self._inbound_tasks.discard)

        return 200, {"status": "ok"}

    async def _process_message(self, msg: dict[str, Any], sender: str, sender_name: str) -> None:
        msg_type = str(msg.get("type") or "")
        msg_id = str(msg.get("id") or "")
        text = ""
        attachments: list[Attachment] = []
        is_voice = False

        if msg_type == "text":
            t = msg.get("text")
            text = str(t.get("body") or "") if isinstance(t, dict) else ""
        elif msg_type in ("image", "audio", "video", "document"):
            media = msg.get(msg_type)
            if isinstance(media, dict):
                media_id = str(media.get("id") or "")
                mime = str(media.get("mime_type") or "")
                caption = str(media.get("caption") or "")
                filename = str(media.get("filename") or "")
                text = caption
                kind = {
                    "image": AttachmentKind.IMAGE,
                    "audio": AttachmentKind.VOICE if media.get("voice") else AttachmentKind.AUDIO,
                    "video": AttachmentKind.VIDEO,
                    "document": AttachmentKind.FILE,
                }[msg_type]
                is_voice = kind == AttachmentKind.VOICE
                att = await self._download_media(media_id, kind, filename, mime)
                if att is not None:
                    attachments.append(att)
        else:
            return

        if not text.strip() and not attachments:
            return

        inbound = InboundMessage(
            channel=ChannelType.WHATSAPP,
            chat_id=sender,
            user_id=sender,
            user_name=sender_name,
            scope=ChatScope.PRIVATE,
            message_id=msg_id,
            text=text.strip(),
            attachments=attachments,
            mentioned_bot=True,
            is_voice_input=is_voice,
        )
        await self.emit_inbound(inbound)

    async def _upload_media(self, att: Attachment) -> tuple[str, str] | None:
        if not att.local_path:
            return None
        path = Path(att.local_path)
        if not path.is_file():
            return None
        raw = await asyncio.to_thread(path.read_bytes)
        if len(raw) > _MAX_MEDIA_BYTES:
            return None
        filename = _safe_filename(att.filename or path.name)
        mime = att.mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        url = f"{_GRAPH_ROOT}/{self._api_version()}/{quote(self._phone_id(), safe='')}/media"
        try:
            resp = await self._client_for(url).post(
                url,
                headers=self._headers(),
                data={"messaging_product": "whatsapp"},
                files={"file": (filename, raw, mime)},
                timeout=30,
            )
            data = resp.json()
        except (httpx.RequestError, ValueError):
            return None
        if not resp.is_success or not isinstance(data, dict) or not data.get("id"):
            return None
        wa_type = {
            AttachmentKind.IMAGE: "image",
            AttachmentKind.VOICE: "audio",
            AttachmentKind.AUDIO: "audio",
            AttachmentKind.VIDEO: "video",
        }.get(att.kind, "document")
        return wa_type, str(data["id"])

    async def _send_graph(self, payload: dict[str, Any]) -> str | None:
        url = f"{_GRAPH_ROOT}/{self._api_version()}/{quote(self._phone_id(), safe='')}/messages"
        try:
            resp = await self._client_for(url).post(
                url, headers=self._headers(), json=payload, timeout=20
            )
            data = resp.json() if resp.content else {}
        except (httpx.RequestError, ValueError) as exc:
            raise _WhatsAppError(f"WhatsApp 发送请求失败（{type(exc).__name__}）。") from None
        if not resp.is_success:
            raise _WhatsAppError(f"WhatsApp 发送失败（HTTP {resp.status_code}）。")
        msgs = data.get("messages") if isinstance(data, dict) else None
        if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
            return str(msgs[0].get("id") or "")
        return None

    async def send(self, message: OutboundMessage) -> str | None:
        sent_id: str | None = None
        if message.text.strip():
            for chunk in _split_text(message.text, _TEXT_LIMIT):
                payload: dict[str, Any] = {
                    "messaging_product": "whatsapp",
                    "recipient_type": "individual",
                    "to": message.chat_id,
                    "type": "text",
                    "text": {"preview_url": False, "body": chunk},
                }
                if message.reply_to_message_id:
                    payload["context"] = {"message_id": message.reply_to_message_id}
                res_id = await self._send_graph(payload)
                if res_id:
                    sent_id = res_id

        for att in message.attachments:
            uploaded = await self._upload_media(att)
            if not uploaded:
                continue
            wa_type, media_id = uploaded
            media_obj: dict[str, Any] = {"id": media_id}
            if wa_type == "document":
                media_obj["filename"] = _safe_filename(att.filename)
            res_id = await self._send_graph(
                {
                    "messaging_product": "whatsapp",
                    "to": message.chat_id,
                    "type": wa_type,
                    wa_type: media_obj,
                }
            )
            if res_id:
                sent_id = res_id
        return sent_id

    def status(self) -> ChannelStatus:
        return ChannelStatus(
            channel=ChannelType.WHATSAPP,
            enabled=self._settings.whatsapp_enabled,
            connected=self._connected,
            detail=self._last_error or (f"Webhook 就绪 ({self._display_phone})" if self._connected and self._display_phone else ("Webhook 就绪" if self._connected else "等待配置或回调")),
            extra={"webhook_path": "/webhooks/whatsapp", "display_phone": self._display_phone},
        )
