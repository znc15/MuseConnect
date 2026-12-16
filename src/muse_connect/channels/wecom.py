"""WeCom (Enterprise WeChat) encrypted webhook and app messaging adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import mimetypes
import re
import struct
import tempfile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.core.formatter import split_message
from muse_connect.media.audio import convert_audio, ffmpeg_available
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

_API_ROOT = "https://qyapi.weixin.qq.com/cgi-bin"
_SENSITIVE_QUERY = re.compile(r"((?:corpsecret|access_token)=)[^&\s\"']+", re.IGNORECASE)


class _SensitiveQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _SENSITIVE_QUERY.sub(r"\1[REDACTED]", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


def _install_log_filter() -> None:
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(item, _SensitiveQueryFilter) for item in httpx_logger.filters):
        httpx_logger.addFilter(_SensitiveQueryFilter())


_install_log_filter()


def _split_text(text: str, limit: int) -> list[str]:
    try:
        return split_message(text, limit)
    except ValueError:
        return [text[i : i + limit] for i in range(0, len(text), limit)]
_TEXT_LIMIT = 2000
_MAX_MEDIA_BYTES = 20 * 1024 * 1024
_TOKEN_EXPIRED_CODES = {40001, 40014, 42001}
_XXE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class _WeComError(RuntimeError):
    """Sanitized WeCom adapter error."""


def verify_wecom_signature(
    token: str, timestamp: str, nonce: str, encrypted: str, signature: str
) -> bool:
    if not token or not signature:
        return False
    parts = sorted([token, timestamp, nonce, encrypted])
    digest = hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, signature.strip().lower())


def decrypt_wecom_payload(encoding_aes_key: str, corp_id: str, encrypted_b64: str) -> bytes:
    """Decrypt a WeCom AES-256-CBC payload and validate receiveid == corp_id."""
    key_raw = encoding_aes_key.strip()
    if len(key_raw) != 43:
        raise _WeComError("企业微信 EncodingAESKey 长度须为 43 位。")
    try:
        aes_key = base64.b64decode(key_raw + "=", validate=True)
        ciphertext = base64.b64decode(encrypted_b64.strip())
    except Exception as exc:
        raise _WeComError("企业微信加密报文 Base64 解码失败。") from exc
    if len(aes_key) != 32 or not ciphertext or len(ciphertext) % 16 != 0:
        raise _WeComError("企业微信密文或密钥格式无效。")

    decryptor = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16])).decryptor()
    plain = decryptor.update(ciphertext) + decryptor.finalize()
    if not plain:
        raise _WeComError("企业微信解密结果为空。")

    pad = plain[-1]
    if pad < 1 or pad > 32 or len(plain) < 20 + pad or plain[-pad:] != bytes([pad]) * pad:
        raise _WeComError("企业微信密文填充校验失败。")

    body = plain[16:-pad]
    msg_len = struct.unpack("!I", body[:4])[0]
    if 4 + msg_len > len(body):
        raise _WeComError("企业微信明文长度异常。")
    message = body[4 : 4 + msg_len]
    receive_id = body[4 + msg_len :].decode("utf-8", errors="replace")
    if corp_id and not hmac.compare_digest(receive_id, corp_id):
        raise _WeComError("企业微信 CorpID 校验不匹配。")
    return message


def _safe_xml(raw: bytes) -> ET.Element:
    if _XXE_RE.search(raw):
        raise _WeComError("拒绝包含 DTD/实体的 XML 报文。")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise _WeComError("企业微信 XML 报文解析失败。") from exc


def _xml_text(root: ET.Element, tag: str) -> str:
    node = root.find(tag)
    return (node.text or "").strip() if node is not None else ""


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", base).strip(" .")
    return cleaned or fallback


class WeComAdapter(ChannelAdapter):
    """Enterprise WeChat self-built app adapter (encrypted webhook + active send)."""

    channel_type = ChannelType.WECOM

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._token_lock = asyncio.Lock()
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._connected = False
        self._last_error: str | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._inbound_tasks: set[asyncio.Task[None]] = set()

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("wecom", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _WeComError("企业微信 HTTP 代理配置无效。") from None

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    def _credentials_ready(self) -> tuple[bool, str]:
        s = self._settings
        if not s.wecom_corp_id.strip():
            return False, "请配置企业微信 CorpID。"
        if not s.wecom_agent_id.strip():
            return False, "请配置企业微信 AgentId。"
        if not s.wecom_secret.strip():
            return False, "请配置企业微信应用 Secret。"
        if not s.wecom_token.strip() or not s.wecom_encoding_aes_key.strip():
            return False, "请配置企业微信回调 Token 与 EncodingAESKey。"
        return True, ""

    async def _get_access_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = monotonic()
            if not force_refresh and self._access_token and now < self._token_expires_at:
                return self._access_token
            url = (
                f"{_API_ROOT}/gettoken"
                f"?corpid={quote(self._settings.wecom_corp_id.strip())}"
                f"&corpsecret={quote(self._settings.wecom_secret.strip())}"
            )
            try:
                resp = await self._client_for(url).get(url, timeout=15)
                data = resp.json()
            except (httpx.RequestError, ValueError) as exc:
                raise _WeComError(f"获取企业微信 access_token 失败（{type(exc).__name__}）。") from None
            if not isinstance(data, dict) or data.get("errcode", 0) != 0 or not data.get("access_token"):
                code = data.get("errcode") if isinstance(data, dict) else resp.status_code
                raise _WeComError(f"获取企业微信 access_token 被拒绝（errcode={code}）。")
            self._access_token = str(data["access_token"])
            expires = int(data.get("expires_in") or 7200)
            self._token_expires_at = now + max(60, expires - 120)
            return self._access_token

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(2):
            token = await self._get_access_token(force_refresh=attempt > 0)
            url = f"{_API_ROOT}{path}?access_token={quote(token)}"
            try:
                resp = await self._client_for(url).post(url, json=payload, timeout=20)
                data = resp.json()
            except (httpx.RequestError, ValueError) as exc:
                raise _WeComError(f"企业微信 API 请求失败（{type(exc).__name__}）。") from None
            errcode = data.get("errcode", 0) if isinstance(data, dict) else -1
            if errcode in _TOKEN_EXPIRED_CODES and attempt == 0:
                continue
            if errcode != 0:
                raise _WeComError(f"企业微信发送失败（errcode={errcode}）。")
            return data
        raise _WeComError("企业微信 API 请求失败。")

    async def _upload_media(self, attachment: Attachment) -> tuple[str, str] | None:
        if not attachment.local_path:
            return None
        path = Path(attachment.local_path)
        if not path.is_file():
            return None
        kind_map = {
            AttachmentKind.IMAGE: "image",
            AttachmentKind.VOICE: "voice",
            AttachmentKind.AUDIO: "file",
            AttachmentKind.VIDEO: "video",
            AttachmentKind.FILE: "file",
        }
        wecom_type = kind_map.get(attachment.kind, "file")
        data_bytes = await asyncio.to_thread(path.read_bytes)
        mime = attachment.mime_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        filename = _safe_filename(attachment.filename or path.name)
        if wecom_type == "voice" and path.suffix.lower() != ".amr":
            if ffmpeg_available():
                try:
                    with tempfile.TemporaryDirectory(prefix="wecom-voice-") as tmp:
                        converted = await convert_audio(path, "amr", output_dir=Path(tmp))
                        data_bytes = await asyncio.to_thread(converted.read_bytes)
                    filename = f"{Path(filename).stem}.amr"
                    mime = "audio/amr"
                except Exception as exc:
                    logger.warning("WeCom voice conversion failed, sending as file: %s", type(exc).__name__)
                    wecom_type = "file"
            else:
                wecom_type = "file"
        if len(data_bytes) > _MAX_MEDIA_BYTES:
            return None
        for attempt in range(2):
            token = await self._get_access_token(force_refresh=attempt > 0)
            url = f"{_API_ROOT}/media/upload?access_token={quote(token)}&type={wecom_type}"
            try:
                resp = await self._client_for(url).post(
                    url, files={"media": (filename, data_bytes, mime)}, timeout=30
                )
                result = resp.json()
            except (httpx.RequestError, ValueError):
                return None
            errcode = result.get("errcode", 0) if isinstance(result, dict) else -1
            if errcode in _TOKEN_EXPIRED_CODES and attempt == 0:
                continue
            if errcode == 0 and result.get("media_id"):
                return wecom_type, str(result["media_id"])
            return None
        return None

    async def _download_media(
        self, media_id: str, kind: AttachmentKind, default_ext: str = ""
    ) -> Attachment | None:
        if not media_id:
            return None
        for attempt in range(2):
            token = await self._get_access_token(force_refresh=attempt > 0)
            url = f"{_API_ROOT}/media/get?access_token={quote(token)}&media_id={quote(media_id)}"
            try:
                resp = await self._client_for(url).get(url, timeout=30)
            except httpx.RequestError:
                return None
            content_type = resp.headers.get("content-type", "")
            if "application/json" in content_type.lower():
                try:
                    err = resp.json()
                except ValueError:
                    return None
                if isinstance(err, dict) and err.get("errcode") in _TOKEN_EXPIRED_CODES and attempt == 0:
                    continue
                return None
            if not resp.is_success or len(resp.content) > _MAX_MEDIA_BYTES:
                return None
            mime = content_type.split(";")[0].strip() or "application/octet-stream"
            ext = mimetypes.guess_extension(mime) or default_ext
            dest_dir = self._settings.media_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            filename = _safe_filename(f"wecom_{uuid4().hex}{ext}")
            target = dest_dir / filename
            await asyncio.to_thread(target.write_bytes, resp.content)
            return Attachment(
                kind=kind,
                filename=filename,
                mime_type=mime,
                local_path=str(target),
                size_bytes=len(resp.content),
                source_ref=media_id,
            )
        return None

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if not self._settings.wecom_enabled:
                return
            ok, reason = self._credentials_ready()
            if not ok:
                self._connected = False
                self._last_error = reason
                return
            try:
                await self._get_access_token(force_refresh=True)
                self._connected = True
                self._last_error = None
            except Exception as exc:
                self._connected = False
                self._last_error = str(exc)
                logger.warning("WeCom startup token check failed: %s", exc)

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            tasks = tuple(self._inbound_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._connected = False
            self._access_token = ""
            self._token_expires_at = 0.0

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
        """Handle WeCom GET URL verification (returns plaintext echostr)."""
        if not self._settings.wecom_enabled:
            return 404, "企业微信渠道未启用。"
        sig = query_params.get("msg_signature", "")
        ts = query_params.get("timestamp", "")
        nonce = query_params.get("nonce", "")
        echostr = query_params.get("echostr", "")
        if not verify_wecom_signature(self._settings.wecom_token.strip(), ts, nonce, echostr, sig):
            return 403, "invalid signature"
        try:
            plain = decrypt_wecom_payload(
                self._settings.wecom_encoding_aes_key,
                self._settings.wecom_corp_id.strip(),
                echostr,
            )
        except _WeComError as exc:
            return 400, str(exc)
        self._connected = True
        self._last_error = None
        return 200, plain.decode("utf-8", errors="replace")

    async def handle_webhook(
        self,
        raw_body: bytes,
        headers: dict[str, str],
        query_params: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        """Handle WeCom POST encrypted XML callback."""
        if not self._settings.wecom_enabled:
            return 404, {"detail": "企业微信渠道未启用。"}
        params = query_params or {}
        try:
            outer = _safe_xml(raw_body)
        except _WeComError as exc:
            return 400, {"detail": str(exc)}

        encrypted = _xml_text(outer, "Encrypt")
        if not encrypted:
            return 400, {"detail": "缺少 Encrypt 字段。"}

        sig = params.get("msg_signature", "")
        ts = params.get("timestamp", "")
        nonce = params.get("nonce", "")
        if not verify_wecom_signature(self._settings.wecom_token.strip(), ts, nonce, encrypted, sig):
            return 403, {"detail": "企业微信签名校验失败。"}

        try:
            inner_bytes = decrypt_wecom_payload(
                self._settings.wecom_encoding_aes_key,
                self._settings.wecom_corp_id.strip(),
                encrypted,
            )
            msg = _safe_xml(inner_bytes)
        except _WeComError as exc:
            return 400, {"detail": str(exc)}

        self._connected = True
        self._last_error = None

        msg_id = _xml_text(msg, "MsgId")
        if self._dedup(msg_id):
            return 200, "success"

        msg_type = _xml_text(msg, "MsgType").lower()
        sender = _xml_text(msg, "FromUserName")
        chat_id = _xml_text(msg, "ChatId") or sender
        scope = ChatScope.GROUP if _xml_text(msg, "ChatId") else ChatScope.PRIVATE

        if msg_type == "event" or not sender:
            return 200, "success"

        text = ""
        media_id = _xml_text(msg, "MediaId")
        is_voice = False
        media_kind: AttachmentKind | None = None
        default_ext = ""

        if msg_type == "text":
            text = _xml_text(msg, "Content")
        elif msg_type == "image":
            media_kind = AttachmentKind.IMAGE
            default_ext = ".jpg"
        elif msg_type == "voice":
            media_kind = AttachmentKind.VOICE
            default_ext = ".amr"
            is_voice = True
        elif msg_type == "video":
            media_kind = AttachmentKind.VIDEO
            default_ext = ".mp4"
        elif msg_type == "file":
            media_kind = AttachmentKind.FILE
        else:
            return 200, "success"

        async def _dispatch() -> None:
            attachments: list[Attachment] = []
            if media_kind is not None and media_id:
                att = await self._download_media(media_id, media_kind, default_ext)
                if att is not None:
                    attachments.append(att)
            is_group_callback = bool(_xml_text(msg, "ChatId"))
            inbound = InboundMessage(
                channel=ChannelType.WECOM,
                chat_id=chat_id,
                user_id=sender,
                user_name=sender,
                scope=scope,
                message_id=msg_id,
                text=text,
                attachments=attachments,
                mentioned_bot=(
                    scope == ChatScope.PRIVATE or is_group_callback or "@" in text
                ),
                is_voice_input=is_voice,
            )
            await self.emit_inbound(inbound)

        task = asyncio.create_task(_dispatch())
        self._inbound_tasks.add(task)
        task.add_done_callback(self._inbound_tasks.discard)
        return 200, "success"

    async def send(self, message: OutboundMessage) -> str | None:
        try:
            agent_id = int(self._settings.wecom_agent_id.strip())
        except ValueError as exc:
            raise _WeComError("企业微信 AgentId 须为数字。") from exc

        is_group = message.scope == ChatScope.GROUP
        endpoint = "/appchat/send" if is_group else "/message/send"
        target_field = {"chatid": message.chat_id} if is_group else {"touser": message.chat_id, "agentid": agent_id}

        sent_id: str | None = None
        if message.text.strip():
            for chunk in _split_text(message.text, _TEXT_LIMIT):
                res = await self._post_json(
                    endpoint,
                    {**target_field, "msgtype": "text", "text": {"content": chunk}},
                )
                if res.get("msgid"):
                    sent_id = str(res["msgid"])

        for att in message.attachments:
            uploaded = await self._upload_media(att)
            if not uploaded:
                continue
            wecom_type, media_id = uploaded
            body: dict[str, Any] = {**target_field, "msgtype": wecom_type, wecom_type: {"media_id": media_id}}
            res = await self._post_json(endpoint, body)
            if res.get("msgid"):
                sent_id = str(res["msgid"])
        return sent_id

    def status(self) -> ChannelStatus:
        return ChannelStatus(
            channel=ChannelType.WECOM,
            enabled=self._settings.wecom_enabled,
            connected=self._connected,
            detail=self._last_error or ("Webhook 就绪" if self._connected else "等待配置或回调"),
            extra={"webhook_path": "/webhooks/wecom"},
        )
