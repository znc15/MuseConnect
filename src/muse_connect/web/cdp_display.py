"""Built-in headless browser screen over the Chrome DevTools Protocol (no VNC)."""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import websockets
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from websockets.exceptions import WebSocketException

SCREEN_WIDTH = 1024
SCREEN_HEIGHT = 768
_MAX_MESSAGE = 16 * 1024
_MAX_TEXT = 2048
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_MUSE_SITE = "https://muse.ai"
_MOUSE_ACTIONS = {
    "move": "mouseMoved",
    "down": "mousePressed",
    "up": "mouseReleased",
    "wheel": "mouseWheel",
}
_BUTTONS = {"left", "right", "middle", "none", "back", "forward"}
_KEY_DEFAULTS = {
    "Enter": (13, "Enter"),
    "Backspace": (8, "Backspace"),
    "Tab": (9, "Tab"),
    "Escape": (27, "Escape"),
    "Delete": (46, "Delete"),
    "Home": (36, "Home"),
    "End": (35, "End"),
    "PageUp": (33, "PageUp"),
    "PageDown": (34, "PageDown"),
    "ArrowLeft": (37, "ArrowLeft"),
    "ArrowUp": (38, "ArrowUp"),
    "ArrowRight": (39, "ArrowRight"),
    "ArrowDown": (40, "ArrowDown"),
    " ": (32, "Space"),
}


class _CommandError(Exception):
    """Chrome rejected a forwarded command; the viewer keeps streaming."""


def _loopback_ws(raw: str) -> bool:
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "ws"
        and parsed.hostname in _LOOPBACK_HOSTS
        and port is not None
        and 1 <= port <= 65535
        and parsed.username is None
        and parsed.password is None
    )


def _string(value: object, limit: int) -> str:
    return value if isinstance(value, str) and len(value) <= limit and "\x00" not in value else ""


