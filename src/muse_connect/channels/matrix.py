"""Matrix Client-Server API v3 long-polling adapter."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import re
from collections import OrderedDict
from contextlib import suppress
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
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

_TEXT_LIMIT = 8000
_MAX_MEDIA_BYTES = 20 * 1024 * 1024
_MXC_RE = re.compile(r"^mxc://([A-Za-z0-9._:-]+)/([A-Za-z0-9._-]+)$")


class _MatrixError(RuntimeError):
    """Sanitized Matrix adapter error."""


def _normalize_homeserver(raw: str) -> str:
    url = raw.strip().rstrip("/")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise _MatrixError("Matrix Homeserver 地址须为有效的 http:// 或 https:// 地址。")
    return url


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", base).strip(" .")
    return cleaned or fallback


def _split_text(text: str, limit: int) -> list[str]:
    try:
        return split_message(text, limit)
    except ValueError:
        return [text[i : i + limit] for i in range(0, len(text), limit)]


_FENCE_RE = re.compile(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\r\n]*\n.*?(?:^ {0,3}\1[^\r\n]*$|\Z)")
_CODE_RE = re.compile(r"`+[^`\r\n]+?`+")
_LINK_RE = re.compile(r"\[([^\]\r\n]+)\]\((https?://[^()\s]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*\r\n]+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\s][^*\r\n]*?)\*(?!\*)")


def _matrix_markdown_prose(text: str) -> str:
    spans: list[str] = []

    def stash_code(match: re.Match[str]) -> str:
        spans.append(f"<code>{escape(match.group(0).strip('`'))}</code>")
        return f"\x00{len(spans) - 1}\x00"

    protected = escape(_CODE_RE.sub(stash_code, text))
    protected = _LINK_RE.sub(lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', protected)
    protected = _BOLD_RE.sub(lambda m: f"<strong>{m.group(1)}</strong>", protected)
    protected = _ITALIC_RE.sub(lambda m: f"<em>{m.group(1)}</em>", protected)
    for index, code in enumerate(spans):
        protected = protected.replace(f"\x00{index}\x00", code)
    return protected.replace("\n", "<br>")


def _matrix_markdown_to_html(text: str) -> str:
    """Render a small Markdown subset to escaped Matrix HTML."""
    parts: list[str] = []
    position = 0
    for match in _FENCE_RE.finditer(text):
        if match.start() > position:
            parts.append(_matrix_markdown_prose(text[position : match.start()]))
        block = match.group(0)
        lines = block.splitlines()
        opening = lines[0]
        fence = opening.lstrip().split()[0] if opening.lstrip() else "```"
        has_closing = (
            len(lines) > 1
            and lines[-1].lstrip().startswith(fence[0] * 3)
        )
        body_lines = lines[1:-1] if has_closing else lines[1:]
        body = "\n".join(body_lines).rstrip("\r\n")
        language = opening.strip().lstrip("`~").strip().split()[0] if opening.strip().lstrip("`~").strip() else ""
        cls = f' class="language-{escape(language)}"' if re.fullmatch(r"[A-Za-z0-9_+-]+", language) else ""
        parts.append(f"<pre><code{cls}>{escape(body)}</code></pre>")
        position = match.end()
    if position < len(text):
        parts.append(_matrix_markdown_prose(text[position:]))
    return "".join(parts)


class MatrixAdapter(ChannelAdapter):
    """Matrix Client-Server API v3 adapter (/sync long polling, no public domain)."""

    channel_type = ChannelType.MATRIX

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._sync_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._connected = False
        self._last_error: str | None = None
        self._next_batch: str = ""
        self._sync_token_loaded = False
        self._resolved_user_id: str = ""
        self._dm_rooms: set[str] = set()
        self._user_dm_room: dict[str, str] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()

    def _base_url(self) -> str:
        return _normalize_homeserver(self._settings.matrix_homeserver or "https://matrix.org")

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("matrix", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ImportError, ValueError, httpx.InvalidURL):
            raise _MatrixError("Matrix HTTP 代理配置无效。") from None

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    async def _api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        token = self._settings.matrix_access_token.strip()
        if not token:
            raise _MatrixError("请配置 Matrix Access Token。")
        url = f"{self._base_url()}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            resp = await self._client_for(url).request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                content=content,
                timeout=timeout,
            )
            data = resp.json() if resp.content else {}
        except (httpx.RequestError, ValueError) as exc:
            raise _MatrixError(f"Matrix API 请求失败（{type(exc).__name__}）。") from None
        if not resp.is_success:
            errcode = data.get("errcode") if isinstance(data, dict) else resp.status_code
            raise _MatrixError(f"Matrix API 返回错误（HTTP {resp.status_code} {errcode}）。")
        if not isinstance(data, dict):
            raise _MatrixError("Matrix API 返回了无效响应。")
        return data

    def _dedup(self, event_id: str) -> bool:
        if not event_id:
            return False
        if event_id in self._seen:
            return True
        self._seen[event_id] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return False

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if not self._sync_token_loaded:
                self._sync_token_loaded = True
                self._next_batch = await self._load_sync_token()
            self._start_sync()

    def _sync_token_path(self) -> Path:
        return self._settings.data_dir / "matrix_sync_token.txt"

    async def _load_sync_token(self) -> str:
        path = self._sync_token_path()
        try:
            if path.is_file():
                return (await asyncio.to_thread(path.read_text, encoding="utf-8")).strip()
        except OSError:
            logger.warning("Matrix sync token could not be read")
        return ""

    async def _save_sync_token(self, token: str) -> None:
        path = self._sync_token_path()

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
            temporary.write_text(token, encoding="utf-8")
            os.replace(temporary, path)

        try:
            await asyncio.to_thread(write)
        except OSError:
            logger.warning("Matrix sync token could not be persisted")

    def _start_sync(self) -> None:
        if not self._settings.matrix_enabled or (self._sync_task and not self._sync_task.done()):
            return
        if not self._settings.matrix_access_token.strip():
            self._last_error = "请配置 Matrix Access Token。"
            return
        self._sync_task = asyncio.create_task(self._run_sync())

    async def _disconnect(self) -> None:
        task, self._sync_task = self._sync_task, None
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

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            running = self._sync_task is not None and not self._sync_task.done()
            await self._disconnect()
            await self._close_clients()
            if running:
                self._start_sync()

    def _update_direct_rooms(self, sync_data: dict[str, Any]) -> None:
        account_data = sync_data.get("account_data", {})
        events = account_data.get("events", []) if isinstance(account_data, dict) else []
        for ev in events:
            if isinstance(ev, dict) and ev.get("type") == "m.direct":
                content = ev.get("content")
                if isinstance(content, dict):
                    for user_id, rooms in content.items():
                        if isinstance(rooms, list):
                            for room_id in rooms:
                                if isinstance(room_id, str):
                                    self._dm_rooms.add(room_id)
                                    self._user_dm_room.setdefault(str(user_id), room_id)

    async def _run_sync(self) -> None:
        backoff = 1.0
        while True:
            try:
                if not self._resolved_user_id:
                    configured = self._settings.matrix_user_id.strip()
                    if configured:
                        self._resolved_user_id = configured
                    else:
                        who = await self._api("GET", "/_matrix/client/v3/account/whoami")
                        self._resolved_user_id = str(who.get("user_id") or "")

                params: dict[str, Any] = {"timeout": "30000" if self._next_batch else "0"}
                if self._next_batch:
                    params["since"] = self._next_batch
                else:
                    # Initial sync only grabs next_batch & m.direct state, skipping historical backfill.
                    params["filter"] = '{"room":{"timeline":{"limit":0}}}'

                sync_data = await self._api(
                    "GET", "/_matrix/client/v3/sync", params=params, timeout=45.0
                )
                self._connected = True
                self._last_error = None
                backoff = 1.0

                self._update_direct_rooms(sync_data)
                was_initial = not self._next_batch
                next_batch = sync_data.get("next_batch")
                if isinstance(next_batch, str) and next_batch and next_batch != self._next_batch:
                    self._next_batch = next_batch
                    await self._save_sync_token(next_batch)

                rooms = sync_data.get("rooms", {})
                if not isinstance(rooms, dict):
                    continue

                if self._settings.matrix_auto_join:
                    invites = rooms.get("invite", {})
                    if isinstance(invites, dict):
                        for room_id, invite_data in invites.items():
                            await self._maybe_join_invite(str(room_id), invite_data)

                if was_initial:
                    continue

                joined = rooms.get("join", {})
                if isinstance(joined, dict):
                    for room_id, room_data in joined.items():
                        if not isinstance(room_data, dict):
                            continue
                        summary = room_data.get("summary", {})
                        member_count = None
                        if isinstance(summary, dict):
                            joined_cnt = summary.get("m.joined_member_count")
                            invited_cnt = summary.get("m.invited_member_count") or 0
                            if isinstance(joined_cnt, int):
                                member_count = joined_cnt + (invited_cnt if isinstance(invited_cnt, int) else 0)
                        timeline = room_data.get("timeline", {})
                        events = timeline.get("events", []) if isinstance(timeline, dict) else []
                        for ev in events:
                            if isinstance(ev, dict):
                                task = asyncio.create_task(
                                    self._handle_room_event(str(room_id), ev, member_count)
                                )
                                self._inbound_tasks.add(task)
                                task.add_done_callback(self._inbound_tasks.discard)
            except asyncio.CancelledError:
                self._connected = False
                raise
            except (ProxyRequiredError, _MatrixError, httpx.RequestError, OSError) as exc:
                self._connected = False
                self._last_error = str(exc) or f"Matrix 同步失败（{type(exc).__name__}）。"
                logger.warning("Matrix sync error: %s", self._last_error)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            except Exception:
                self._connected = False
                self._last_error = "Matrix 同步发生异常。"
                logger.exception("Unexpected Matrix sync error")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _maybe_join_invite(self, room_id: str, invite_data: Any) -> None:
        inviter = ""
        is_direct = False
        if isinstance(invite_data, dict):
            state_events = invite_data.get("invite_state", {}).get("events", [])
            for ev in state_events if isinstance(state_events, list) else []:
                if isinstance(ev, dict) and ev.get("type") == "m.room.member":
                    if ev.get("state_key") == self._resolved_user_id:
                        inviter = str(ev.get("sender") or "")
                        is_direct = bool(ev.get("content", {}).get("is_direct"))
        allowed = (
            room_id in self._settings.matrix_groups
            or (inviter and inviter in self._settings.matrix_users)
        )
        if not allowed:
            return
        try:
            await self._api("POST", f"/_matrix/client/v3/join/{quote(room_id, safe='')}")
            if is_direct:
                self._dm_rooms.add(room_id)
                if inviter:
                    self._user_dm_room[inviter] = room_id
        except Exception as exc:
            logger.warning("Matrix auto-join %s failed: %s", room_id, exc)

    async def _download_mxc(self, mxc_url: str, kind: AttachmentKind, filename: str, mime: str) -> Attachment | None:
        match = _MXC_RE.match(mxc_url.strip())
        if not match:
            return None
        server, media_id = match.groups()
        # Try authenticated Matrix v1 media endpoint first, then fallback to v3
        token = self._settings.matrix_access_token.strip()
        for path in (
            f"/_matrix/client/v1/media/download/{quote(server, safe='')}/{quote(media_id, safe='')}",
            f"/_matrix/media/v3/download/{quote(server, safe='')}/{quote(media_id, safe='')}",
        ):
            url = f"{self._base_url()}{path}"
            try:
                resp = await self._client_for(url).get(
                    url, headers={"Authorization": f"Bearer {token}"}, timeout=30
                )
            except httpx.RequestError:
                continue
            if not resp.is_success or len(resp.content) > _MAX_MEDIA_BYTES:
                continue
            actual_mime = mime or resp.headers.get("content-type", "application/octet-stream").split(";")[0]
            clean_name = _safe_filename(filename or f"{uuid4().hex}")
            dest_dir = self._settings.media_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / f"matrix_{uuid4().hex}_{clean_name}"
            await asyncio.to_thread(target.write_bytes, resp.content)
            return Attachment(
                kind=kind,
                filename=clean_name,
                mime_type=actual_mime,
                local_path=str(target),
                size_bytes=len(resp.content),
                source_ref=mxc_url,
            )
        return None

    async def _handle_room_event(
        self, room_id: str, event: dict[str, Any], member_count: int | None
    ) -> None:
        if event.get("type") != "m.room.message":
            return
        event_id = str(event.get("event_id") or "")
        if self._dedup(event_id):
            return
        sender = str(event.get("sender") or "")
        if not sender or (self._resolved_user_id and sender == self._resolved_user_id):
            return
        content = event.get("content")
        if not isinstance(content, dict):
            return
        msgtype = str(content.get("msgtype") or "")
        body = str(content.get("body") or "")

        is_dm = room_id in self._dm_rooms or (member_count is not None and member_count <= 2 and room_id not in self._settings.matrix_groups)
        scope = ChatScope.PRIVATE if is_dm else ChatScope.GROUP
        if is_dm:
            self._user_dm_room[sender] = room_id

        bot_localpart = self._resolved_user_id.lstrip("@").split(":", 1)[0] if self._resolved_user_id else ""
        mentioned = is_dm
        text = body.strip()
        if not is_dm and self._resolved_user_id:
            if self._resolved_user_id in text:
                mentioned = True
                text = text.replace(self._resolved_user_id, "").strip()
            elif bot_localpart and (f"@{bot_localpart}" in text or text.startswith(f"{bot_localpart}:")):
                mentioned = True
                text = re.sub(rf"^(?:@{re.escape(bot_localpart)}|{re.escape(bot_localpart)}:)\s*", "", text).strip()

        attachments: list[Attachment] = []
        is_voice = False
        mxc = str(content.get("url") or "")
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        mime = str(info.get("mimetype") or "")
        if msgtype in ("m.image", "m.audio", "m.video", "m.file") and mxc:
            kind_map = {
                "m.image": AttachmentKind.IMAGE,
                "m.audio": AttachmentKind.VOICE if "org.matrix.msc3245.voice" in content else AttachmentKind.AUDIO,
                "m.video": AttachmentKind.VIDEO,
                "m.file": AttachmentKind.FILE,
            }
            kind = kind_map[msgtype]
            is_voice = kind == AttachmentKind.VOICE
            att = await self._download_mxc(mxc, kind, body or "attachment", mime)
            if att is not None:
                attachments.append(att)
            text = ""
        elif msgtype not in ("m.text", "m.notice", "m.emote"):
            return

        if not text and not attachments:
            return

        inbound = InboundMessage(
            channel=ChannelType.MATRIX,
            chat_id=room_id,
            user_id=sender,
            user_name=sender,
            scope=scope,
            message_id=event_id,
            text=text,
            attachments=attachments,
            mentioned_bot=mentioned,
            is_voice_input=is_voice,
        )
        await self.emit_inbound(inbound)

    async def _resolve_room_id(self, chat_id: str) -> str:
        if chat_id.startswith("!"):
            return chat_id
        if chat_id.startswith("@"):
            cached = self._user_dm_room.get(chat_id)
            if cached:
                return cached
            res = await self._api(
                "POST",
                "/_matrix/client/v3/createRoom",
                json_body={"is_direct": True, "invite": [chat_id]},
            )
            room_id = str(res.get("room_id") or "")
            if room_id:
                self._dm_rooms.add(room_id)
                self._user_dm_room[chat_id] = room_id
                return room_id
        return chat_id

    async def _upload_media(self, att: Attachment) -> tuple[str, str, str, int] | None:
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
        res = await self._api(
            "POST",
            "/_matrix/media/v3/upload",
            params={"filename": filename},
            content=raw,
            content_type=mime,
            timeout=30.0,
        )
        uri = str(res.get("content_uri") or "")
        if not uri:
            return None
        return uri, filename, mime, len(raw)

    async def send(self, message: OutboundMessage) -> str | None:
        room_id = await self._resolve_room_id(message.chat_id)
        encoded_room = quote(room_id, safe="")
        sent_id: str | None = None

        if message.text.strip():
            for chunk in _split_text(message.text, _TEXT_LIMIT):
                txn = uuid4().hex
                res = await self._api(
                    "PUT",
                    f"/_matrix/client/v3/rooms/{encoded_room}/send/m.room.message/{txn}",
                    json_body={
                        "msgtype": "m.text",
                        "body": chunk,
                        "format": "org.matrix.custom.html",
                        "formatted_body": _matrix_markdown_to_html(chunk),
                    },
                )
                if res.get("event_id"):
                    sent_id = str(res["event_id"])

        for att in message.attachments:
            uploaded = await self._upload_media(att)
            if not uploaded:
                continue
            mxc, filename, mime, size = uploaded
            msgtype = {
                AttachmentKind.IMAGE: "m.image",
                AttachmentKind.VOICE: "m.audio",
                AttachmentKind.AUDIO: "m.audio",
                AttachmentKind.VIDEO: "m.video",
            }.get(att.kind, "m.file")
            txn = uuid4().hex
            res = await self._api(
                "PUT",
                f"/_matrix/client/v3/rooms/{encoded_room}/send/m.room.message/{txn}",
                json_body={
                    "msgtype": msgtype,
                    "body": filename,
                    "url": mxc,
                    "info": {"mimetype": mime, "size": size},
                },
            )
            if res.get("event_id"):
                sent_id = str(res["event_id"])
        return sent_id

    def status(self) -> ChannelStatus:
        return ChannelStatus(
            channel=ChannelType.MATRIX,
            enabled=self._settings.matrix_enabled,
            connected=self._connected,
            detail=self._last_error or (f"已连接 ({self._resolved_user_id or self._settings.matrix_homeserver})" if self._connected else "等待同步"),
            extra={"user_id": self._resolved_user_id, "homeserver": self._settings.matrix_homeserver},
        )
