"""Interactive Muse sign-in in a fresh, application-owned browser."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from fastapi import HTTPException

from muse_connect.muse.gateway import _cookie_header, parse_cookie_input
from muse_connect.proxy import (
    ProxyManager,
    ProxyRequiredError,
    ProxyValidationError,
    proxy_has_auth,
)
from muse_connect.web.login_display import DEFAULT_DRIVER_URL

MUSE_SITE = "https://muse.ai/"
_NO_WINDOW_ROUTE = "此账号的代理带密码，登录窗口无法使用，当前也没有其他可用的线路，请改用「手动导入」。"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_SCREEN_WIDTH = 1024
_SCREEN_HEIGHT = 768
_CHROME_COMMANDS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
_EDGE_COMMANDS = ("microsoft-edge", "microsoft-edge-stable")


def _windows_chrome(root: str) -> bool:
    directory = os.getenv(root)
    return bool(
        directory and (Path(directory) / "Google/Chrome/Application/chrome.exe").is_file()
    )


def detect_local_browser() -> str:
    """Return ``"chrome"`` or ``"edge"`` for the browser installed on this host."""
    if sys.platform == "win32":
        if any(_windows_chrome(root) for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")):
            return "chrome"
        return "edge"
    if sys.platform == "darwin":
        chrome = Path("/Applications/Google Chrome.app").exists()
        edge = Path("/Applications/Microsoft Edge.app").exists()
        return "edge" if not chrome and edge else "chrome"
    chrome = any(shutil.which(name) for name in _CHROME_COMMANDS)
    edge = any(shutil.which(name) for name in _EDGE_COMMANDS)
    return "edge" if edge and not chrome else "chrome"


def has_gui_display() -> bool:
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


def _loopback_ws_url(raw: str) -> str:
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "ws"
        or parsed.hostname not in _LOOPBACK_HOSTS
        or port is None
        or not 1 <= port <= 65535
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return raw


def login_proxy(manager: ProxyManager, account_proxy: str = "") -> str | None:
    """Where the login window connects from.

    Chrome cannot authenticate to a proxy from its command line. An account exit with a
    password is therefore left out of the window, which follows the Muse rule instead; the
    exit still carries every connection made once the sign-in is done.
    """
    left_out = False
    try:
        proxy = manager.resolve_account(account_proxy, target_url=MUSE_SITE)
        if account_proxy.strip() and proxy_has_auth(proxy or ""):
            left_out = True
            proxy = manager.resolve("muse", target_url=MUSE_SITE)
    except (ProxyRequiredError, ProxyValidationError):
        raise HTTPException(
            409, _NO_WINDOW_ROUTE if left_out else "请先检查 Muse 代理配置。"
        ) from None
    if proxy:
        parts = urlsplit(proxy)
        if parts.username is not None or parts.password is not None:
            raise HTTPException(
                409, _NO_WINDOW_ROUTE if left_out else "请为 Muse 选择无需密码的代理，再重新登录。"
            )
        proxy = proxy.replace("socks5h://", "socks5://", 1)
    return proxy


class LoginWindow:
    """Use the stock browser UI, never a console-hosted password form or an existing profile."""

    def __init__(self, mode: str, proxy: str | None, *, driver_url: str | None = None):
        self.mode = mode
        self.proxy = proxy
        self.driver_url = driver_url or DEFAULT_DRIVER_URL
        self.driver: Any = None
        self.cdp_ws_url = ""
        self.cdp_is_browser_target = False

    @property
    def cdp(self) -> bool:
        return self.mode == "cdp" or self.mode.startswith("cdp:")

    @property
    def browser(self) -> str:
        if self.mode == "edge" or self.mode == "cdp:edge":
            return "edge"
        return detect_local_browser() if self.mode == "cdp" else "chrome"

    def open(self) -> None:
        from selenium import webdriver
        from selenium.webdriver.common.proxy import Proxy
        from selenium.webdriver.remote.client_config import ClientConfig

        # WebDriver's debug transport may include response bodies and login URLs.
        logging.getLogger("selenium.webdriver.remote.remote_connection").setLevel(logging.WARNING)
        edge = self.browser == "edge"
        options = webdriver.EdgeOptions() if edge else webdriver.ChromeOptions()
        options.page_load_strategy = "none"
        options.add_argument("--no-first-run")
        options.add_argument("--disable-sync")
        options.add_experimental_option(
            "prefs",
            {
                "credentials_enable_service": False,
                "profile.password_manager_enabled": False,
                "profile.default_content_setting_values.automatic_downloads": 2,
            },
        )
        if self.proxy:
            options.add_argument(f"--proxy-server={self.proxy}")
            options.add_argument("--proxy-bypass-list=<-loopback>")
            options.add_argument("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
        if self.cdp:
            options.add_argument("--headless=new")
            options.add_argument(f"--window-size={_SCREEN_WIDTH},{_SCREEN_HEIGHT}")
            # HiDPI scaling would shift every forwarded pointer coordinate.
            options.add_argument("--force-device-scale-factor=1")
            options.add_argument("--disable-gpu")
            if sys.platform.startswith("linux"):
                # Small /dev/shm breaks Chrome in containers even without root.
                options.add_argument("--disable-dev-shm-usage")
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    options.add_argument("--no-sandbox")
        if self.mode in ("docker", "embedded"):
            options.add_argument("--start-maximized")
            # Keep driver control traffic on the private Compose network.
            config = ClientConfig(
                remote_server_addr=self.driver_url,
                timeout=35,
                proxy=Proxy(raw={"proxyType": "direct"}),
            )
            self.driver = webdriver.Remote(
                command_executor=self.driver_url, options=options, client_config=config
            )
        else:
            path = shutil.which("msedgedriver" if edge else "chromedriver")
            if not path:
                from selenium.webdriver.common.selenium_manager import SeleniumManager

                args = [
                    "--browser",
                    "edge" if edge else "chrome",
                    "--avoid-browser-download",
                    "--avoid-stats",
                    "--timeout",
                    "35",
                ]
                if self.proxy:
                    if urlsplit(self.proxy).scheme not in ("http", "https"):
                        raise HTTPException(503, "使用 SOCKS 代理时请先将浏览器驱动加入 PATH。")
                    args.extend(["--proxy", self.proxy])
                try:
                    paths = SeleniumManager().binary_paths(args)
                except Exception:
                    raise HTTPException(
                        503, "获取浏览器驱动失败，请检查浏览器和网络后重试。"
                    ) from None
                path = paths["driver_path"]
                if not path or not paths["browser_path"]:
                    raise HTTPException(503, "未找到匹配的浏览器，请检查安装后重试。")
                options.binary_location = paths["browser_path"]
            options.ignore_local_proxy_environment_variables()
            service = webdriver.EdgeService if edge else webdriver.ChromeService
            launch = webdriver.Edge if edge else webdriver.Chrome
            self.driver = launch(options=options, service=service(executable_path=path))
        self.driver.get(MUSE_SITE)
        if self.cdp:
            self.cdp_ws_url, self.cdp_is_browser_target = self._discover_cdp()

    def _debugger_address(self) -> tuple[str, int]:
        capabilities = getattr(self.driver, "capabilities", None) or {}
        for key in ("goog:chromeOptions", "ms:edgeOptions"):
            value = capabilities.get(key)
            address = value.get("debuggerAddress") if isinstance(value, dict) else None
            if not isinstance(address, str) or not address:
                continue
            host, _, raw = address.rpartition(":")
            if host.startswith("[") and host.endswith("]"):
                host = host[1:-1]
            if host in _LOOPBACK_HOSTS and raw.isascii() and raw.isdigit():
                port = int(raw)
                if 1 <= port <= 65535:
                    return host, port
        raise HTTPException(503, "内置浏览器未提供调试端口，请重试。")

    def _discover_cdp(self) -> tuple[str, bool]:
        host, port = self._debugger_address()
        address = f"[{host}]" if ":" in host else host
        # The browser proxy must not be consulted for the loopback debugging port.
        opener = build_opener(ProxyHandler({}))
        version = self._probe(opener, f"http://{address}:{port}/json/version")
        browser = _loopback_ws_url(str(version.get("webSocketDebuggerUrl") or ""))
        if browser:
            return browser, True
        listing = self._probe(opener, f"http://{address}:{port}/json/list", list_only=True)
        pages = [
            item
            for item in listing
            if isinstance(item, dict)
            and item.get("type") == "page"
            and _loopback_ws_url(str(item.get("webSocketDebuggerUrl") or ""))
        ]
        pages.sort(key=lambda item: not str(item.get("url") or "").startswith(MUSE_SITE))
        if pages:
            return _loopback_ws_url(str(pages[0]["webSocketDebuggerUrl"])), False
        raise HTTPException(503, "无法连接内置浏览器的调试端口，请重试。")

    @staticmethod
    def _probe(opener: Any, url: str, *, list_only: bool = False) -> Any:
        try:
            with opener.open(url, timeout=5) as reply:
                raw = reply.read(65536)
        except Exception:
            if list_only:
                return []
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return [] if list_only else {}
        if list_only:
            return data if isinstance(data, list) else []
        return data if isinstance(data, dict) else {}

    def is_open(self) -> bool:
        return bool(self.driver.window_handles)

    def authorize(self) -> str | None:
        try:
            return self._authorize()
        except Exception as exc:
            if type(exc).__name__ != "NoSuchWindowException":
                raise
        # An OAuth popup closed under us; fall back to the first remaining tab.
        with suppress(Exception):
            handles = self.driver.window_handles
            if not handles:
                return None
            self.driver.switch_to.window(handles[0])
            return self._authorize()
        return None

    def _authorize(self) -> str | None:
        # Only the new sign-in session requested by the administrator is eligible.
        url = urlsplit(self.driver.current_url)
        if url.scheme != "https" or url.netloc != "muse.ai":
            return None
        session = self.driver.get_cookie("hatch_sess")
        if not session or session.get("domain") not in ("muse.ai", ".muse.ai"):
            return None
        return _cookie_header(parse_cookie_input(json.dumps({"hatch_sess": session["value"]})))

    def close(self) -> None:
        if self.driver is not None:
            with suppress(Exception):
                self.driver.quit()
            self.driver = None
