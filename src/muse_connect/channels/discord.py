"""Discord Gateway v10 and Bot REST API adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import platform
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from inspect import signature
from itertools import zip_longest
from pathlib import Path
from random import random
from typing import Any, BinaryIO
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import httpx
from websockets.asyncio import client as websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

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

_API_ROOT = "https://discord.com/api/v10"
_USER_AGENT = "MuseConnect (https://github.com/znc15/MuseConnect, 0.5)"
_INTENTS = (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_TEXT_LIMIT = 1950
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
_FATAL_CLOSE_CODES = {4004, 4010, 4011, 4012, 4013, 4014}
# IDENTIFY and RESUME carry the bot token in the WebSocket frame body.
_WS_LOG = logging.Logger(f"{__name__}.websocket")
_WS_LOG.disabled = True
_PRIVATE_HTTP = ContextVar("discord_private_http", default=False)


class _PrivateHTTPFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _PRIVATE_HTTP.get()


_HTTP_FILTER = _PrivateHTTPFilter()


@contextmanager
def _private_http() -> Iterator[None]:
    marker = _PRIVATE_HTTP.set(True)
    try:
        yield
    finally:
        _PRIVATE_HTTP.reset(marker)


class _DiscordError(RuntimeError):
    def __init__(
        self, message: str, *, status_code: int | None = None, code: int | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _display_name(user: dict[str, Any]) -> str:
    return user.get("global_name") or user.get("username") or ""


def _gateway_url(endpoint: str) -> str:
    target = urlsplit(endpoint)
    local_ws = target.scheme == "ws" and target.hostname in ("localhost", "127.0.0.1", "::1")
    if not target.hostname or (target.scheme != "wss" and not local_ws):
        raise _DiscordError("Discord 返回的 Gateway 地址无效。")
    query = [
        (k, v)
        for k, v in parse_qsl(target.query, keep_blank_values=True)
        if k not in ("v", "encoding")
    ]
    return target._replace(
        query=urlencode([*query, ("v", "10"), ("encoding", "json")]), fragment=""
    ).geturl()


def _basename(filename: str) -> str:
    return filename.replace("\\", "/").rsplit("/", 1)[-1]


def _message_payload(text: str, reply_to: str | None = None) -> dict[str, Any]:
    # Relay generated content without triggering mass pings or notifying the quoted author.
    payload: dict[str, Any] = {"allowed_mentions": {"parse": [], "replied_user": False}}
    if text:
        payload["content"] = text
    if reply_to:
        payload["message_reference"] = {"message_id": reply_to}
    return payload


class DiscordAdapter(ChannelAdapter):
    channel_type = ChannelType.DISCORD
    supports_reactions = True
    supports_typing_heartbeat = True

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._connected = False
        self._last_error: str | None = None
        self.bot_id: str | None = None
        self.bot_username: str | None = None
        self._session_id: str | None = None
        self._resume_gateway_url: str | None = None
        self._last_seq: int | None = None
        self._dm_channels: dict[str, str] = {}
        self._dm_channel_ids: set[str] = set()
        # CDN attachment URLs include signatures; leave request logs to other clients.
        for name in ("httpx", "httpcore.http11", "httpcore.http2"):
            logging.getLogger(name).addFilter(_HTTP_FILTER)

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("discord", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _DiscordError("Discord HTTP 代理配置无效。") from None

    async def _api(
        self,
        method: str,
        route: str,
        *,
        payload: dict[str, Any] | None = None,
        file: tuple[str, bytes | BinaryIO, str] | None = None,
    ) -> dict[str, Any]:
        token = self._settings.discord_bot_token
        if not token:
            raise _DiscordError("请配置 Discord Bot Token。")
        url = f"{_API_ROOT}{route}"
        headers = {"Authorization": f"Bot {token}", "User-Agent": _USER_AGENT}
        kwargs = (
            {"json": payload}
            if file is None
            else {"data": {"payload_json": json.dumps(payload)}, "files": {"files[0]": file}}
        )
        for attempt in range(2):
            try:
                with _private_http():
                    response = await self._client_for(url).request(
                        method, url, headers=headers, **kwargs
                    )
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                raise _DiscordError(f"Discord REST 请求失败（{type(exc).__name__}）。") from None
            if response.status_code != 429 or attempt:
                break
            # A 429 confirms the message wasn't accepted, so retrying a POST is safe.
            try:
                retry = float(response.headers.get("Retry-After") or response.json()["retry_after"])
            except (TypeError, ValueError, KeyError):
                break
            if not 0 <= retry <= 45:
                break
            await asyncio.sleep(retry)
            if file is not None and not isinstance(file[1], bytes):
                file[1].seek(0)

        try:
            result = response.json() if response.content else {}
        except ValueError:
            result = None
        if not response.is_success:
            code = result.get("code") if isinstance(result, dict) else None
            raise _DiscordError(
                f"Discord REST 请求失败（HTTP {response.status_code}）。",
                status_code=response.status_code,
                code=code if isinstance(code, int) else None,
            )
        if not isinstance(result, dict):
            raise _DiscordError("Discord REST 返回了无效响应。")
        return result

    async def start(self) -> None:
        async with self._lifecycle_lock:
            self._start_gateway()

    def _start_gateway(self) -> None:
        if not self._settings.discord_enabled or (self._ws_task and not self._ws_task.done()):
            return
        if not self._settings.discord_bot_token:
            self._last_error = "请配置 Discord Bot Token。"
            return
        self._ws_task = asyncio.create_task(self._run_gateway())

    async def _disconnect(self) -> None:
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._connected = False

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._clear_session()
            await self._disconnect()
            tasks = tuple(self._inbound_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self.bot_id = self.bot_username = None
            self._dm_channels.clear()
            self._dm_channel_ids.clear()

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            running = self._ws_task is not None and not self._ws_task.done()
            await self._disconnect()
            await self._close_clients()
            if running:
                self._start_gateway()

    def _clear_session(self) -> None:
        self._session_id = self._resume_gateway_url = None
        self._last_seq = None

    async def _run_gateway(self) -> None:
        delay = 1.0
        while True:
            reconnect_now = False
            try:
                endpoint = self._resume_gateway_url
                if not endpoint:
                    endpoint = (await self._api("GET", "/gateway/bot")).get("url")
                if not isinstance(endpoint, str) or not endpoint:
                    raise _DiscordError("Discord 未返回 Gateway 地址。")
                reconnect_now = await self._connect_gateway(_gateway_url(endpoint))
                self._last_error = "Discord Gateway 正在重连。"
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else None
                if code in (4003, 4007, 4009) or code in _FATAL_CLOSE_CODES:
                    self._clear_session()
                if code == 4014:
                    self._last_error = (
                        "请在 Discord 开发者后台启用 Message Content Intent（4014）。"
                    )
                elif code == 4004:
                    self._last_error = "Discord Bot Token 无效（4004）。"
                else:
                    self._last_error = f"Discord Gateway 连接关闭（{code or 1006}）。"
                if code in _FATAL_CLOSE_CODES:
                    logger.warning("%s", self._last_error)
                    return
            except (ProxyRequiredError, _DiscordError) as exc:
                self._last_error = str(exc)
            except ImportError:
                self._last_error = "Discord Gateway 使用 SOCKS 代理需要安装 python-socks[asyncio]。"
            except (OSError, WebSocketException, ValueError) as exc:
                self._last_error = f"Discord Gateway 连接失败（{type(exc).__name__}）。"
            finally:
                if self._connected:
                    delay = 1.0
                self._connected = False
            if not reconnect_now:
                logger.warning("%s", self._last_error)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    def _identify_frame(self) -> dict[str, Any]:
        token = self._settings.discord_bot_token
        if self._session_id and self._last_seq is not None:
            return {
                "op": 6,
                "d": {"token": token, "session_id": self._session_id, "seq": self._last_seq},
            }
        return {
            "op": 2,
            "d": {
                "token": token,
                "intents": _INTENTS,
                "properties": {
                    "os": platform.system().lower(),
                    "browser": "MuseConnect",
                    "device": "MuseConnect",
                },
            },
        }

    async def _connect_gateway(self, url: str) -> bool:
        proxy = self._proxy_manager.resolve("discord", target_url=url)
        kwargs: dict[str, Any] = {
            "logger": _WS_LOG,
            "user_agent_header": _USER_AGENT,
            "close_timeout": 3.0,
            "ping_interval": None,  # Discord has its own heartbeat protocol.
        }
        if _WS_SUPPORTS_PROXY:
            kwargs["proxy"] = proxy  # Disables environment proxies on a direct route.
        elif proxy is not None:
            raise ProxyRequiredError("Discord Gateway 代理需要 websockets 15 或更高版本。")
        if proxy is None:
            # Block cross-origin redirects on a direct route, as with OneBot.
            kwargs["host"] = urlsplit(url).hostname
        async with websockets.connect(url, **kwargs) as socket:
            try:
                return await self._gateway_session(socket)
            except asyncio.CancelledError:
                # Proxy reload preserves the session; stop() clears it before canceling.
                await socket.close(code=4000 if self._session_id else 1000)
                raise

    async def _gateway_session(self, socket: websockets.ClientConnection) -> bool:
        hello = json.loads(await asyncio.wait_for(socket.recv(), timeout=10.0))
        data = hello.get("d") if isinstance(hello, dict) and hello.get("op") == 10 else None
        interval = data.get("heartbeat_interval") if isinstance(data, dict) else None
        if not isinstance(interval, int | float) or interval <= 0:
            raise _DiscordError("Discord Gateway 未返回有效的 HELLO 心跳间隔。")
        interval /= 1000
        loop = asyncio.get_running_loop()
        pending_since: float | None = None
        heartbeat_timed_out = False

        async def send_heartbeat() -> None:
            nonlocal pending_since
            pending_since = loop.time()
            await socket.send(json.dumps({"op": 1, "d": self._last_seq}))

        async def heartbeat() -> None:
            nonlocal heartbeat_timed_out
            await asyncio.sleep(random() * interval)
            while True:
                if pending_since is not None:
                    remaining = pending_since + interval - loop.time()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                        continue
                    heartbeat_timed_out = True
                    await socket.close(code=4000)
                    return
                await send_heartbeat()
                await asyncio.sleep(interval)

        task = asyncio.create_task(heartbeat())
        try:
            await socket.send(json.dumps(self._identify_frame()))
            while True:
                try:
                    event = json.loads(await socket.recv())
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                op, data = event.get("op"), event.get("d")
                if op == 0:
                    if isinstance(seq := event.get("s"), int):
                        self._last_seq = seq
                    if isinstance(data, dict):
                        self._dispatch(event.get("t"), data)
                elif op == 1:
                    await send_heartbeat()
                elif op == 11:
                    pending_since = None
                elif op in (7, 9):
                    if op == 9 and data is False:
                        self._clear_session()
                    # A normal (1000) client close invalidates the Discord session.
                    await socket.close(code=4000 if self._session_id else 1000)
                    return op == 7 and self._connected
        except ConnectionClosed:
            if heartbeat_timed_out:
                raise _DiscordError("Discord Gateway 心跳未确认，正在重连。") from None
            raise
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError, ConnectionClosed):
                await task

    def _dispatch(self, event_type: str | None, data: dict[str, Any]) -> None:
        if event_type == "READY":
            user = data.get("user")
            session = data.get("session_id")
            if not isinstance(user, dict) or not user.get("id") or not isinstance(session, str):
                raise _DiscordError("Discord Gateway 返回了无效的 READY 会话。")
            self.bot_id = str(user["id"])
            self.bot_username = user.get("username")
            self._session_id = session
            self._resume_gateway_url = data.get("resume_gateway_url")
        if event_type in ("READY", "RESUMED"):
            self._connected = True
            self._last_error = None
        elif event_type == "MESSAGE_CREATE":
            task = asyncio.create_task(self._handle_message(data))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)

    async def _handle_message(self, data: dict[str, Any]) -> None:
        try:
            author = data.get("author") or {}
            user_id = str(author.get("id") or "")
            if not user_id or author.get("bot") or user_id == self.bot_id:
                return
            chat_id, message_id = str(data["channel_id"]), str(data["id"])
            scope = ChatScope.PRIVATE if data.get("guild_id") is None else ChatScope.GROUP
            if scope == ChatScope.PRIVATE:
                self._remember_dm(user_id, chat_id)
            reply = data.get("referenced_message") or {}
            sender = reply.get("author") or {}
            mentioned = scope == ChatScope.PRIVATE
            text = (data.get("content") or "").strip()
            if self.bot_id:
                text, prefix = re.subn(rf"^(?:<@!?{re.escape(self.bot_id)}>[\s,:，：]*)+", "", text)
                mentioned = (
                    mentioned
                    or bool(prefix)
                    or str(sender.get("id")) == self.bot_id
                    or any(
                        str(user.get("id")) == self.bot_id for user in data.get("mentions") or []
                    )
                )
            voice = bool((data.get("flags") or 0) & (1 << 13))
            attachments = []
            for info in data.get("attachments") or []:
                try:
                    attachment = await self._download(info, voice=voice)
                except (_DiscordError, ProxyRequiredError, OSError, ValueError) as exc:
                    logger.warning("Discord 附件下载失败（%s）。", type(exc).__name__)
                    continue
                if attachment is not None:
                    attachments.append(attachment)
            await self.emit_inbound(
                InboundMessage(
                    channel=self.channel_type,
                    scope=scope,
                    chat_id=chat_id,
                    user_id=user_id,
                    user_name=_display_name(author),
                    message_id=message_id,
                    text=text,
                    reply_to_message_id=str(reply["id"]) if reply.get("id") is not None else None,
                    reply_to_text=(reply.get("content") or "").strip(),
                    reply_to_sender=_display_name(sender),
                    attachments=attachments,
                    mentioned_bot=mentioned,
                    is_voice_input=voice,
                    raw=data,
                )
            )
        except Exception as exc:
            logger.warning("Discord 消息处理失败（%s）。", type(exc).__name__)

    async def _download(self, info: dict[str, Any], *, voice: bool) -> Attachment | None:
        size = info.get("size")
        if isinstance(size, int) and size > _MAX_DOWNLOAD_BYTES:
            return None
        url = info.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            return None
        content = bytearray()
        try:
            with _private_http():
                async with self._client_for(url).stream(
                    "GET", url, headers={"User-Agent": _USER_AGENT}
                ) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes(64 * 1024):
                        if len(content) + len(chunk) > _MAX_DOWNLOAD_BYTES:
                            return None
                        content.extend(chunk)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise _DiscordError(f"Discord 附件读取失败（{type(exc).__name__}）。") from None
        filename = _basename(info.get("filename") or "")
        mime_type = (
            info.get("content_type") or response.headers.get("content-type") or ""
        ).partition(";")[0]
        if not mime_type or mime_type == "application/octet-stream":
            mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        suffix = Path(filename).suffix.lower() or mimetypes.guess_extension(mime_type) or ".bin"
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            suffix = ".bin"
        kind = {
            "image": AttachmentKind.IMAGE,
            "video": AttachmentKind.VIDEO,
            "audio": AttachmentKind.VOICE if voice else AttachmentKind.AUDIO,
        }.get(mime_type.partition("/")[0], AttachmentKind.FILE)
        media_dir = self._settings.media_dir
        media_dir.mkdir(parents=True, exist_ok=True)
        path = media_dir / f"{uuid4().hex}{suffix}"
        await asyncio.to_thread(path.write_bytes, content)
        return Attachment(
            kind=kind,
            filename=filename if filename not in ("", ".", "..") else f"attachment{suffix}",
            mime_type=mime_type,
            local_path=str(path),
            size_bytes=len(content),
            duration_sec=info.get("duration_secs"),
            source_ref=str(info["id"]) if info.get("id") is not None else None,
        )

    def _remember_dm(self, user_id: str, channel_id: str) -> str:
        self._dm_channels[user_id] = channel_id
        self._dm_channel_ids.add(channel_id)
        return channel_id

    async def _resolve_dm(self, chat_id: str) -> str:
        if chat_id in self._dm_channel_ids:
            return chat_id
        if cached := self._dm_channels.get(chat_id):
            return cached
        try:
            channel = await self._api(
                "POST", "/users/@me/channels", payload={"recipient_id": chat_id}
            )
        except _DiscordError as exc:
            if (exc.status_code, exc.code) != (404, 10013):  # Unknown User
                raise
            # A saved DM channel may predate this process. Verify its type before sending.
            channel = await self._api("GET", f"/channels/{quote(chat_id, safe='')}")
            if channel.get("type") != 1 or str(channel.get("id")) != chat_id:
                raise _DiscordError(
                    "Discord 私聊目标需要用户 ID 或机器人已加入的私聊频道 ID。"
                ) from None
            self._dm_channel_ids.add(chat_id)
            return chat_id
        if not channel.get("id"):
            raise _DiscordError("Discord 创建私聊时未返回频道 ID。")
        return self._remember_dm(chat_id, str(channel["id"]))

    def _chat_route(self, chat_id: str) -> str:
        return "/channels/" + quote(self._dm_channels.get(chat_id, chat_id), safe="")

    async def send(self, message: OutboundMessage) -> str | None:
        blocks = [message.text]
        uploads = []
        for attachment in message.attachments:
            if attachment.local_path or attachment.data_b64:
                uploads.append(attachment)
            elif attachment.url and attachment.url.startswith(("https://", "http://")):
                blocks.append(attachment.url)
            else:
                blocks.append(f"附件：{_basename(attachment.filename)}（未上传）")
        text = "\n\n".join(filter(None, blocks))
        try:
            chunks = split_message(text, _TEXT_LIMIT)
        except ValueError:
            chunks = [text[i : i + _TEXT_LIMIT] for i in range(0, len(text), _TEXT_LIMIT)]
        chunks = [chunk for chunk in chunks if chunk.strip()]
        if not chunks and not uploads:
            return None
        channel = (
            await self._resolve_dm(message.chat_id)
            if message.scope == ChatScope.PRIVATE
            else message.chat_id
        )
        route = f"/channels/{quote(channel, safe='')}/messages"
        first_id = None
        for index, (chunk, attachment) in enumerate(zip_longest(chunks, uploads)):
            payload = _message_payload(
                chunk or "", message.reply_to_message_id if index == 0 else None
            )
            if attachment is None:
                result = await self._api("POST", route, payload=payload)
            else:
                result = await self._upload(route, payload, attachment)
            if first_id is None and result.get("id") is not None:
                first_id = str(result["id"])
        return first_id

    async def _upload(
        self, route: str, payload: dict[str, Any], attachment: Attachment
    ) -> dict[str, Any]:
        path = Path(attachment.local_path) if attachment.local_path else None
        filename = _basename(attachment.filename)
        if path is not None and filename in ("", "attachment"):
            filename = path.name
        filename = filename or "attachment"
        payload["attachments"] = [{"id": 0, "filename": filename}]
        mime_type = attachment.mime_type
        if mime_type == "application/octet-stream":
            mime_type = mimetypes.guess_type(filename)[0] or mime_type
        if path is not None:
            try:
                with path.open("rb") as file:
                    return await self._api(
                        "POST", route, payload=payload, file=(filename, file, mime_type)
                    )
            except OSError:
                raise _DiscordError("Discord 附件文件读取失败。") from None
        try:
            content = base64.b64decode(attachment.data_b64 or "", validate=True)
        except ValueError:
            raise _DiscordError("Discord 附件的 Base64 数据无效。") from None
        return await self._api("POST", route, payload=payload, file=(filename, content, mime_type))

    async def send_typing(
        self, chat_id: str, scope: ChatScope = ChatScope.PRIVATE, *, thread_id: str | None = None
    ) -> None:
        with suppress(_DiscordError, ProxyRequiredError):
            await self._api("POST", f"{self._chat_route(chat_id)}/typing")

    async def set_reaction(
        self,
        chat_id: str,
        message_id: str,
        emoji: str | None,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
    ) -> bool:
        if not emoji:
            return False
        route = f"{self._chat_route(chat_id)}/messages/{quote(message_id, safe='')}"
        try:
            await self._api("PUT", f"{route}/reactions/{quote(emoji, safe='')}/@me")
        except (_DiscordError, ProxyRequiredError):
            return False
        return True

    async def send_progress(
        self,
        chat_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
    ) -> str | None:
        if not text.strip():
            return None
        preview = text if len(text) <= _TEXT_LIMIT else text[: _TEXT_LIMIT - 1] + "…"
        result = await self._api(
            "POST",
            f"{self._chat_route(chat_id)}/messages",
            payload=_message_payload(preview, reply_to_message_id),
        )
        return str(result["id"]) if result.get("id") is not None else None

    async def edit_progress(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        buttons: list[list[dict[str, str]]] | None = None,
    ) -> bool:
        if not text.strip() or len(text) > _TEXT_LIMIT:
            # The router can replace the progress message with a chunked final reply.
            return False
        await self._api(
            "PATCH",
            f"{self._chat_route(chat_id)}/messages/{quote(message_id, safe='')}",
            payload=_message_payload(text),
        )
        return True

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        await self._api(
            "DELETE", f"{self._chat_route(chat_id)}/messages/{quote(message_id, safe='')}"
        )
        return True

    def status(self) -> ChannelStatus:
        enabled = self._settings.discord_enabled
        connected = enabled and self._connected
        detail = "已停用"
        if enabled:
            detail = (
                "Discord Gateway 已连接"
                if connected
                else self._last_error or "等待 Discord Gateway 连接"
            )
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
