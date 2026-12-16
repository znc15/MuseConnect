"""Slack Socket Mode WebSocket and Web API adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
from collections import OrderedDict
from contextlib import suppress
from inspect import signature
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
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

_API_ROOT = "https://slack.com/api"
_TEXT_LIMIT = 3500
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
_WS_LOG = logging.Logger(f"{__name__}.websocket")
_WS_LOG.disabled = True


class _SlackError(RuntimeError):
    """Sanitized Slack adapter error."""


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", base).strip(" .")
    return cleaned or fallback


def _split_text(text: str, limit: int) -> list[str]:
    try:
        return split_message(text, limit)
    except ValueError:
        return [text[i : i + limit] for i in range(0, len(text), limit)]


def _is_slack_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "slack.com" or host.endswith(".slack.com")


def _attachment_kind(mime: str) -> AttachmentKind:
    lower = mime.lower()
    if lower.startswith("image/"):
        return AttachmentKind.IMAGE
    if lower.startswith("audio/"):
        return AttachmentKind.AUDIO
    if lower.startswith("video/"):
        return AttachmentKind.VIDEO
    return AttachmentKind.FILE


class SlackAdapter(ChannelAdapter):
    """Slack Socket Mode adapter (zero public domain required)."""

    channel_type = ChannelType.SLACK

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._connected = False
        self._last_error: str | None = None
        self.bot_user_id: str | None = None
        self.bot_name: str | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("slack", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _SlackError("Slack HTTP 代理配置无效。") from None

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    async def _api(
        self,
        method: str,
        *,
        token: str | None = None,
        payload: dict[str, Any] | None = None,
        http_method: str = "POST",
    ) -> dict[str, Any]:
        bearer = (token or self._settings.slack_bot_token).strip()
        if not bearer:
            raise _SlackError("请配置 Slack Bot Token。")
        url = f"{_API_ROOT}/{method}"
        headers = {"Authorization": f"Bearer {bearer}"}
        try:
            if http_method == "GET":
                resp = await self._client_for(url).get(url, headers=headers, params=payload, timeout=20)
            else:
                resp = await self._client_for(url).post(url, headers=headers, json=payload or {}, timeout=20)
            data = resp.json()
        except (httpx.RequestError, ValueError) as exc:
            raise _SlackError(f"Slack API 请求失败（{type(exc).__name__}）。") from None
        if not isinstance(data, dict) or not data.get("ok"):
            err = data.get("error") if isinstance(data, dict) else resp.status_code
            raise _SlackError(f"Slack API 返回错误（{err}）。")
        return data

    def _dedup(self, event_key: str) -> bool:
        if not event_key:
            return False
        if event_key in self._seen:
            return True
        self._seen[event_key] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return False

    async def start(self) -> None:
        async with self._lifecycle_lock:
            self._start_socket()

    def _start_socket(self) -> None:
        if not self._settings.slack_enabled or (self._ws_task and not self._ws_task.done()):
            return
        if not self._settings.slack_bot_token.strip() or not self._settings.slack_app_token.strip():
            self._last_error = "请配置 Slack Bot Token (xoxb-) 与 App Token (xapp-)。"
            return
        self._ws_task = asyncio.create_task(self._run_socket())

    async def _disconnect(self) -> None:
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._connected = False

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._disconnect()
            tasks = tuple(self._inbound_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self.bot_user_id = None
            self.bot_name = None

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            running = self._ws_task is not None and not self._ws_task.done()
            await self._disconnect()
            await self._close_clients()
            if running:
                self._start_socket()

    async def _run_socket(self) -> None:
        backoff = 1.0
        while True:
            try:
                auth = await self._api("auth.test")
                self.bot_user_id = str(auth.get("user_id") or "")
                self.bot_name = str(auth.get("user") or "")

                opened = await self._api(
                    "apps.connections.open", token=self._settings.slack_app_token.strip()
                )
                wss_url = str(opened.get("url") or "").strip()
                if not wss_url.startswith(("wss://", "ws://")):
                    raise _SlackError("Slack Socket Mode 未返回有效的 WebSocket 地址。")

                ws_kwargs: dict[str, Any] = {"logger": _WS_LOG, "ping_interval": 25, "ping_timeout": 20}
                proxy = self._proxy_manager.resolve("slack", target_url=wss_url)
                if _WS_SUPPORTS_PROXY:
                    ws_kwargs["proxy"] = proxy
                elif proxy or self._proxy_manager.proxy_only:
                    raise _SlackError("当前 websockets 版本不支持 WebSocket 代理，已阻止绕过代理连接。")

                async with websockets.connect(wss_url, **ws_kwargs) as ws:
                    self._connected = True
                    self._last_error = None
                    backoff = 1.0
                    async for raw in ws:
                        if not isinstance(raw, str):
                            continue
                        try:
                            frame = json.loads(raw)
                        except ValueError:
                            continue
                        envelope_id = frame.get("envelope_id")
                        if envelope_id:
                            await ws.send(json.dumps({"envelope_id": envelope_id}))
                        frame_type = frame.get("type")
                        if frame_type == "disconnect":
                            break
                        if frame_type == "events_api":
                            payload = frame.get("payload")
                            if isinstance(payload, dict):
                                task = asyncio.create_task(self._handle_event_payload(payload))
                                self._inbound_tasks.add(task)
                                task.add_done_callback(self._inbound_tasks.discard)
            except asyncio.CancelledError:
                self._connected = False
                raise
            except (ProxyRequiredError, _SlackError, WebSocketException, ConnectionClosed, OSError) as exc:
                self._connected = False
                self._last_error = str(exc) or f"Slack Socket Mode 断开（{type(exc).__name__}）。"
                logger.warning("Slack Socket Mode error: %s", self._last_error)
            except Exception as exc:
                self._connected = False
                self._last_error = f"Slack Socket Mode 异常（{type(exc).__name__}）。"
                logger.exception("Unexpected Slack Socket Mode failure")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _download_file(self, item: dict[str, Any]) -> Attachment | None:
        url = str(item.get("url_private_download") or item.get("url_private") or "").strip()
        if not url.startswith("https://"):
            return None
        token = self._settings.slack_bot_token.strip()
        current = url
        try:
            for _ in range(5):
                headers = {"Authorization": f"Bearer {token}"} if _is_slack_host(current) else {}
                async with self._client_for(current).stream(
                    "GET", current, headers=headers, timeout=30, follow_redirects=False
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            return None
                        target_url = urljoin(str(response.url), location)
                        if not target_url.startswith("https://"):
                            return None
                        current = target_url
                        continue
                    if not response.is_success:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes(64 * 1024):
                        total += len(chunk)
                        if total > _MAX_DOWNLOAD_BYTES:
                            return None
                        chunks.append(chunk)
                    content = b"".join(chunks)
                    mime = str(
                        item.get("mimetype")
                        or response.headers.get("content-type", "application/octet-stream")
                    ).split(";")[0]
                    name = _safe_filename(str(item.get("name") or f"{uuid4().hex}"))
                    dest_dir = self._settings.media_dir
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    target = dest_dir / f"slack_{uuid4().hex}_{name}"
                    await asyncio.to_thread(target.write_bytes, content)
                    return Attachment(
                        kind=_attachment_kind(mime),
                        filename=name,
                        mime_type=mime,
                        local_path=str(target),
                        size_bytes=len(content),
                        source_ref=str(item.get("id") or ""),
                    )
            return None
        except httpx.RequestError:
            return None

    async def _handle_event_payload(self, payload: dict[str, Any]) -> None:
        event = payload.get("event")
        if not isinstance(event, dict):
            return
        event_type = str(event.get("type") or "")
        if event_type not in ("message", "app_mention"):
            return
        if event.get("bot_id") or event.get("subtype") in ("bot_message", "message_changed", "message_deleted"):
            return

        user_id = str(event.get("user") or "")
        if not user_id or (self.bot_user_id and user_id == self.bot_user_id):
            return

        channel_id = str(event.get("channel") or "")
        ts = str(event.get("ts") or "")
        if not channel_id or not ts:
            return
        # Deduplicate app_mention + message pair sharing the same channel + ts
        if self._dedup(f"{channel_id}:{ts}"):
            return

        channel_type = str(event.get("channel_type") or "")
        is_dm = channel_type == "im" or channel_id.startswith("D")
        scope = ChatScope.PRIVATE if is_dm else ChatScope.GROUP
        raw_text = str(event.get("text") or "")

        mention_token = f"<@{self.bot_user_id}>" if self.bot_user_id else ""
        mentioned = is_dm or event_type == "app_mention" or (bool(mention_token) and mention_token in raw_text)
        text = raw_text.replace(mention_token, "").strip() if mention_token else raw_text.strip()

        thread_ts = event.get("thread_ts")
        thread_id = str(thread_ts) if isinstance(thread_ts, str) and thread_ts else None

        attachments: list[Attachment] = []
        files = event.get("files")
        if isinstance(files, list):
            for f in files[:6]:
                if isinstance(f, dict):
                    att = await self._download_file(f)
                    if att is not None:
                        attachments.append(att)

        if not text and not attachments:
            return

        inbound = InboundMessage(
            channel=ChannelType.SLACK,
            chat_id=channel_id,
            user_id=user_id,
            user_name=user_id,
            scope=scope,
            thread_id=thread_id,
            message_id=ts,
            text=text,
            attachments=attachments,
            mentioned_bot=mentioned,
        )
        await self.emit_inbound(inbound)

    async def _resolve_channel(self, chat_id: str, scope: ChatScope) -> str:
        # If targeting a Slack User ID (U... or W...) in private scope, open a DM channel first.
        if scope == ChatScope.PRIVATE and chat_id.startswith(("U", "W")):
            res = await self._api("conversations.open", payload={"users": chat_id})
            channel = res.get("channel")
            if isinstance(channel, dict) and channel.get("id"):
                return str(channel["id"])
        return chat_id

    async def _upload_file(self, channel_id: str, att: Attachment, thread_ts: str | None) -> None:
        if not att.local_path:
            return
        path = Path(att.local_path)
        if not path.is_file():
            return
        content = await asyncio.to_thread(path.read_bytes)
        filename = _safe_filename(att.filename or path.name)
        mime = att.mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

        upload_info = await self._api(
            "files.getUploadURLExternal",
            payload={"filename": filename, "length": len(content)},
            http_method="GET",
        )
        upload_url = str(upload_info.get("upload_url") or "")
        file_id = str(upload_info.get("file_id") or "")
        if not upload_url or not file_id:
            return
        resp = await self._client_for(upload_url).post(
            upload_url,
            files={"file": (filename, content, mime)},
            timeout=30,
        )
        if not resp.is_success:
            logger.warning("Slack file upload failed (HTTP %s)", resp.status_code)
            return
        complete_body: dict[str, Any] = {
            "files": [{"id": file_id, "title": filename}],
            "channel_id": channel_id,
        }
        if thread_ts:
            complete_body["thread_ts"] = thread_ts
        await self._api("files.completeUploadExternal", payload=complete_body)

    async def send(self, message: OutboundMessage) -> str | None:
        channel_id = await self._resolve_channel(message.chat_id, message.scope)
        thread_ts = message.thread_id or None
        sent_ts: str | None = None

        if message.text.strip():
            for chunk in _split_text(message.text, _TEXT_LIMIT):
                body: dict[str, Any] = {"channel": channel_id, "text": chunk}
                if thread_ts:
                    body["thread_ts"] = thread_ts
                res = await self._api("chat.postMessage", payload=body)
                if res.get("ts"):
                    sent_ts = str(res["ts"])

        for att in message.attachments:
            try:
                await self._upload_file(channel_id, att, thread_ts)
            except Exception as exc:
                logger.warning("Slack file upload failed: %s", exc)
        return sent_ts

    def status(self) -> ChannelStatus:
        return ChannelStatus(
            channel=ChannelType.SLACK,
            enabled=self._settings.slack_enabled,
            connected=self._connected,
            detail=self._last_error or (f"Socket Mode 已连接 ({self.bot_name or self.bot_user_id})" if self._connected else "等待连接"),
            extra={"bot_user_id": self.bot_user_id or ""},
        )
