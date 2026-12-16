"""Short lived, same-origin access to the remote (Compose or self-hosted) login screen."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import secrets
from asyncio import open_connection
from contextlib import suppress
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

DEFAULT_DRIVER_URL = "http://muse-browser:4444"
DEFAULT_VNC_HOST = "muse-browser"
DEFAULT_VNC_PORT = 5900
_WEBDRIVER_PORT = 4444
_HOST_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def _reject(message: str) -> ValueError:
    return ValueError(message)


def _valid_host(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    if any(char.isspace() or ord(char) < 0x21 for char in host):
        return False
    return bool(_HOST_PATTERN.fullmatch(host))


def _parse_port(raw: str, default: int) -> int:
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 5:
        raise _reject("端口须为 1 至 65535 之间的整数。")
    port = int(raw)
    if not 1 <= port <= 65535:
        raise _reject("端口须为 1 至 65535 之间的整数。")
    return port


def parse_vnc_address(raw: str) -> tuple[str, int]:
    """Accept ``host``, ``host:port``, ``1.2.3.4:5900`` or ``[::1]:5900``."""
    value = raw.strip()
    if not value:
        raise _reject("请填写 VNC 地址。")
    if any(char.isspace() or ord(char) < 0x20 for char in value):
        raise _reject("VNC 地址不能包含空白或控制字符。")
    if "://" in value or "/" in value or "?" in value or "#" in value or "@" in value:
        raise _reject("VNC 地址只填写 host:port，不要包含协议、路径或凭据。")
    if value.startswith("["):
        host, separator, rest = value[1:].partition("]")
        if not separator or (rest and not rest.startswith(":")):
            raise _reject("请使用 [IPv6]:端口 的格式填写 VNC 地址。")
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise _reject("请填写有效的 IPv6 地址。") from None
        return host, _parse_port(rest[1:] if rest else "", DEFAULT_VNC_PORT)
    host, separator, port = value.partition(":")
    if separator and ":" in port:
        raise _reject("IPv6 地址请使用方括号，例如 [::1]:5900。")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _valid_host(host):
            raise _reject("请填写有效的 VNC 主机名或 IP 地址。") from None
    else:
        if address.version != 4:
            raise _reject("IPv6 地址请使用方括号，例如 [::1]:5900。")
    return host, _parse_port(port, DEFAULT_VNC_PORT)


def validate_driver_url(raw: str) -> str:
    """Return the normalized URL or raise ``ValueError`` for unsafe input."""
    value = raw.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _reject("WebDriver 地址格式无效。") from None
    if (
        not value
        or parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or (port is not None and not 1 <= port <= 65535)
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or any(char.isspace() or ord(char) < 0x20 for char in value)
    ):
        raise _reject("WebDriver 地址须为不含凭据的 http:// 或 https:// 地址。")
    return value.rstrip("/")


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def resolve_remote_targets(driver_url: str, vnc_address: str) -> tuple[str, tuple[str, int]]:
    """Pair a WebDriver endpoint with its VNC endpoint, deriving the missing side."""
    driver = validate_driver_url(driver_url) if driver_url.strip() else ""
    if not driver and not vnc_address.strip():
        return DEFAULT_DRIVER_URL, (DEFAULT_VNC_HOST, DEFAULT_VNC_PORT)
    if driver and not vnc_address.strip():
        host = urlsplit(driver).hostname or DEFAULT_VNC_HOST
        return driver, (host, DEFAULT_VNC_PORT)
    if not driver:
        host, port = parse_vnc_address(vnc_address)
        return f"http://{_url_host(host)}:{_WEBDRIVER_PORT}", (host, port)
    return driver, parse_vnc_address(vnc_address)


class LoginDisplay:
    """One viewer per attempt. The destination is fixed and has no public port."""

    def __init__(self, *, host: str = DEFAULT_VNC_HOST, port: int = DEFAULT_VNC_PORT) -> None:
        self._host = host
        self._port = port
        self._grant = ""
        self._valid_until = 0.0
        self._attached = False
        self._closed = asyncio.Event()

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
        # The regular admin API issues a single-use grant. Keep it out of URLs,
        # proxy logs and WebSocket protocol headers.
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
            async with asyncio.timeout(5):
                reader, writer = await open_connection(self._host, self._port)
            try:
                if not self._closed.is_set():
                    await self._stream(socket, reader, writer)
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
        except (OSError, TimeoutError, WebSocketDisconnect):
            pass
        finally:
            self._attached = False
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=1000 if self._closed.is_set() else 1011)

    async def _stream(
        self, socket: WebSocket, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        async def to_viewer():
            while not self._closed.is_set() and (chunk := await reader.read(65536)):
                if self._closed.is_set():
                    return
                await socket.send_bytes(chunk)

        async def to_browser():
            while not self._closed.is_set():
                event = await socket.receive()
                data = event.get("bytes")
                if self._closed.is_set() or not data or len(data) > 65536:
                    return
                writer.write(data)
                await writer.drain()

        tasks = [
            asyncio.create_task(coro) for coro in (to_viewer(), to_browser(), self._closed.wait())
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
