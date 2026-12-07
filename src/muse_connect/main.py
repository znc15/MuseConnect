"""MuseConnect runtime assembly and command line."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI

from muse_connect import __version__
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.models import GatewayStatus, MuseMessage
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError
from muse_connect.store import StateStore
from muse_connect.web.app import AppContext, create_app


def _build_gateway(settings: Settings) -> MuseClient:
    if settings.muse_connect_mock:
        from muse_connect.muse.mock import MockMuseGateway

        return MockMuseGateway(settings)
    from muse_connect.muse.gateway import MuseGateway

    return MuseGateway(settings)


class _WatcherGateway:
    """Use the same gateway, with Main Chat reads coordinated by the router."""

    def __init__(self, router: MessageRouter) -> None:
        self.router = router

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return await self.router.poll_main_for_watcher(after_seq)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.router.muse, name)


class _WebSocketLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn logs WS handshakes through uvicorn.error, even with HTTP access logs off.
        if (
            '"WebSocket %s"' in str(record.msg)
            and isinstance(record.args, tuple)
            and len(record.args) >= 2
        ):
            address, path, *rest = record.args
            record.args = (address, str(path).partition("?")[0], *rest)
        return True


def build_runtime(settings: Settings) -> FastAPI:
    from muse_connect.media.stt import STTClient
    from muse_connect.media.tts import TTSClient
    from muse_connect.muse.watcher import MuseWatcher

    # Mock sessions and sequences start over on each run, so their bindings and
    # watcher cursor must start over with them and stay out of the live database.
    store = StateStore(Path(":memory:") if settings.muse_connect_mock else settings.db_path)
    muse = _build_gateway(settings)
    stt = STTClient(settings)
    tts = TTSClient(settings)
    channels = ChannelRegistry()
    onebot = None
    if settings.onebot_enabled:
        from muse_connect.channels.onebot_v11 import OneBotV11Adapter

        onebot = OneBotV11Adapter(settings)
        channels.register(onebot)
    if settings.telegram_enabled:
        from muse_connect.channels.telegram import TelegramAdapter

        channels.register(TelegramAdapter(settings))

    router = MessageRouter(settings, muse, store, channels, stt=stt, tts=tts)
    watcher = MuseWatcher(
        cast(MuseClient, _WatcherGateway(router)),
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
        poll_interval=settings.muse_watch_interval_sec,
    )
    for adapter in channels.all():
        adapter.set_inbound_handler(router.handle_inbound)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        settings.ensure_dirs()
        async with AsyncExitStack() as stack:
            stack.push_async_callback(store.close)
            await store.initialize()
            stack.push_async_callback(muse.close)
            await muse.connect()
            for adapter in channels.all():
                stack.push_async_callback(adapter.stop)
                await adapter.start()
            stack.push_async_callback(watcher.stop)
            await watcher.start()
            yield

    return create_app(
        AppContext(settings, store, muse, channels, router, watcher, stt, tts, onebot), lifespan
    )


async def _check_gateway(settings: Settings, *, cookie: str | None = None) -> GatewayStatus:
    muse = _build_gateway(settings)
    try:
        if cookie is not None:
            return await muse.update_cookie(cookie)
        return await muse.connect()
    finally:
        await muse.close()


def _url_configured(value: str | None, schemes: set[str]) -> bool:
    if not value:
        return False
    try:
        url = urlsplit(value)
        port = url.port
        return url.scheme in schemes and bool(url.hostname) and port != 0
    except ValueError:
        return False


def _doctor(settings: Settings) -> int:
    errors = 0

    def check(ok: bool, name: str, note: str, *, required: bool = True) -> None:
        nonlocal errors
        errors += int(not ok and required)
        print(f"{'OK' if ok else ('FAIL' if required else 'WARN'):4} {name}：{note}")

    check(sys.version_info >= (3, 11), "Python", sys.version.split()[0])
    try:
        check(True, "muse-cli", version("muse-cli"))
    except PackageNotFoundError:
        check(False, "muse-cli", "请安装 MuseConnect 的 Python 依赖。")
    ffmpeg = shutil.which("ffmpeg")
    check(bool(ffmpeg), "ffmpeg", ffmpeg or "建议安装以转换语音格式。", required=False)

    cookie_on_disk = settings.cookies_file.is_file() and settings.cookies_file.stat().st_size > 0
    check(
        cookie_on_disk,
        "Cookie 文件",
        str(settings.cookies_file) if cookie_on_disk else "尚无已保存的 Cookie。",
        required=False,
    )
    has_cookie = bool(settings.muse_cookie.strip()) or cookie_on_disk
    if settings.muse_connect_mock:
        check(True, "Muse 认证配置", "当前为模拟模式。")
    else:
        check(
            has_cookie,
            "Muse 认证配置",
            "已配置 Cookie；用 status 检查有效性。"
            if has_cookie
            else "请运行 muse-connect login。",
        )

    proxy = settings.effective_proxy
    proxy_ok = proxy is None or _url_configured(proxy, {"http", "https", "socks5", "socks5h"})
    check(
        proxy_ok,
        "代理",
        "未配置" if proxy is None else ("已配置" if proxy_ok else "请检查代理 URL。"),
    )
    if settings.onebot_enabled:
        mode_ok = settings.onebot_mode in {"reverse", "forward"}
        if settings.onebot_mode == "forward":
            mode_ok = _url_configured(settings.onebot_forward_ws_url, {"ws", "wss"})
        check(
            mode_ok,
            "QQ",
            settings.onebot_mode if mode_ok else "请检查 ONEBOT_MODE 和 ONEBOT_FORWARD_WS_URL。",
        )
        check(
            bool(settings.qq_users or settings.qq_groups),
            "QQ 白名单",
            "请在 .env 中配置 QQ 用户或群。"
            if not (settings.qq_users or settings.qq_groups)
            else "已配置",
            required=False,
        )
    else:
        check(True, "QQ", "已关闭")
    if settings.telegram_enabled:
        check(
            bool(settings.telegram_bot_token.strip()),
            "Telegram",
            "已配置机器人 Token"
            if settings.telegram_bot_token.strip()
            else "请设置 TELEGRAM_BOT_TOKEN。",
        )
        check(
            bool(settings.telegram_users or settings.telegram_groups),
            "Telegram 白名单",
            "请在 .env 中配置 Telegram 用户或群。"
            if not (settings.telegram_users or settings.telegram_groups)
            else "已配置",
            required=False,
        )
    else:
        check(True, "Telegram", "已关闭")
    return int(errors > 0)


def cli() -> int:
    parser = argparse.ArgumentParser(
        prog="muse-connect", description="Muse.ai 的 QQ、Telegram 和 Web 控制台"
    )
    parser.add_argument("--version", action="version", version=__version__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    run = subcommands.add_parser("run", help="启动 MuseConnect")
    run.add_argument("--mock", action="store_true", help="使用模拟 Muse 网关")
    run.add_argument("--host", help="覆盖 MUSE_CONNECT_HOST")
    run.add_argument("--port", type=int, help="覆盖 MUSE_CONNECT_PORT")
    login = subcommands.add_parser("login", help="校验并保存 Muse Cookie")
    login.add_argument("cookie", nargs="?", help="省略以在终端中隐式输入 Cookie")
    subcommands.add_parser("status", help="检查 Muse 网关与 Cookie 状态")
    subcommands.add_parser("doctor", help="检查运行环境和配置")
    args = parser.parse_args()
    settings = Settings()

    if args.command == "run":
        overrides = {}
        if args.mock:
            overrides["muse_connect_mock"] = True
        if args.host is not None:
            overrides["muse_connect_host"] = args.host
        if args.port is not None:
            overrides["muse_connect_port"] = args.port
        settings = settings.model_copy(update=overrides)
        log_level = settings.muse_connect_log_level.upper()
        logging.basicConfig(level=log_level)
        # Request URLs can contain a Telegram Bot token or a browser media/SSE token.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("uvicorn.error").addFilter(_WebSocketLogFilter())
        uvicorn.run(
            build_runtime(settings),
            host=settings.muse_connect_host,
            port=settings.muse_connect_port,
            log_level=log_level.lower(),
            access_log=False,
        )
        return 0
    if args.command == "doctor":
        return _doctor(settings)
    try:
        if args.command == "login":
            cookie = (
                args.cookie
                if args.cookie is not None
                else getpass.getpass("Muse hatch_sess Cookie：")
            )
            if not cookie.strip():
                raise MuseAuthError("Empty Cookie")
            real_settings = settings.model_copy(update={"muse_connect_mock": False})
            status = asyncio.run(_check_gateway(real_settings, cookie=cookie))
            if not status.authenticated:
                raise MuseAuthError("Cookie validation failed")
            print(f"Muse Cookie 已验证并保存：{settings.cookies_file}")
            return 0
        status = asyncio.run(_check_gateway(settings))
        print(status.model_dump_json(indent=2))
        return int(not (status.connected and status.authenticated))
    except MuseAuthError:
        print("Muse Cookie 无效或已过期。请重新登录 muse.ai 并复制 hatch_sess。", file=sys.stderr)
        return 1
    except MuseError:
        print("Muse 网关请求失败，请检查网络或代理设置。", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 130


if __name__ == "__main__":
    raise SystemExit(cli())
