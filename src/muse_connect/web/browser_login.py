"""One short-lived browser sign-in per console, bound to a single target and ticket."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import secrets
from dataclasses import dataclass, field
from importlib.util import find_spec
from math import ceil
from time import monotonic
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket
from starlette.requests import HTTPConnection

from muse_connect.muse.base import MuseAuthError, MuseError
from muse_connect.web.accounts import PRIMARY, AccountManager, _label, _proxy_input
from muse_connect.web.cdp_display import SCREEN_HEIGHT, SCREEN_WIDTH, CdpDisplay
from muse_connect.web.login_display import (
    DEFAULT_DRIVER_URL,
    DEFAULT_VNC_HOST,
    DEFAULT_VNC_PORT,
    LoginDisplay,
    resolve_remote_targets,
)
from muse_connect.web.login_window import (
    LoginWindow,
    detect_local_browser,
    has_gui_display,
    login_proxy,
)

LOGIN_SECONDS = 300
CHECK_INTERVAL = 1.0
_LOCAL = {"localhost", "127.0.0.1", "::1", "testclient"}
_WEAK_TOKENS = {"", "change-me-to-a-strong-random-token"}
_TRUTHY = {"1", "true", "yes", "on"}
_DESKTOP_MODES = ("chrome", "edge")
_BROWSER_ENV = {
    "browser_login_mode": "MUSE_BROWSER_LOGIN",
    "browser_allow_remote_http": "MUSE_BROWSER_ALLOW_REMOTE_HTTP",
    "browser_driver_url": "MUSE_BROWSER_DRIVER_URL",
    "browser_vnc_address": "MUSE_BROWSER_VNC_ADDR",
    "browser_vnc_password": "MUSE_BROWSER_VNC_PASSWORD",
}

_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "fc00::/7",
        "fe80::/10",
        "::1/128",
    )
)


def _trusted_proxy(request: HTTPConnection) -> bool:
    client = request.client
    host = client.host if client is not None else ""
    if host in _LOCAL:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in _PRIVATE_NETWORKS if address.version == network.version)


def _forwarded_https(request: HTTPConnection) -> bool:
    if not _trusted_proxy(request):
        return False
    proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return proto == "https"


def _effective_origin(request: HTTPConnection) -> str:
    scheme = (
        "https"
        if request.url.scheme in ("https", "wss") or _forwarded_https(request)
        else "http"
    )
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


def _is_local(request: HTTPConnection) -> bool:
    return (
        request.url.hostname in _LOCAL
        and request.client is not None
        and request.client.host in _LOCAL
    )


def _is_https(request: HTTPConnection) -> bool:
    return request.url.scheme in ("https", "wss") or _forwarded_https(request)


@dataclass(frozen=True)
class _Plan:
    """What this request may open, resolved from the current runtime settings."""

    public: str = "off"
    launch: str = ""
    transport: str = ""
    driver_url: str = DEFAULT_DRIVER_URL
    vnc_target: tuple[str, int] = (DEFAULT_VNC_HOST, DEFAULT_VNC_PORT)
    vnc_password: str = field(default="", repr=False)
    error: str = ""

    def display(self) -> LoginDisplay | CdpDisplay:
        if self.transport == "cdp":
            return CdpDisplay()
        host, port = self.vnc_target
        return LoginDisplay(host=host, port=port)


@dataclass
class _Attempt:
    target: str | None
    profile_id: str
    origin: str
    automatic: bool
    launch_mode: str = ""
    transport: str = ""
    driver_url: str = DEFAULT_DRIVER_URL
    vnc_target: tuple[str, int] = (DEFAULT_VNC_HOST, DEFAULT_VNC_PORT)
    vnc_password: str = field(default="", repr=False)
    display: LoginDisplay | CdpDisplay = field(default_factory=LoginDisplay)
    ticket: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    deadline: float = field(default_factory=lambda: monotonic() + LOGIN_SECONDS)
    phase: str = "opening"
    error: str = ""
    identity: str = ""
    vm_id: str = ""
    credential: str = field(default="", repr=False)
    account_proxy: str = field(default="", repr=False)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.deadline - monotonic())

    def stop(self, message: str = "") -> None:
        self.phase = "failed" if message else "cancelled"
        self.error = message
        self.credential = ""
        self.display.stop()
        self.wake.set()

    def view(self) -> dict:
        result = {"phase": self.phase, "remaining": ceil(self.remaining), "error": self.error}
        if self.phase == "ready":
            result.update(identity=self.identity, vm_id=self.vm_id)
        return result


class BrowserLogins:
    def __init__(self, accounts: AccountManager):
        self.accounts = accounts
        self.active: _Attempt | None = None

    def _setting(self, attr: str) -> Any:
        """Runtime settings win, then the environment, then the loaded ``.env`` value."""
        settings = self.accounts.service.settings
        manager = self.accounts.service.settings_manager
        if manager is not None and manager.is_overridden(attr):
            return getattr(settings, attr)
        raw = os.getenv(_BROWSER_ENV[attr])
        if raw is None:
            return getattr(settings, attr)
        if attr == "browser_allow_remote_http":
            return raw.strip().lower() in _TRUTHY
        if attr == "browser_login_mode":
            return raw.strip().lower() or getattr(settings, attr)
        return raw

    def _embedded(
        self, request: HTTPConnection, public: str, launch: str, transport: str
    ) -> _Plan:
        settings = self.accounts.service.settings
        local = _is_local(request)
        if settings.admin_token in _WEAK_TOKENS:
            return _Plan(error="请先设置独立的管理员令牌并重启服务。")
        if public == "docker" and not local:
            return _Plan(error="请通过 localhost 访问独立登录桌面。")
        if public == "embedded" and not local and not _is_https(request):
            if not self._setting("browser_allow_remote_http"):
                return _Plan(
                    error=(
                        "请通过 HTTPS 访问控制台，或在系统设置「网页登录」／.env 开启"
                        " MUSE_BROWSER_ALLOW_REMOTE_HTTP=true（仅限内网）后重试。"
                    )
                )
        if not find_spec("selenium"):
            return _Plan(error="登录依赖缺失，请更新服务并重启。")
        driver_url = DEFAULT_DRIVER_URL
        vnc_target = (DEFAULT_VNC_HOST, DEFAULT_VNC_PORT)
        if transport == "vnc" or public == "docker":
            try:
                driver_url, vnc_target = resolve_remote_targets(
                    self._setting("browser_driver_url"),
                    self._setting("browser_vnc_address") if public != "docker" else "",
                )
            except ValueError:
                return _Plan(
                    error=(
                        "远程登录地址无效，请在系统设置「网页登录」检查 WebDriver 地址与 VNC 地址。"
                    )
                )
        return _Plan(
            public=public,
            launch=launch,
            transport=transport,
            driver_url=driver_url,
            vnc_target=vnc_target,
            vnc_password=self._setting("browser_vnc_password") if transport == "vnc" else "",
        )

    def _desktop(self, mode: str) -> _Plan:
        if not find_spec("selenium"):
            return _Plan(error="登录依赖缺失，请更新服务并重启。")
        return _Plan(public=mode, launch=mode)

    def resolve(self, request: HTTPConnection) -> _Plan:
        if self.accounts.mock:
            return _Plan(public="mock")
        mode = str(self._setting("browser_login_mode") or "auto")
        local = _is_local(request) and has_gui_display()
        if mode in _DESKTOP_MODES:
            if local:
                return self._desktop(mode)
            return self._embedded(request, "embedded", f"cdp:{mode}", "cdp")
        if mode in ("cdp", "headless"):
            return self._embedded(request, "embedded", f"cdp:{detect_local_browser()}", "cdp")
        if mode == "embedded":
            return self._embedded(request, "embedded", "embedded", "vnc")
        if mode == "docker":
            return self._embedded(request, "docker", "docker", "")
        if mode != "auto":
            return _Plan(error="该实例已关闭网页登录。")
        if self._setting("browser_driver_url").strip() or self._setting("browser_vnc_address").strip():
            return self._embedded(request, "embedded", "embedded", "vnc")
        if local:
            return self._desktop(detect_local_browser())
        return self._embedded(request, "embedded", f"cdp:{detect_local_browser()}", "cdp")

    async def close(self) -> None:
        if attempt := self.active:
            attempt.stop()
            if attempt.task:
                await attempt.task
        self.active = None

    async def _account_proxy(self, attempt: _Attempt) -> str:
        """A saved account signs in through its saved exit; a new one through the chosen exit."""
        if attempt.target is None:
            return attempt.account_proxy
        return await self.accounts.exit_of(attempt.target)

    async def start(
        self,
        request: HTTPConnection,
        target: str | None,
        origin: str,
        automatic: bool,
        account_proxy: str = "",
    ) -> dict:
        plan = self.resolve(request)
        if plan.error:
            raise HTTPException(503, plan.error)
        if target is not None:
            if not target:
                raise HTTPException(400, "请选择要更新的账号。")
            if not any(row["id"] == target for row in await self.accounts.list()):
                raise HTTPException(404, "账号已移除，请重新选择。")
            account_proxy = await self.accounts.exit_of(target)
        else:
            account_proxy = _proxy_input(account_proxy)
        proxy = None if self.accounts.mock else login_proxy(self.accounts.proxy, account_proxy)
        if self.active:
            previous = self.active
            if previous.phase not in ("failed", "cancelled") and previous.remaining:
                raise HTTPException(409, "已有登录窗口，请先完成或取消上一次登录。")
            if previous.phase == "saving":
                raise HTTPException(409, "登录正在保存。")
            if previous.task and not previous.task.done():
                raise HTTPException(409, "上一个窗口正在关闭，请稍后再试。")
        attempt = _Attempt(
            target,
            target or uuid4().hex,
            origin,
            automatic and not self.accounts.mock,
            launch_mode=plan.launch,
            transport=plan.transport,
            driver_url=plan.driver_url,
            vnc_target=plan.vnc_target,
            vnc_password=plan.vnc_password,
            display=plan.display(),
            account_proxy=account_proxy,
        )
        self.active = attempt
        attempt.task = asyncio.create_task(self._run(attempt, proxy), name="muse-browser-login")
        return {"ticket": attempt.ticket, **attempt.view()}

    def lookup(self, request: Request) -> _Attempt:
        attempt = self.active
        ticket = request.headers.get("x-muse-login", "")
        if (
            not attempt
            or attempt.origin != request.headers.get("origin")
            or not ticket.isascii()
            or not secrets.compare_digest(attempt.ticket, ticket)
        ):
            raise HTTPException(404, "未找到本次登录，请重新开始。")
        if not attempt.remaining and attempt.phase != "saving":
            attempt.stop()
            raise HTTPException(410, "登录已超时，请重新开始。")
        return attempt

    async def screen(self, socket: WebSocket) -> None:
        attempt = self.active
        origin = _effective_origin(socket)
        if (
            not attempt
            or attempt.transport not in ("vnc", "cdp")
            or self.resolve(socket).error
            or socket.headers.get("origin") != origin
            or attempt.origin != origin
            or attempt.phase != "waiting"
            or not attempt.remaining
        ):
            await socket.close(code=1008)
            return
        await attempt.display.connect(socket)

    async def _open_window(self, attempt: _Attempt, proxy: str | None) -> LoginWindow | None:
        if self.accounts.mock or not attempt.launch_mode:
            return None
        window = LoginWindow(attempt.launch_mode, proxy)
        if attempt.driver_url != DEFAULT_DRIVER_URL:
            window.driver_url = attempt.driver_url
        await asyncio.to_thread(window.open)
        return window

    def _attach_display(self, attempt: _Attempt, window: LoginWindow | None) -> None:
        if attempt.transport != "cdp":
            return
        ws_url = getattr(window, "cdp_ws_url", "")
        if not isinstance(ws_url, str) or not ws_url:
            attempt.stop("无法启动内置浏览器登录画面，请重试。")
            return
        try:
            attempt.display.set_target(ws_url, bool(getattr(window, "cdp_is_browser_target", False)))
        except HTTPException as exc:
            attempt.stop(exc.detail)

    async def _run(self, attempt: _Attempt, proxy: str | None) -> None:
        window: LoginWindow | None = None
        try:
            window = await self._open_window(attempt, proxy)
            if attempt.phase != "opening":
                return
            self._attach_display(attempt, window)
            if attempt.phase != "opening":
                return
            attempt.phase = "waiting"
            while attempt.remaining and attempt.phase in ("waiting", "checking"):
                explicit = attempt.phase == "checking"
                if explicit or attempt.automatic:
                    current = await self._account_proxy(attempt)
                    if current != attempt.account_proxy or (
                        window and login_proxy(self.accounts.proxy, current) != proxy
                    ):
                        raise HTTPException(409, "代理配置已变化，请重新登录。")
                    credential = (
                        await asyncio.to_thread(window.authorize)
                        if window
                        else "mock-" + attempt.profile_id
                    )
                    if attempt.phase not in ("checking", "waiting") or not attempt.remaining:
                        return
                    if not credential and explicit:
                        attempt.phase = "waiting"
                        attempt.error = "请在登录窗口完成登录，回到 Muse 后再核对。"
                    if credential:
                        attempt.phase = "checking"
                        attempt.error = ""
                        attempt.display.stop()
                        # Release the temporary login desktop before opening an SDK
                        # connection. A slow VM should not keep a signed-in window open.
                        if window:
                            await asyncio.to_thread(window.close)
                            window = None
                            if attempt.phase != "checking" or not attempt.remaining:
                                return
                        status = await self.accounts.preview_login(
                            attempt.target,
                            attempt.profile_id,
                            credential,
                            proxy=attempt.account_proxy,
                        )
                        if attempt.phase != "checking" or not attempt.remaining:
                            return
                        attempt.identity, attempt.vm_id = status.identity, status.vm_id
                        attempt.credential = credential
                        del credential
                        attempt.wake.clear()
                        attempt.phase = "ready"
                        break
                try:
                    interval = CHECK_INTERVAL if attempt.automatic else 2
                    async with asyncio.timeout(min(attempt.remaining, interval)):
                        await attempt.wake.wait()
                    attempt.wake.clear()
                except TimeoutError:
                    if (
                        window
                        and not attempt.automatic
                        and not await asyncio.to_thread(window.is_open)
                    ):
                        attempt.stop("登录窗口已关闭，请重新开始。")
                        return
        except HTTPException as exc:
            attempt.stop(exc.detail)
        except MuseAuthError:
            attempt.stop("Muse 登录未通过验证，请重新登录。")
        except MuseError:
            attempt.stop("暂时无法连接 Muse，请检查网络后重试。")
        except Exception:
            # Driver exceptions may contain login URLs, user data or transport details.
            if attempt.phase != "cancelled":
                attempt.stop("登录窗口已关闭或暂时无法打开，请重试。")
        finally:
            attempt.display.stop()
            if window:
                await asyncio.to_thread(window.close)
        if attempt.phase == "ready":
            try:
                await asyncio.wait_for(attempt.wake.wait(), attempt.remaining)
            except TimeoutError:
                if attempt.phase == "ready":
                    attempt.stop()

    async def confirm(self, attempt: _Attempt, label: str) -> dict:
        if not attempt.remaining:
            raise HTTPException(410, "登录已超时，请重新开始。")
        if attempt.phase != "ready" or not attempt.credential:
            raise HTTPException(409, "请先核对本次登录的账号。")
        label = _label(label)
        attempt.phase = "saving"
        cookie, attempt.credential = attempt.credential, ""
        try:
            if attempt.target == PRIMARY:
                status = await self.accounts.update_service(cookie, attempt.vm_id)
                if not status.authenticated:
                    raise MuseAuthError("未通过验证。")
                ctx = self.accounts.service
                ctx.watcher.wake()
                await ctx.store.record_activity(
                    level="success", kind="auth", title="Muse 登录已更新", channel="web"
                )
                key = PRIMARY
            else:
                body = {"cookie": cookie}
                if attempt.target is None:
                    body["label"] = label
                    body["proxy"] = attempt.account_proxy
                key = await self.accounts.save(
                    body, attempt.target, new_id=attempt.profile_id, verified_vm=attempt.vm_id
                )
            return {"id": key, "accounts": await self.accounts.list()}
        finally:
            attempt.stop()

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/browser-login")

        @router.get("")
        async def options(request: Request, response: Response) -> dict:
            response.headers["Cache-Control"] = "no-store"
            plan = self.resolve(request)
            return {"mode": plan.public if not plan.error else "off", "error": plan.error}

        @router.post("/{action}")
        async def operate(action: str, request: Request, response: Response) -> dict:
            response.headers["Cache-Control"] = "no-store"
            if request.headers.get("origin") != _effective_origin(request):
                raise HTTPException(403, "请从当前控制台发起登录。")
            plan = self.resolve(request)
            if plan.error:
                raise HTTPException(503, plan.error)
            if action == "start":
                try:
                    body = await request.json()
                    target = body["target"]
                    automatic = body.get("automatic", False)
                    account_proxy = body.get("proxy", "")
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise HTTPException(400, "请选择登录目标。") from None
                if (target is not None and not isinstance(target, str)) or type(
                    automatic
                ) is not bool:
                    raise HTTPException(400, "请选择登录目标。")
                return await self.start(
                    request, target, request.headers["origin"], automatic, account_proxy
                )
            attempt = self.lookup(request)
            if action == "status":
                return attempt.view()
            if action == "screen":
                if attempt.phase != "waiting":
                    raise HTTPException(409, "当前登录窗口已关闭。")
                grant = attempt.display.issue()
                if attempt.transport == "vnc":
                    result = {"grant": grant, "transport": "vnc"}
                    if attempt.vnc_password:
                        result["vnc_password"] = attempt.vnc_password
                    return result
                if attempt.transport == "cdp":
                    return {
                        "grant": grant,
                        "transport": "cdp",
                        "width": SCREEN_WIDTH,
                        "height": SCREEN_HEIGHT,
                    }
                raise HTTPException(404, "登录操作不存在。")
            if action == "verify":
                if attempt.phase != "waiting":
                    raise HTTPException(409, "请等待登录窗口就绪。")
                attempt.error = ""
                attempt.phase = "checking"
                attempt.wake.set()
                return attempt.view()
            if action == "confirm":
                try:
                    body = await request.json()
                except ValueError:
                    raise HTTPException(400, "请检查账号备注。") from None
                if not isinstance(body, dict):
                    raise HTTPException(400, "请检查账号备注。")
                return await self.confirm(attempt, body.get("label", ""))
            if action == "cancel":
                if attempt.phase == "saving":
                    raise HTTPException(409, "登录正在保存。")
                attempt.stop()
                if attempt.task:
                    await asyncio.wait([attempt.task], timeout=1)
                return {"ok": True}
            raise HTTPException(404, "登录操作不存在。")

        return router
