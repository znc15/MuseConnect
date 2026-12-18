"""Official QQ Bot OpenAPI v2 and Gateway / Ed25519 webhook adapter."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import math
import mimetypes
import re
import tempfile
from collections import OrderedDict, deque
from inspect import signature
from pathlib import Path
from time import monotonic, time
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit
from uuid import uuid4

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio import client as websockets
from websockets.exceptions import WebSocketException
from websockets.uri import parse_uri

from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.core.formatter import split_message
from muse_connect.media.audio import convert_audio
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
# websockets DEBUG traces contain the Identify/Resume access token.
_WIRE_LOGGER = logging.Logger(f"{__name__}.wire", level=logging.CRITICAL + 1)
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
_API_ROOT = "https://api.sgroup.qq.com"
_SANDBOX_ROOT = "https://sandbox.api.sgroup.qq.com"
_INTENTS = (1 << 25) | (1 << 30)
_MESSAGE_EVENTS = ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE")
_LIFECYCLE_EVENTS = (
    "GROUP_ADD_ROBOT",
    "GROUP_DEL_ROBOT",
    "GROUP_MSG_RECEIVE",
    "GROUP_MSG_REJECT",
)
_LEADING_MENTION = re.compile(r"^(?:<@!?[^<>\s]+>|@bot(?=\W|$))\s*", re.IGNORECASE)
_CDN_DOMAINS = ("qq.com", "qq.com.cn", "qpic.cn", "qlogo.cn", "gtimg.cn", "gtimg.com")
_DOWNLOAD_LIMIT = 20 * 1024 * 1024
_UPLOAD_LIMIT = 5 * 1024 * 1024
_VOICE_SOURCE_LIMIT = 20 * 1024 * 1024
_VOICE_SUFFIXES = frozenset(
    {".mp3", ".wav", ".ogg", ".oga", ".flac", ".m4a", ".aac", ".amr", ".opus", ".silk", ".slk"}
)
_REPLY_WINDOW = 3600.0  # QQ accepts passive replies for up to 60 minutes.
_CHALLENGE_TOKEN = re.compile(r"^[A-Za-z0-9+/=_.:-]{1,128}$")
_TIMESTAMP = re.compile(r"^[0-9]{1,20}$")
_SAFE_TRACE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_SIGNATURE_WINDOW_SEC = 300.0
_MAX_TRACKED_GROUPS = 200
_MAX_GROUP_HISTORY = 50
_MAX_PASSIVE_HANDLES = 5
_MAX_BATCH_REMOVE = 20
_ASYNC_AUDIT_CODES = frozenset({304023, 304024})
_KNOWN_ERROR_HINTS: dict[int, str] = {
    11253: "应用未开通该接口权限（需在 QQ 开放平台申请或开启对应接口白名单）",
    11254: "应用接口权限或调用频次受限（请在 QQ 开放平台检查权限配置）",
    11255: "接口权限或请求参数校验未通过",
    22009: "触发 QQ 频控或主动消息配额上限",
    304022: "消息被 QQ 平台风控拦截",
    40054002: "机器人在当前群已被禁言",
    40054005: "消息被 QQ 平台去重拦截（msg_id/msg_seq 重复）",
    40103011: "机器人未开启该群管理权限（请在群管理设置中开启对应操作开关）",
}


class _QQBotError(RuntimeError):
    """An error safe to report without including the remote body or URL."""


class QQBotAPIError(_QQBotError):
    """Structured OpenAPI error preserving safe numeric codes and diagnostic hints."""

    def __init__(
        self,
        operation: str,
        *,
        status_code: int,
        code: int | None = None,
        err_code: int | None = None,
        trace_id: str = "",
    ) -> None:
        self.operation = operation
        self.status_code = status_code
        self.code = code
        self.err_code = err_code
        self.trace_id = trace_id if _SAFE_TRACE_ID.fullmatch(trace_id) else ""
        self.hint = _KNOWN_ERROR_HINTS.get(code or -1) or _KNOWN_ERROR_HINTS.get(err_code or -1, "")
        parts = [f"QQ Bot {operation}: HTTP {status_code}"]
        if code is not None:
            parts.append(f"code {code}")
        elif err_code is not None:
            parts.append(f"err_code {err_code}")
        summary = ", ".join(parts)
        if self.hint:
            summary = f"{summary}（{self.hint}）"
        if self.trace_id:
            summary = f"{summary} [trace_id={self.trace_id}]"
        super().__init__(summary)


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _json_object(raw: str | bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _filename(name: str) -> str:
    basename = name.replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", basename).strip(" .") or "attachment"


def _public_http_url(url: str) -> bool:
    if "\\" in url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or parts.username is not None or not host:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".localhost", ".local", ".internal"))


def _cdn_url(url: str) -> bool:
    if not _public_http_url(url):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    return (
        parts.scheme == "https"
        and parts.port in (None, 443)
        and any(host == domain or host.endswith(f".{domain}") for domain in _CDN_DOMAINS)
    )


class QQBotAdapter(ChannelAdapter):
    channel_type = ChannelType.QQ_BOT

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._access_token = ""
        self._refresh_at = 0.0
        self._token_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._running = False
        self._connected = False
        self._last_error: str | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._session_id = ""
        self._sequence: int | None = None
        self._bot_user_id = ""
        self._bot_username = ""
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._reply_sequences: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._group_history: OrderedDict[str, deque[dict[str, Any]]] = OrderedDict()
        self._group_passive_msgs: OrderedDict[str, deque[tuple[float, str]]] = OrderedDict()
        self._group_event_ids: OrderedDict[str, tuple[float, str]] = OrderedDict()

    @property
    def _api_base(self) -> str:
        return _SANDBOX_ROOT if self._settings.qq_bot_sandbox else _API_ROOT

    def _http(self, url: str) -> httpx.AsyncClient:
        kwargs = self._proxy_manager.httpx_client_kwargs("qq_bot", target_url=url)
        proxy = kwargs["proxy"]
        client = self._clients.get(proxy)
        if client is None or client.is_closed:
            client = self._clients[proxy] = httpx.AsyncClient(**kwargs)
        return client

    @staticmethod
    def _parse_error_meta(response: httpx.Response, payload: dict[str, Any] | None) -> tuple[int | None, int | None, str]:
        data = payload or {}
        raw_code = data.get("code")
        code = raw_code if type(raw_code) is int else None
        raw_err = data.get("err_code")
        err_code = raw_err if type(raw_err) is int else None
        trace = (
            _string(response.headers.get("x-tps-trace-id"))
            or _string(data.get("trace_id"))
            or _string(_object(data.get("data")).get("trace_id"))
        )
        return code, err_code, trace

    async def _request_json(
        self,
        method: str,
        url: str,
        operation: str,
        *,
        allow_empty: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            response = await self._http(url).request(method, url, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL, ImportError, ValueError) as exc:
            raise _QQBotError(f"QQ Bot {operation} failed ({type(exc).__name__})") from None
        payload = _json_object(response.content)
        if not response.is_success:
            code, err_code, trace_id = self._parse_error_meta(response, payload)
            raise QQBotAPIError(
                operation,
                status_code=response.status_code,
                code=code,
                err_code=err_code,
                trace_id=trace_id,
            )
        if payload is None:
            if allow_empty and not response.content.strip():
                return {}
            raise _QQBotError(f"QQ Bot {operation}: invalid response")
        code, err_code, trace_id = self._parse_error_meta(response, payload)
        if code is not None and code != 0:
            if code in _ASYNC_AUDIT_CODES or err_code in _ASYNC_AUDIT_CODES:
                logger.info("QQ Bot %s accepted for async audit (code %d)", operation, code)
                return payload
            raise QQBotAPIError(
                operation,
                status_code=response.status_code,
                code=code,
                err_code=err_code,
                trace_id=trace_id,
            )
        return payload

    async def _get_access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if not force and self._access_token and monotonic() < self._refresh_at:
                return self._access_token
            if not self._settings.qq_bot_app_id or not self._settings.qq_bot_client_secret:
                raise _QQBotError("QQ Bot credentials are not configured")
            payload = await self._request_json(
                "POST",
                _TOKEN_URL,
                "token",
                json={
                    "appId": self._settings.qq_bot_app_id,
                    "clientSecret": self._settings.qq_bot_client_secret,
                },
            )
            token = _string(payload.get("access_token"))
            try:
                expires_in = float(payload["expires_in"])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise _QQBotError("QQ Bot token: invalid expiry") from None
            if not token or not math.isfinite(expires_in) or expires_in <= 0:
                raise _QQBotError("QQ Bot token: invalid response")
            self._access_token = token
            self._refresh_at = monotonic() + max(0.0, expires_in - 60.0)
            return token

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._running or not self._settings.qq_bot_enabled:
                return
            if not self._settings.qq_bot_app_id or not self._settings.qq_bot_client_secret:
                self._last_error = "QQ Bot credentials are not configured"
                return
            self._running = True
            await self._start_receiver()

    async def _start_receiver(self) -> None:
        self._last_error = None
        if self._settings.qq_bot_mode == "webhook":
            try:
                await self._get_access_token(force=True)
            except (_QQBotError, ProxyRequiredError) as exc:
                self._connection_error(exc)
            else:
                self._connected = True
        elif self._settings.qq_bot_mode == "websocket":
            self._ws_task = asyncio.create_task(self._gateway_loop())
        else:
            self._last_error = "Invalid QQ Bot receive mode"

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._running = False
            await self._stop_receiver()
            tasks = self._inbound_tasks - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._access_token = ""
            self._session_id, self._sequence = "", None
            self._bot_user_id = ""
            self._bot_username = ""
            self._group_history.clear()
            self._group_passive_msgs.clear()
            self._group_event_ids.clear()

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            await self._stop_receiver()
            await self._close_clients()
            if self._running and self._settings.qq_bot_enabled:
                await self._start_receiver()

    async def _stop_receiver(self) -> None:
        self._connected = False
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    def _connection_error(self, exc: Exception) -> None:
        if isinstance(exc, ProxyRequiredError):
            detail = "QQ Bot: 仅走代理模式已拦截连接"
        elif isinstance(exc, _QQBotError):
            detail = str(exc)
        elif isinstance(exc, ImportError) and "python-socks" in str(exc):
            detail = "QQ Bot WebSocket SOCKS proxy requires python-socks[asyncio]"
        else:
            detail = f"QQ Bot Gateway connection failed ({type(exc).__name__})"
        if detail != self._last_error:
            logger.warning("%s", detail)
        self._last_error = detail

    def status(self) -> ChannelStatus:
        enabled = self._settings.qq_bot_enabled
        connected = enabled and self._connected
        if not enabled:
            detail = "Disabled"
        elif connected:
            detail = (
                "Webhook 模式已就绪 (/webhooks/qq-bot)"
                if self._settings.qq_bot_mode == "webhook"
                else "QQ Bot Gateway connected"
            )
        else:
            detail = self._last_error or "Waiting for QQ Bot"
        return ChannelStatus(
            channel=self.channel_type, enabled=enabled, connected=connected, detail=detail
        )

    async def _gateway_loop(self) -> None:
        delay = 1.0
        while self._running:
            try:
                token = f"QQBot {await self._get_access_token()}"
                gateway = await self._request_json(
                    "GET",
                    f"{self._api_base}/gateway/bot",
                    "gateway discovery",
                    headers={"Authorization": token},
                )
                await self._run_gateway(_string(gateway.get("url")), token)
            except (
                _QQBotError,
                ProxyRequiredError,
                OSError,
                WebSocketException,
                ValueError,
                ImportError,
            ) as exc:
                self._connection_error(exc)
            finally:
                if self._connected:
                    delay = 1.0
                self._connected = False
            await asyncio.sleep(delay)
            delay = min(30.0, delay * 2)

    async def _run_gateway(self, url: str, token: str) -> None:
        proxy = self._proxy_manager.resolve("qq_bot", target_url=url)
        peer = parse_uri(url)
        if peer.username is not None or (
            not peer.secure and peer.host not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise _QQBotError("QQ Bot Gateway returned an unsafe URL")
        kwargs: dict[str, Any] = {"logger": _WIRE_LOGGER, "ping_interval": None}
        if _WS_SUPPORTS_PROXY:
            kwargs["proxy"] = proxy  # None disables websockets' environment proxy discovery.
        elif proxy is not None:
            raise _QQBotError("QQ Bot WebSocket proxy requires websockets 15 or newer")
        if proxy is None:
            # A direct route must not follow a redirect to a different origin.
            kwargs.update(host=peer.host, port=peer.port)
        elif peer.secure:
            kwargs["server_hostname"] = peer.host
        async with websockets.connect(url, **kwargs) as socket:
            await self._read_gateway(socket, token)

    async def _read_gateway(self, socket: websockets.ClientConnection, token: str) -> None:
        hello = _json_object(await asyncio.wait_for(socket.recv(), timeout=10)) or {}
        milliseconds = _object(hello.get("d")).get("heartbeat_interval")
        if (
            hello.get("op") != 10
            or type(milliseconds) not in (int, float)
            or not (0 < milliseconds < math.inf)
        ):
            raise _QQBotError("QQ Bot Gateway: invalid Hello")
        interval = milliseconds / 1000
        if self._session_id and self._sequence is not None:
            op, identify = 6, {"session_id": self._session_id, "seq": self._sequence}
        else:
            op, identify = 2, {"intents": _INTENTS, "shard": [0, 1]}
        await socket.send(json.dumps({"op": op, "d": {"token": token, **identify}}))

        awaiting_ack = False

        async def heartbeat() -> None:
            nonlocal awaiting_ack
            awaiting_ack = True
            await socket.send(json.dumps({"op": 1, "d": self._sequence}))

        async def keep_alive() -> None:
            while True:
                await asyncio.sleep(interval)
                if awaiting_ack:
                    await socket.close(code=4000, reason="QQ Bot heartbeat timeout")
                    return
                await heartbeat()

        task = asyncio.create_task(keep_alive())
        try:
            async for raw in socket:
                frame = _json_object(raw) or {}
                op = frame.get("op")
                if op == 0:
                    if type(seq := frame.get("s")) is int:
                        self._sequence = seq
                    event = frame.get("t")
                    if event == "READY":
                        ready = _object(frame.get("d"))
                        self._session_id = _string(ready.get("session_id"))
                        bot_user = _object(ready.get("user"))
                        if bot_id := _string(bot_user.get("id")):
                            self._bot_user_id = bot_id
                        if bot_name := _string(bot_user.get("username")):
                            self._bot_username = bot_name
                    if event in ("READY", "RESUMED") or event in _MESSAGE_EVENTS or event in _LIFECYCLE_EVENTS:
                        self._connected = True
                        self._last_error = None
                    self._queue_dispatch(frame)
                elif op == 11:
                    awaiting_ack = False
                elif op == 1:
                    await heartbeat()
                elif op in (7, 9):
                    if op == 9 and frame.get("d") is not True:
                        self._session_id, self._sequence = "", None
                    return
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def handle_webhook(
        self, raw_body: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        if not self._settings.qq_bot_enabled or self._settings.qq_bot_mode != "webhook":
            return 404, {"error": "webhook disabled"}
        payload = _json_object(raw_body)
        if payload is None:
            return 400, {"error": "invalid payload"}
        secret = self._settings.qq_bot_client_secret.encode("utf-8")
        if not secret:
            return 401, {"error": "invalid signature"}
        seed = (secret * ((32 + len(secret) - 1) // len(secret)))[:32]
        key = Ed25519PrivateKey.from_private_bytes(seed)

        if payload.get("op") == 13:
            challenge = _object(payload.get("d"))
            plain_token = _string(challenge.get("plain_token"))
            event_ts = _string(challenge.get("event_ts"))
            if (
                not _CHALLENGE_TOKEN.fullmatch(plain_token)
                or not _TIMESTAMP.fullmatch(event_ts)
            ):
                return 400, {"error": "invalid challenge"}
            signature_hex = key.sign((event_ts + plain_token).encode("utf-8")).hex()
            return 200, {"plain_token": plain_token, "signature": signature_hex}
        if payload.get("op") != 0:
            return 400, {"error": "unsupported opcode"}

        normalized = {name.lower(): value for name, value in headers.items()}
        timestamp = normalized.get("x-signature-timestamp", "")
        if not _TIMESTAMP.fullmatch(timestamp):
            return 401, {"error": "invalid signature"}
        if abs(time() - int(timestamp)) > _SIGNATURE_WINDOW_SEC:
            return 401, {"error": "invalid signature"}
        try:
            sig = bytes.fromhex(normalized.get("x-signature-ed25519", ""))
            key.public_key().verify(sig, timestamp.encode("utf-8") + raw_body)
        except (InvalidSignature, ValueError):
            return 401, {"error": "invalid signature"}
        self._queue_dispatch(payload)
        return 200, {"op": 12, "d": 0}

    def _queue_dispatch(self, payload: dict[str, Any]) -> None:
        event = payload.get("t")
        if event in _MESSAGE_EVENTS:
            task = asyncio.create_task(self._handle_dispatch(payload))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)
        elif event in _LIFECYCLE_EVENTS:
            self._handle_lifecycle(payload)

    def _handle_lifecycle(self, payload: dict[str, Any]) -> None:
        event = _string(payload.get("t"))
        data = _object(payload.get("d"))
        group_openid = _string(
            data.get("group_openid") or _object(data.get("group_info")).get("group_openid")
        )
        if not group_openid:
            return
        event_id = _string(payload.get("id") or payload.get("event_id"))
        if event in ("GROUP_ADD_ROBOT", "GROUP_MSG_RECEIVE") and event_id:
            self._group_event_ids[group_openid] = (monotonic() + _REPLY_WINDOW, event_id)
            self._group_event_ids.move_to_end(group_openid)
            while len(self._group_event_ids) > _MAX_TRACKED_GROUPS:
                self._group_event_ids.popitem(last=False)
            logger.info("QQ Bot recorded %s passive event window for group", event)
        elif event in ("GROUP_DEL_ROBOT", "GROUP_MSG_REJECT"):
            self._group_event_ids.pop(group_openid, None)
            self._group_passive_msgs.pop(group_openid, None)
            logger.info("QQ Bot cleared passive handles after %s", event)

    @staticmethod
    def _scene_ext(data: dict[str, Any]) -> dict[str, str]:
        scene = _object(data.get("message_scene"))
        ext = scene.get("ext")
        if not isinstance(ext, list):
            return {}
        parsed: dict[str, str] = {}
        for item in ext:
            if isinstance(item, str) and "=" in item:
                key, _, value = item.partition("=")
                key, value = key.strip(), value.strip()
                if key and value:
                    parsed[key] = value
        return parsed

    def _record_group_message(
        self,
        group_openid: str,
        *,
        message_id: str,
        msg_idx: str,
        user_id: str,
        user_name: str,
        text: str,
        timestamp: str,
        is_bot: bool = False,
    ) -> None:
        if message_id and not is_bot:
            handles = self._group_passive_msgs.get(group_openid)
            if handles is None:
                handles = deque(maxlen=_MAX_PASSIVE_HANDLES)
                self._group_passive_msgs[group_openid] = handles
            else:
                self._group_passive_msgs.move_to_end(group_openid)
            handles.append((monotonic() + _REPLY_WINDOW, message_id))
            while len(self._group_passive_msgs) > _MAX_TRACKED_GROUPS:
                self._group_passive_msgs.popitem(last=False)

        history = self._group_history.get(group_openid)
        if history is None:
            history = deque(maxlen=_MAX_GROUP_HISTORY)
            self._group_history[group_openid] = history
        else:
            self._group_history.move_to_end(group_openid)
        history.append(
            {
                "message_id": message_id,
                "msg_idx": msg_idx,
                "user_id": user_id,
                "user_name": user_name,
                "text": text,
                "timestamp": timestamp,
                "is_bot": is_bot,
            }
        )
        while len(self._group_history) > _MAX_TRACKED_GROUPS:
            self._group_history.popitem(last=False)

    def _lookup_group_by_idx(self, group_openid: str, msg_idx: str) -> dict[str, Any] | None:
        if not msg_idx:
            return None
        history = self._group_history.get(group_openid)
        if not history:
            return None
        for entry in reversed(history):
            if entry["msg_idx"] == msg_idx:
                return dict(entry)
        return None

    def recent_group_messages(self, chat_id: str, limit: int = 10) -> list[dict[str, Any]]:
        history = self._group_history.get(chat_id)
        if not history or limit <= 0:
            return []
        return [dict(entry) for entry in list(history)[-limit:]]

    def lookup_group_message(
        self, chat_id: str, message_id: str | None = None
    ) -> dict[str, Any] | None:
        history = self._group_history.get(chat_id)
        if not history:
            return None
        if message_id:
            for entry in reversed(history):
                if entry["message_id"] == message_id:
                    return dict(entry)
            return None
        return dict(history[-1])

    def _resolve_group_mention(
        self, content: str, raw_mentions: Any
    ) -> tuple[bool, str]:
        bot_ids = {v for v in (self._bot_user_id, self._settings.qq_bot_app_id) if v}
        mentioned = False
        strip_ids: set[str] = set()
        strip_names: set[str] = set()
        if self._bot_username:
            strip_names.add(self._bot_username)

        if isinstance(raw_mentions, list):
            for entry in raw_mentions:
                item = _object(entry)
                ids = [
                    value
                    for key in ("id", "member_openid", "user_openid")
                    if (value := _string(item.get(key)))
                ]
                is_self = (
                    item.get("is_you") is True
                    or any(mid in bot_ids for mid in ids)
                    or (
                        item.get("bot") is True
                        and "is_you" not in item
                        and not self._bot_user_id
                        and (
                            not self._bot_username
                            or _string(item.get("username")) == self._bot_username
                        )
                    )
                )
                if is_self:
                    mentioned = True
                    strip_ids.update(ids)
                    if username := _string(item.get("username")):
                        strip_names.add(username)

        for bid in bot_ids:
            if re.search(rf"<@!?{re.escape(bid)}>", content):
                mentioned = True
                strip_ids.add(bid)

        cleaned = content.strip()
        if mentioned:
            for sid in strip_ids:
                cleaned = re.sub(rf"<@!?{re.escape(sid)}>\s*", "", cleaned)
            for name in strip_names:
                cleaned = re.sub(
                    rf"^@{re.escape(name)}(?=\s|$)\s*", "", cleaned, count=1
                )
            cleaned = cleaned.strip()
        return mentioned, cleaned

    def _duplicate(self, event_id: str, message_id: str) -> bool:
        keys = [
            (kind, value) for kind, value in (("event", event_id), ("message", message_id)) if value
        ]
        duplicate = any(key in self._seen for key in keys)
        for key in keys:
            self._seen[key] = None
            self._seen.move_to_end(key)
        while len(self._seen) > 500:
            self._seen.popitem(last=False)
        return duplicate

    async def _handle_dispatch(self, payload: dict[str, Any]) -> None:
        event = _string(payload.get("t"))
        data = _object(payload.get("d"))
        author = _object(data.get("author"))
        group = event in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE")
        user_id = _string(
            author.get("member_openid") or author.get("id")
            if group
            else author.get("user_openid")
        )
        chat_id = _string(data.get("group_openid")) if group else user_id
        message_id = _string(data.get("id") or data.get("msg_id"))
        if not user_id or not chat_id or author.get("bot") is True:
            return
        if self._duplicate(_string(payload.get("id") or payload.get("event_id")), message_id):
            return
        raw_content = _string(data.get("content")).strip()
        user_name = _string(author.get("member_nickname") or author.get("username"))
        reply_to_id: str | None = None
        reply_to_text = ""
        reply_to_sender = ""
        if event == "GROUP_AT_MESSAGE_CREATE":
            mentioned_bot = True
            text = _LEADING_MENTION.sub("", raw_content, count=1).strip()
        elif event == "GROUP_MESSAGE_CREATE":
            mentioned_bot, text = self._resolve_group_mention(raw_content, data.get("mentions"))
        else:
            mentioned_bot = True
            text = raw_content

        if group:
            ext = self._scene_ext(data)
            if referenced := self._lookup_group_by_idx(chat_id, ext.get("ref_msg_idx", "")):
                reply_to_id = referenced["message_id"] or None
                reply_to_text = referenced["text"]
                reply_to_sender = referenced["user_name"] or referenced["user_id"]
            self._record_group_message(
                chat_id,
                message_id=message_id,
                msg_idx=ext.get("msg_idx", ""),
                user_id=user_id,
                user_name=user_name,
                text=text,
                timestamp=_string(data.get("timestamp")),
            )

        attachments = []
        if isinstance(items := data.get("attachments"), list):
            for item in items:
                try:
                    attachment = await self._download_attachment(_object(item))
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    ImportError,
                    OSError,
                    ProxyRequiredError,
                    ValueError,
                ) as exc:
                    logger.warning("QQ Bot attachment skipped (%s)", type(exc).__name__)
                else:
                    if attachment is not None:
                        attachments.append(attachment)
        try:
            await self.emit_inbound(
                InboundMessage(
                    channel=self.channel_type,
                    chat_id=chat_id,
                    user_id=user_id,
                    user_name=user_name,
                    scope=ChatScope.GROUP if group else ChatScope.PRIVATE,
                    message_id=message_id,
                    text=text,
                    reply_to_message_id=reply_to_id,
                    reply_to_text=reply_to_text,
                    reply_to_sender=reply_to_sender,
                    attachments=attachments,
                    mentioned_bot=mentioned_bot,
                    raw=payload,
                )
            )
        except Exception as exc:
            logger.warning("QQ Bot inbound handler failed (%s)", type(exc).__name__)

    async def _download_attachment(self, item: dict[str, Any]) -> Attachment | None:
        url = _string(item.get("url"))
        if url.startswith("//"):
            url = f"https:{url}"
        if not _cdn_url(url):
            return None
        size = item.get("size")
        if isinstance(size, (int, float)) and size > _DOWNLOAD_LIMIT:
            return None

        for _ in range(4):
            async with self._http(url).stream(
                "GET", url, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.is_redirect and "location" in response.headers:
                    target = urljoin(url, response.headers["location"])
                    if not _cdn_url(target):
                        return None
                    url = target
                    continue
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    return None
                if int(response.headers.get("content-length", "0")) > _DOWNLOAD_LIMIT:
                    return None
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > _DOWNLOAD_LIMIT:
                        return None
                    content.extend(chunk)
                mime = response.headers.get("content-type", "").partition(";")[0].strip()
                break
        else:
            return None

        name = _filename(_string(item.get("filename")) or unquote(urlsplit(url).path))
        declared = _string(item.get("content_type")).partition(";")[0]
        mime = (
            (declared if "/" in declared else "")
            or (mime if mime != "application/octet-stream" else "")
            or mimetypes.guess_type(name)[0]
            or "application/octet-stream"
        ).lower()
        suffix = Path(name).suffix.lower() or mimetypes.guess_extension(mime) or ".bin"
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            suffix = ".bin"
        folder = self._settings.media_dir
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid4().hex}{suffix}"
        await asyncio.to_thread(path.write_bytes, content)
        kind = {
            "image": AttachmentKind.IMAGE,
            "video": AttachmentKind.VIDEO,
            "audio": AttachmentKind.AUDIO,
        }.get(mime.partition("/")[0], AttachmentKind.FILE)
        return Attachment(
            kind=kind,
            filename=name,
            mime_type=mime,
            local_path=str(path),
            size_bytes=len(content),
        )

    def _next_reply_sequence(self, message_id: str) -> int:
        now = monotonic()
        while self._reply_sequences and next(iter(self._reply_sequences.values()))[0] <= now:
            self._reply_sequences.popitem(last=False)
        _, previous = self._reply_sequences.pop(message_id, (0.0, 0))
        sequence = previous + 1
        self._reply_sequences[message_id] = (now + _REPLY_WINDOW, sequence)
        return sequence

    async def _post(
        self,
        path: str,
        operation: str,
        body: dict[str, Any],
        *,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        token = await self._get_access_token()
        return await self._request_json(
            "POST",
            f"{self._api_base}{path}",
            operation,
            allow_empty=allow_empty,
            headers={"Authorization": f"QQBot {token}"},
            json=body,
        )

    async def _delete(self, path: str, operation: str) -> dict[str, Any]:
        token = await self._get_access_token()
        return await self._request_json(
            "DELETE",
            f"{self._api_base}{path}",
            operation,
            allow_empty=True,
            headers={"Authorization": f"QQBot {token}"},
        )

    def _passive_group_fallbacks(self, group_openid: str) -> list[tuple[str, str]]:
        now = monotonic()
        candidates: list[tuple[str, str]] = []
        if handles := self._group_passive_msgs.get(group_openid):
            fresh = deque(
                ((exp, mid) for exp, mid in handles if exp > now),
                maxlen=_MAX_PASSIVE_HANDLES,
            )
            if fresh:
                self._group_passive_msgs[group_openid] = fresh
                for _, mid in reversed(fresh):
                    candidates.append(("msg_id", mid))
            else:
                self._group_passive_msgs.pop(group_openid, None)
        if entry := self._group_event_ids.get(group_openid):
            exp, event_id = entry
            if exp > now:
                candidates.append(("event_id", event_id))
            else:
                self._group_event_ids.pop(group_openid, None)
        return candidates

    async def send(self, message: OutboundMessage) -> str | None:
        target = "groups" if message.scope == ChatScope.GROUP else "users"
        path = f"/v2/{target}/{quote(message.chat_id, safe='')}"
        first_id = None
        sticky_fallback: tuple[str, str] | None = None

        async def post_with_handle(
            base: dict[str, Any], handle: tuple[str, str]
        ) -> dict[str, Any]:
            field_name, handle_id = handle
            seq_key = handle_id if field_name == "msg_id" else f"event:{handle_id}"
            payload = {
                **base,
                field_name: handle_id,
                "msg_seq": self._next_reply_sequence(seq_key),
            }
            return await self._post(f"{path}/messages", "send message", payload)

        async def post_message(body: dict[str, Any]) -> None:
            nonlocal first_id, sticky_fallback
            if reply_id := message.reply_to_message_id:
                result = await post_with_handle(body, ("msg_id", reply_id))
            elif sticky_fallback is not None:
                result = await post_with_handle(body, sticky_fallback)
            else:
                try:
                    result = await self._post(f"{path}/messages", "send message", dict(body))
                except QQBotAPIError as exc:
                    if message.scope != ChatScope.GROUP or exc.code in {40054002, 304022}:
                        raise
                    fallbacks = self._passive_group_fallbacks(message.chat_id)
                    if not fallbacks:
                        raise
                    last_exc: QQBotAPIError = exc
                    result = {}
                    for handle in fallbacks:
                        try:
                            result = await post_with_handle(body, handle)
                        except QQBotAPIError as retry_exc:
                            last_exc = retry_exc
                            continue
                        sticky_fallback = handle
                        logger.info(
                            "QQ Bot proactive group send fell back to passive %s window",
                            handle[0],
                        )
                        break
                    else:
                        if last_exc.code is not None or exc.code is None:
                            raise last_exc from None
                        raise exc from None
            sent_id = _string(result.get("id"))
            if sent_id and message.scope == ChatScope.GROUP:
                self._record_group_message(
                    message.chat_id,
                    message_id=sent_id,
                    msg_idx="",
                    user_id=self._bot_user_id,
                    user_name=self._bot_username or "机器人",
                    text=_string(body.get("content")).strip() or "[媒体消息]",
                    timestamp=_string(result.get("timestamp")),
                    is_bot=True,
                )
            first_id = first_id or sent_id or None

        caption = message.metadata.get("caption") if message.attachments else None
        text = "\n\n".join(part for part in (message.text, _string(caption)) if part.strip())
        for chunk in split_message(text, 1900):
            if chunk.strip():
                await post_message({"content": chunk, "msg_type": 0})
        for attachment in message.attachments:
            if attachment.kind == AttachmentKind.IMAGE:
                try:
                    file_info = await self._upload_image(path, attachment)
                except (_QQBotError, OSError, ValueError) as exc:
                    logger.warning("QQ Bot image upload failed (%s)", type(exc).__name__)
                    note = f"[图片上传失败：{_filename(attachment.filename)[:200]}]"
                else:
                    await post_message(
                        {"content": " ", "msg_type": 7, "media": {"file_info": file_info}}
                    )
                    continue
            elif self._is_voice_attachment(attachment):
                try:
                    file_info = await self._upload_voice(path, attachment)
                    await post_message(
                        {"content": " ", "msg_type": 7, "media": {"file_info": file_info}}
                    )
                    continue
                except (_QQBotError, ImportError, OSError, RuntimeError, ValueError) as exc:
                    logger.warning("QQ Bot voice upload failed (%s)", type(exc).__name__)
                    voice_error: Exception = exc
                try:
                    file_info = await self._upload_audio_file(path, attachment)
                    await post_message(
                        {"content": " ", "msg_type": 7, "media": {"file_info": file_info}}
                    )
                    continue
                except (_QQBotError, ImportError, OSError, RuntimeError, ValueError) as exc:
                    logger.warning("QQ Bot audio file fallback failed (%s)", type(exc).__name__)
                    note = self._voice_failure_note(attachment, voice_error, exc)
            else:
                note = f"[附件未发送：{_filename(attachment.filename)[:200]}]"
            await post_message({"content": note, "msg_type": 0})
        return first_id

    @staticmethod
    def _is_voice_attachment(attachment: Attachment) -> bool:
        if attachment.kind in (AttachmentKind.VOICE, AttachmentKind.AUDIO):
            return True
        mime = (attachment.mime_type or "").partition(";")[0].strip().lower()
        if mime.startswith("audio/"):
            return True
        return Path(_filename(attachment.filename)).suffix.lower() in _VOICE_SUFFIXES

    @staticmethod
    def _delivery_failure_reason(exc: Exception) -> str:
        if isinstance(exc, QQBotAPIError):
            code = (
                f"，code {exc.code}"
                if exc.code is not None
                else (f"，err_code {exc.err_code}" if exc.err_code is not None else "")
            )
            reason = f"QQ 接口拒绝（HTTP {exc.status_code}{code}）"
            if exc.hint:
                reason = f"{reason}：{exc.hint}"
            return reason
        if isinstance(exc, _QQBotError):
            return str(exc)
        if isinstance(exc, ImportError):
            return "当前环境缺少 SILK 语音转码组件"
        if isinstance(exc, OSError):
            return "读取音频文件失败"
        return str(exc) or "音频转码失败"

    @classmethod
    def _voice_failure_note(
        cls, attachment: Attachment, voice_error: Exception, file_error: Exception
    ) -> str:
        voice_reason = cls._delivery_failure_reason(voice_error)[:200]
        file_reason = cls._delivery_failure_reason(file_error)[:200]
        note = f"[语音发送失败：{_filename(attachment.filename)[:200]}] {voice_reason}"
        if file_reason == voice_reason:
            note += "；文件降级也失败"
        else:
            note += f"；文件降级失败：{file_reason}"
        if attachment.url and _public_http_url(attachment.url):
            note = f"{note}\n{attachment.url}"
        return note

    async def recall_message(
        self,
        chat_id: str,
        message_id: str,
        *,
        scope: ChatScope = ChatScope.GROUP,
    ) -> dict[str, Any]:
        target_chat = chat_id.strip()
        target_msg = message_id.strip()
        if not target_chat or not target_msg:
            return {"ok": False, "supported": True, "detail": "请提供群聊 ID 与消息 ID。"}
        target = "groups" if scope == ChatScope.GROUP else "users"
        path = f"/v2/{target}/{quote(target_chat, safe='')}/messages/{quote(target_msg, safe='')}"
        try:
            await self._delete(path, "recall message")
        except QQBotAPIError as exc:
            logger.warning("%s", exc)
            return {
                "ok": False,
                "supported": True,
                "code": exc.code,
                "err_code": exc.err_code,
                "http_status": exc.status_code,
                "trace_id": exc.trace_id,
                "detail": str(exc),
            }
        except (_QQBotError, ProxyRequiredError) as exc:
            logger.warning("%s", exc)
            return {"ok": False, "supported": True, "detail": str(exc)}
        return {"ok": True, "supported": True, "detail": "已撤回目标消息。"}

    async def delete_message(
        self, chat_id: str, message_id: str, *, scope: ChatScope = ChatScope.GROUP
    ) -> bool:
        result = await self.recall_message(chat_id, message_id, scope=scope)
        return bool(result.get("ok"))

    async def remove_group_members(
        self,
        chat_id: str,
        member_ids: list[str],
    ) -> dict[str, Any]:
        group_openid = chat_id.strip()
        cleaned = list(dict.fromkeys(mid.strip() for mid in member_ids if mid and mid.strip()))
        if not group_openid or not cleaned:
            return {"ok": False, "supported": True, "detail": "请提供群聊 ID 与至少一位成员 OpenID。"}
        path = f"/v2/groups/{quote(group_openid, safe='')}/batch_remove_members"
        removed: list[str] = []
        for offset in range(0, len(cleaned), _MAX_BATCH_REMOVE):
            batch = cleaned[offset : offset + _MAX_BATCH_REMOVE]
            try:
                await self._post(
                    path,
                    "remove group members",
                    {"member_openids": batch},
                    allow_empty=True,
                )
            except QQBotAPIError as exc:
                logger.warning("%s", exc)
                return {
                    "ok": False,
                    "supported": True,
                    "removed": removed,
                    "failed": cleaned[offset:],
                    "code": exc.code,
                    "err_code": exc.err_code,
                    "http_status": exc.status_code,
                    "trace_id": exc.trace_id,
                    "detail": str(exc),
                }
            except (_QQBotError, ProxyRequiredError) as exc:
                logger.warning("%s", exc)
                return {
                    "ok": False,
                    "supported": True,
                    "removed": removed,
                    "failed": cleaned[offset:],
                    "detail": str(exc),
                }
            removed.extend(batch)
        return {
            "ok": True,
            "supported": True,
            "removed": removed,
            "failed": [],
            "detail": f"已移出 {len(removed)} 名群成员。",
        }

    async def _upload_image(self, path: str, attachment: Attachment) -> str:
        body: dict[str, Any] = {"file_type": 1, "srv_send_msg": False}
        if attachment.url and _public_http_url(attachment.url):
            body["url"] = attachment.url
        else:
            name = attachment.filename
            if attachment.data_b64:
                if len(attachment.data_b64) > 4 * ((_UPLOAD_LIMIT + 2) // 3):
                    raise _QQBotError("QQ Bot image exceeds the direct-upload limit")
                content = base64.b64decode(attachment.data_b64, validate=True)
            elif attachment.local_path:
                source = Path(attachment.local_path)

                def read_image() -> bytes:
                    with source.open("rb") as file:
                        return file.read(_UPLOAD_LIMIT + 1)

                content = await asyncio.to_thread(read_image)
                if name == "attachment":
                    name = source.name
            else:
                raise _QQBotError("QQ Bot image has no upload source")
            if not content or len(content) > _UPLOAD_LIMIT:
                raise _QQBotError("QQ Bot image has an invalid size for direct upload")
            filename = _filename(name)
            if not Path(filename).suffix:
                filename += mimetypes.guess_extension(attachment.mime_type) or ""
            body["file_name"] = filename
            body["file_data"] = base64.b64encode(content).decode("ascii")
        result = await self._post(f"{path}/files", "upload image", body)
        if not (file_info := _string(result.get("file_info"))):
            raise _QQBotError("QQ Bot upload image: no file_info")
        return file_info

    @staticmethod
    async def _voice_source(attachment: Attachment, directory: Path) -> Path:
        if attachment.local_path:
            source = Path(attachment.local_path)
            if await asyncio.to_thread(source.is_file):
                if source.stat().st_size > _VOICE_SOURCE_LIMIT:
                    raise _QQBotError("音频文件超过 20 MB，无法转换为语音")
                return source
        if attachment.data_b64:
            if len(attachment.data_b64) > 4 * ((_VOICE_SOURCE_LIMIT + 2) // 3):
                raise _QQBotError("音频文件超过 20 MB，无法转换为语音")
            content = base64.b64decode(attachment.data_b64, validate=True)
            if not content:
                raise _QQBotError("音频数据为空")
            filename = _filename(attachment.filename)
            suffix = Path(filename).suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                suffix = mimetypes.guess_extension(attachment.mime_type or "") or ".mp3"
            target = directory / f"source{suffix}"
            await asyncio.to_thread(target.write_bytes, content)
            return target
        raise _QQBotError("没有可上传的音频文件")

    async def _upload_voice(self, path: str, attachment: Attachment) -> str:
        with tempfile.TemporaryDirectory(prefix="muse-qq-voice-") as tmp:
            directory = Path(tmp)
            source = await self._voice_source(attachment, directory)
            try:
                silk_path = await convert_audio(source, "silk", output_dir=directory)
                size = silk_path.stat().st_size
                if size <= 0:
                    raise _QQBotError("转换后的语音为空")
                if size > _UPLOAD_LIMIT:
                    raise _QQBotError("转换后的语音超过 5 MB 上传限制")
                silk = await asyncio.to_thread(silk_path.read_bytes)
            except OSError as exc:
                raise _QQBotError("读取转换后的语音文件失败") from exc
            filename = Path(_filename(attachment.filename))
            body: dict[str, Any] = {
                "file_type": 3,
                "srv_send_msg": False,
                "file_name": f"{filename.stem or 'voice'}.silk",
                "file_data": base64.b64encode(silk).decode("ascii"),
            }
            result = await self._post(f"{path}/files", "upload voice", body)
        if not (file_info := _string(result.get("file_info"))):
            raise _QQBotError("QQ 接口未返回语音 file_info")
        return file_info

    async def _upload_audio_file(self, path: str, attachment: Attachment) -> str:
        with tempfile.TemporaryDirectory(prefix="muse-qq-file-") as tmp:
            directory = Path(tmp)
            source = await self._voice_source(attachment, directory)
            size = source.stat().st_size
            if size <= 0:
                raise _QQBotError("音频文件为空")
            if size > _UPLOAD_LIMIT:
                raise _QQBotError("音频文件超过 5 MB 直传上限")
            content = await asyncio.to_thread(source.read_bytes)
            name = _filename(attachment.filename)
            if name == "attachment":
                name = source.name
            if not Path(name).suffix:
                suffix = (
                    mimetypes.guess_extension(attachment.mime_type or "")
                    or source.suffix
                    or ".mp3"
                )
                name += suffix
            body = {
                "file_type": 4,
                "srv_send_msg": False,
                "file_name": name,
                "file_data": base64.b64encode(content).decode("ascii"),
            }
            result = await self._post(f"{path}/files", "upload file", body)
        if not (file_info := _string(result.get("file_info"))):
            raise _QQBotError("QQ 接口未返回文件 file_info")
        return file_info