def _clamp(value: object, minimum: int, maximum: int, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    return min(maximum, max(minimum, int(value)))


class _Channel:
    """Multiplexed CDP commands and events on one browser or page WebSocket."""

    def __init__(self, socket: Any) -> None:
        self._socket = socket
        self._next = 1
        self._pending: dict[int, asyncio.Future] = {}

    def __aiter__(self):
        return self._socket.__aiter__()

    async def _send(
        self, identifier: int, method: str, params: dict, session: str | None
    ) -> None:
        message: dict[str, object] = {"id": identifier, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        await self._socket.send(json.dumps(message))

    async def call(
        self,
        method: str,
        params: dict | None = None,
        session: str | None = None,
        *,
        timeout: float = 10.0,
    ) -> dict:
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        identifier = self._next
        self._next += 1
        # Register before sending so a fast response is never dropped.
        self._pending[identifier] = future
        try:
            await self._send(identifier, method, params or {}, session)
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(identifier, None)

    async def notify(self, method: str, params: dict | None = None, session: str | None = None) -> None:
        identifier = self._next
        self._next += 1
        await self._send(identifier, method, params or {}, session)

    def resolve(self, message: dict) -> None:
        future = self._pending.get(message.get("id"))
        if future is None or future.done():
            return
        error = message.get("error")
        if isinstance(error, dict):
            future.set_exception(_CommandError(str(error.get("message") or "CDP error")))
        else:
            future.set_result(message.get("result") or {})


@dataclass
class _State:
    session: str | None = None
    target: str | None = None
    pending: str = ""
    casting: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: set[asyncio.Task] = field(default_factory=set)


class CdpDisplay:
    """One viewer per attempt, streaming a loopback headless browser over CDP."""

    def __init__(self) -> None:
        self._grant = ""
        self._valid_until = 0.0
        self._attached = False
        self._closed = asyncio.Event()
        self._ws_url = ""
        self._browser_target = False

    def set_target(self, ws_url: str, is_browser_target: bool = False) -> None:
        if not _loopback_ws(ws_url):
            raise HTTPException(503, "内置浏览器调试地址无效，请重试。")
        self._ws_url = ws_url
        self._browser_target = bool(is_browser_target)

    def issue(self) -> str:
        if self._closed.is_set() or self._attached:
            raise HTTPException(409, "登录窗口已关闭或正在使用。")
        self._grant = secrets.token_urlsafe(32)
        self._valid_until = monotonic() + 10
        return self._grant

    def stop(self) -> None:
        self._grant = ""
        self._closed.set()

    def _claim(self, grant: str) -> bool:
        if (
            not self._grant
            or not grant.isascii()
            or monotonic() >= self._valid_until
            or not secrets.compare_digest(self._grant, grant)
        ):
            return False
        self._grant = ""
        self._attached = True
        return True

    async def connect(self, socket: WebSocket) -> None:
        await socket.accept()
        try:
            async with asyncio.timeout(5):
                hello = await socket.receive()
            if not self._claim(hello.get("text") or ""):
                await socket.close(code=1008)
                return
        except (TimeoutError, WebSocketDisconnect, RuntimeError):
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=1008)
            return

        try:
            if not _loopback_ws(self._ws_url):
                raise OSError("invalid cdp target")
            async with websockets.connect(
                self._ws_url,
                proxy=None,
                max_size=8 * 1024 * 1024,
                open_timeout=5,
                close_timeout=2,
            ) as connection:
                await self._stream(socket, _Channel(connection))
        except (OSError, TimeoutError, WebSocketDisconnect, WebSocketException, _CommandError):
            pass
        finally:
            self._attached = False
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=1000 if self._closed.is_set() else 1011)

    async def _stream(self, socket: WebSocket, channel: _Channel) -> None:
        state = _State()
        tasks = [
            asyncio.create_task(self._receive(channel, socket, state)),
            asyncio.create_task(self._forward_input(channel, socket, state)),
            asyncio.create_task(self._closed.wait()),
        ]
        try:
            await self._prepare(channel, state)
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (*tasks, *tuple(state.tasks)):
                task.cancel()
            await asyncio.gather(*tasks, *tuple(state.tasks), return_exceptions=True)
            state.tasks.clear()
            await self._stop_cast(channel, state)

    async def _prepare(self, channel: _Channel, state: _State) -> None:
        if not self._browser_target:
            await self._start_cast(channel, state)
            return
        await channel.call("Target.setDiscoverTargets", {"discover": True})
        target = await self._pick_page(channel)
        if not target:
            raise _CommandError("no page target")
        await self._attach(channel, state, target)

    async def _pick_page(self, channel: _Channel, exclude: str | None = None) -> str:
        result = await channel.call("Target.getTargets")
        pages = [
            info
            for info in result.get("targetInfos") or []
            if isinstance(info, dict)
            and info.get("type") == "page"
            and isinstance(info.get("targetId"), str)
            and info["targetId"] != exclude
        ]
        pages.sort(key=lambda info: not str(info.get("url") or "").startswith(_MUSE_SITE))
        return pages[0]["targetId"] if pages else ""

    async def _attach(self, channel: _Channel, state: _State, target_id: str) -> None:
        async with state.lock:
            if target_id == state.target:
                return
            state.pending = target_id
            try:
                result = await channel.call(
                    "Target.attachToTarget", {"targetId": target_id, "flatten": True}
                )
            finally:
                state.pending = ""
            session = result.get("sessionId")
            if not isinstance(session, str) or not session or session == state.session:
                return
            await self._stop_cast(channel, state)
            state.session, state.target = session, target_id
            await self._start_cast(channel, state)

    async def _fallback(self, channel: _Channel, state: _State) -> None:
        async with state.lock:
            target = await self._pick_page(channel, exclude=state.target)
            if not target or target == state.target:
                return
        await self._attach(channel, state, target)

    async def _start_cast(self, channel: _Channel, state: _State) -> None:
        if state.casting:
            return
        await channel.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": SCREEN_WIDTH,
                "height": SCREEN_HEIGHT,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
            state.session,
        )
        await channel.call(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": 72,
                "maxWidth": SCREEN_WIDTH,
                "maxHeight": SCREEN_HEIGHT,
                "everyNthFrame": 1,
            },
            state.session,
        )
        state.casting = True

    async def _stop_cast(self, channel: _Channel, state: _State) -> None:
        if not state.casting:
            return
        state.casting = False
        with suppress(Exception):
            await channel.notify("Page.stopScreencast", {}, state.session)

    def _spawn(self, state: _State, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        state.tasks.add(task)

        def done(finished: asyncio.Task) -> None:
            state.tasks.discard(finished)
            with suppress(BaseException):
                finished.exception()

        task.add_done_callback(done)

    async def _receive(self, channel: _Channel, socket: WebSocket, state: _State) -> None:
        async for raw in channel:
            if self._closed.is_set():
                return
            try:
                message = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(message, dict):
                continue
            if "id" in message:
                channel.resolve(message)
                continue
            method = message.get("method")
            params = message.get("params")
            params = params if isinstance(params, dict) else {}
            session = message.get("sessionId")
            session = session if isinstance(session, str) else None
            if method == "Page.screencastFrame":
                await self._frame(socket, channel, state, params, session)
            elif not self._browser_target:
                continue
            elif method == "Target.targetCreated":
                info = params.get("targetInfo")
                if (
                    isinstance(info, dict)
                    and info.get("type") == "page"
                    and isinstance(info.get("targetId"), str)
                    and info["targetId"] != state.target
                ):
                    self._spawn(state, self._attach(channel, state, info["targetId"]))
            elif method == "Target.attachedToTarget":
                info = params.get("targetInfo")
                attached = params.get("sessionId")
                if (
                    isinstance(info, dict)
                    and info.get("type") == "page"
                    and isinstance(attached, str)
                    and attached != state.session
                ):
                    self._spawn(state, self._switch(channel, state, attached, info.get("targetId")))
            elif method == "Target.targetDestroyed":
                if params.get("targetId") == state.target:
                    self._spawn(state, self._fallback(channel, state))
            elif method == "Target.detachedFromTarget":
                # The detached session lives in params, not in the top-level envelope.
                detached = params.get("sessionId") or session
                if detached == state.session:
                    self._spawn(state, self._fallback(channel, state))

    async def _switch(
        self, channel: _Channel, state: _State, session: str, target: object
    ) -> None:
        async with state.lock:
            if session == state.session or (isinstance(target, str) and target == state.pending):
                return
            await self._stop_cast(channel, state)
            state.session = session
            state.target = target if isinstance(target, str) else state.target
            await self._start_cast(channel, state)

    async def _frame(
        self,
        socket: WebSocket,
        channel: _Channel,
        state: _State,
        params: dict,
        session: str | None,
    ) -> None:
        data = params.get("data")
        if (
            state.casting
            and (session is None or session == state.session)
            and isinstance(data, str)
            and data
        ):
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.send_json(
                    {"type": "frame", "data": data, "width": SCREEN_WIDTH, "height": SCREEN_HEIGHT}
                )
        with suppress(Exception):
            await channel.notify(
                "Page.screencastFrameAck", {"sessionId": params.get("sessionId")}, session
            )

    async def _forward_input(self, channel: _Channel, socket: WebSocket, state: _State) -> None:
        while not self._closed.is_set():
            try:
                event = await socket.receive()
            except (RuntimeError, WebSocketDisconnect):
                return
            if event.get("type") == "websocket.disconnect":
                return
            text = event.get("text")
            if text is None:
                with suppress(RuntimeError, WebSocketDisconnect):
                    await socket.close(code=1009)
                return
            if len(text.encode("utf-8", "ignore")) > _MAX_MESSAGE:
                with suppress(RuntimeError, WebSocketDisconnect):
                    await socket.close(code=1009)
                return
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            try:
                await self._dispatch(channel, state, message)
            except (_CommandError, WebSocketException, OSError):
                continue

    async def _dispatch(self, channel: _Channel, state: _State, message: dict) -> None:
        if self._browser_target and not state.session:
            return
        kind = message.get("type")
        if kind == "mouse":
            await self._mouse(channel, state, message)
        elif kind == "key":
            await self._key(channel, state, message)
        elif kind == "text":
            await self._text(channel, state, message)
        elif kind == "nav":
            await self._navigate(channel, state, message)

    async def _mouse(self, channel: _Channel, state: _State, message: dict) -> None:
        action = message.get("action")
        kind = _MOUSE_ACTIONS.get(action) if isinstance(action, str) else None
        if kind is None:
            return
        button = message.get("button")
        params: dict[str, object] = {
            "type": kind,
            "x": _clamp(message.get("x"), 0, SCREEN_WIDTH),
            "y": _clamp(message.get("y"), 0, SCREEN_HEIGHT),
            "modifiers": _clamp(message.get("modifiers"), 0, 15),
            "button": button if button in _BUTTONS else ("left" if action in ("down", "up") else "none"),
            "clickCount": _clamp(message.get("clickCount"), 0, 3, 1),
        }
        if kind == "mouseWheel":
            params["deltaX"] = _clamp(message.get("deltaX"), -2000, 2000)
            params["deltaY"] = _clamp(message.get("deltaY"), -2000, 2000)
        await channel.call("Input.dispatchMouseEvent", params, state.session)

    async def _key(self, channel: _Channel, state: _State, message: dict) -> None:
        action = message.get("action")
        if action not in ("down", "up"):
            return
        key = _string(message.get("key"), 64)
        if not key:
            return
        code = _string(message.get("code"), 64) or key
        virtual = message.get("windowsVirtualKeyCode")
        virtual_key = (
            virtual
            if isinstance(virtual, int) and not isinstance(virtual, bool) and 0 <= virtual <= 255
            else 0
        )
        if key in _KEY_DEFAULTS:
            virtual_key, default_code = _KEY_DEFAULTS[key]
            code = code or default_code
        params: dict[str, object] = {
            "type": "keyDown" if action == "down" else "keyUp",
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": virtual_key,
            "nativeVirtualKeyCode": virtual_key,
            "modifiers": _clamp(message.get("modifiers"), 0, 15),
        }
        if action == "down":
            text = "\r" if key == "Enter" else _string(message.get("text"), 32)
            if text:
                params["text"] = text
                params["unmodifiedText"] = text
        await channel.call("Input.dispatchKeyEvent", params, state.session)

    async def _text(self, channel: _Channel, state: _State, message: dict) -> None:
        text = message.get("text")
        if not isinstance(text, str) or not text or len(text) > _MAX_TEXT or "\x00" in text:
            return
        await channel.call("Input.insertText", {"text": text}, state.session)

    async def _navigate(self, channel: _Channel, state: _State, message: dict) -> None:
        action = message.get("action")
        if action == "reload":
            await channel.call("Page.reload", {}, state.session)
            return
        if action != "back":
            return
        history = await channel.call("Page.getNavigationHistory", {}, state.session)
        index = history.get("currentIndex")
        entries = history.get("entries")
        if not isinstance(index, int) or not isinstance(entries, list) or not 0 < index <= len(entries):
            return
        entry = entries[index - 1]
        if isinstance(entry, dict) and isinstance(entry.get("id"), int):
            await channel.call(
                "Page.navigateToHistoryEntry", {"entryId": entry["id"]}, state.session
            )
