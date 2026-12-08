"""MuseConnect runtime assembly and command line."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Any, cast
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI

from muse_connect import __version__
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.push import PushConfigManager
from muse_connect.core.router import MessageRouter
from muse_connect.models import GatewayStatus, MuseMessage, PollEventsResult, utc_now
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError
from muse_connect.proxy import (
    ProxyManager,
    ProxyRequiredError,
    ProxyValidationError,
    mask_proxy_url,
    validate_proxy_url,
)
from muse_connect.store import StateStore
from muse_connect.web.app import AppContext, create_app


def _build_gateway(settings: Settings, *, proxy_manager: ProxyManager) -> MuseClient:
    if settings.muse_connect_mock:
        from muse_connect.muse.mock import MockMuseGateway

        return MockMuseGateway(settings)
    from muse_connect.muse.gateway import MuseGateway

    return MuseGateway(settings, proxy_manager=proxy_manager)


class _WatcherGateway:
    """Coordinate watcher reads with the router's in-flight Muse turns."""

    def __init__(self, router: MessageRouter) -> None:
        self.router = router

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return (await self.poll_session_events(None, after_seq, include_quoted=False)).messages

    async def poll_session_events(
        self, session_id: str | None, after_seq: int, *, include_quoted: bool = True
    ) -> PollEventsResult:
        return await self.router.poll_session_for_watcher(
            session_id, after_seq, include_quoted=include_quoted
        )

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

    started_at = utc_now()
    # Mock sessions and sequences start over on each run, so their bindings and
    # watcher cursor must start over with them and stay out of the live database.
    store = StateStore(Path(":memory:") if settings.muse_connect_mock else settings.db_path)
    proxy_manager = ProxyManager(settings)
    push_manager = PushConfigManager(settings)
    muse = _build_gateway(settings, proxy_manager=proxy_manager)
    stt = STTClient(settings, proxy_manager=proxy_manager)
    tts = TTSClient(settings, proxy_manager=proxy_manager)
    channels = ChannelRegistry()
    onebot = None
    if settings.onebot_enabled:
        from muse_connect.channels.onebot_v11 import OneBotV11Adapter

        onebot = OneBotV11Adapter(settings, proxy_manager=proxy_manager)
        channels.register(onebot)
        if settings.onebot_mode == "forward":
            proxy_manager.add_change_listener(onebot.reload_proxy)
    if settings.telegram_enabled:
        from muse_connect.channels.telegram import TelegramAdapter

        telegram = TelegramAdapter(settings, proxy_manager=proxy_manager)
        channels.register(telegram)
        if (reload_telegram := getattr(telegram, "reload_proxy", None)) is not None:
            proxy_manager.add_change_listener(reload_telegram)
    if (reload_muse := getattr(muse, "reload_proxy", None)) is not None:
        proxy_manager.add_change_listener(reload_muse)

    router = MessageRouter(
        settings,
        muse,
        store,
        channels,
        stt=stt,
        tts=tts,
        proxy_manager=proxy_manager,
        started_at=started_at,
        push_manager=push_manager,
    )
    watcher = MuseWatcher(
        cast(MuseClient, _WatcherGateway(router)),
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
        poll_interval=settings.muse_watch_interval_sec,
        should_include_quoted=lambda: push_manager.config.forward_mode == "all_unhandled",
        should_watch_bound_sessions=lambda: push_manager.config.watch_bound_sessions,
        on_bound_session_message=router.handle_bound_session_message,
        is_push_enabled=lambda: push_manager.config.enabled,
    )
    for adapter in channels.all():
        adapter.set_inbound_handler(router.handle_inbound)
        if hasattr(router, "handle_reaction"):
            adapter.set_reaction_handler(router.handle_reaction)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        settings.ensure_dirs()
        async with AsyncExitStack() as stack:
            stack.push_async_callback(store.close)
            await store.initialize()
            await proxy_manager.load_from_store(store)
            await push_manager.load_from_store(store)
            stack.push_async_callback(muse.close)
            await muse.connect()
            for adapter in channels.all():
                stack.push_async_callback(adapter.stop)
                await adapter.start()
            stack.push_async_callback(watcher.stop)
            await watcher.start()
            yield

    return create_app(
        AppContext(
            settings, store, muse, channels, router, watcher, stt, tts, onebot,
            proxy_manager=proxy_manager,
            started_at=started_at,
            push_manager=push_manager,
        ),
        lifespan,
    )


async def _load_proxy_policy(settings: Settings) -> ProxyManager:
    proxy_manager = ProxyManager(settings)
    if not settings.muse_connect_mock and settings.db_path.is_file():
        store = StateStore(settings.db_path)
        try:
            await store.initialize(read_only=True)
            await proxy_manager.load_from_store(store)
        finally:
            await store.close()
    return proxy_manager


async def _check_gateway(settings: Settings, *, cookie: str | None = None) -> GatewayStatus:
    proxy_manager = await _load_proxy_policy(settings)
    muse = _build_gateway(settings, proxy_manager=proxy_manager)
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

    def check_proxy_url(name: str, url: str, *, required: bool = False) -> None:
        try:
            valid = validate_proxy_url(url)
        except ProxyValidationError as exc:
            check(False, name, str(exc))
        else:
            check(bool(valid) or not required, name, mask_proxy_url(valid) or "未配置")

    try:
        proxy_manager = asyncio.run(_load_proxy_policy(settings))
    except (OSError, SQLiteError):
        check(False, "代理策略", "读取已保存的代理设置失败，请检查 SQLite 数据库。")
    else:
        view = proxy_manager.to_view()
        mode = "仅走代理" if view.proxy_only else ("已启用" if view.enabled else "直连")
        source = "运行时" if view.source == "runtime" else "环境变量"
        check(
            view.enabled or not view.proxy_only,
            "代理策略",
            f"{mode} · 总开关{'启用' if view.enabled else '关闭'} · {source}",
        )
        check_proxy_url("全局代理", proxy_manager.config.default_proxy)
        for scope, rule in proxy_manager.config.services.items():
            if rule.mode == "custom":
                check_proxy_url(f"{scope} 自定义代理", rule.url, required=True)
        active = {"muse", "tts"}
        if settings.telegram_enabled:
            active.add("telegram")
        if settings.stt_api_base_url.strip() and settings.stt_api_key.strip():
            active.add("stt")
        if settings.onebot_enabled:
            active.add("onebot_media")
        for scope, route in view.services.items():
            if view.proxy_only and route.effective_action == "blocked":
                check(False, f"{scope} 代理路由", route.note, required=scope in active)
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
    acp_stdio = subcommands.add_parser("acp", help="通过 stdio 启动 ACP v1 智能体")
    acp_stdio.add_argument("--token", help="覆盖 ACP_REMOTE_TOKEN（远程桥接的 ADMIN_TOKEN）")
    codeg = subcommands.add_parser("print-codeg-config", help="生成 Codeg 自定义智能体配置")
    zed = subcommands.add_parser("print-zed-config", help="生成 Zed agent_servers 配置")
    for command in (acp_stdio, codeg, zed):
        command.add_argument("--mock", action="store_true", help="使用本地模拟 Muse 网关")
        command.add_argument("--remote", metavar="URL", help="连接 MuseConnect HTTP(S) 桥接")
        command.add_argument("--mode", choices=("local_coding", "cloud_muse"))
        command.add_argument("--approval", choices=("ask", "read_only", "auto"))
    cleanup = subcommands.add_parser("acp-cleanup", help="清理已登记的 ACP 侧边线程")
    cleanup.add_argument("--dry-run", action="store_true", help="只统计，保留线程")
    cleanup.add_argument("--all", action="store_true", help="包括已保存会话关联的 ACP 线程")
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
    if args.command in {"acp", "print-codeg-config", "print-zed-config", "acp-cleanup"}:
        from muse_connect.acp.server import (
            build_codeg_config,
            build_zed_config,
            cleanup_acp_threads,
            run_acp_stdio,
        )

        try:
            if args.command == "acp":
                return asyncio.run(run_acp_stdio(
                    settings,
                    remote_url=args.remote if args.remote is not None else settings.acp_remote_url,
                    remote_token=args.token if args.token is not None else settings.acp_remote_token,
                    mock=args.mock, mode=args.mode, approval=args.approval,
                ))
            if args.command == "acp-cleanup":
                count = asyncio.run(cleanup_acp_threads(
                    settings, dry_run=args.dry_run, all_threads=args.all,
                ))
                label = "符合清理条件的 ACP 线程" if args.dry_run else "已清理 ACP 线程"
                print(f"{label}：{count}")
                return 0
            build_config = build_codeg_config if args.command == "print-codeg-config" else build_zed_config
            print(json.dumps(
                build_config(
                    remote_url=args.remote, mock=args.mock, mode=args.mode or settings.acp_default_mode,
                    approval=args.approval or settings.acp_approval_mode,
                ),
                ensure_ascii=True, indent=2,
            ))
            return 0
        except (ValueError, ProxyRequiredError, ProxyValidationError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except (OSError, SQLiteError, MuseError):
            print("ACP 操作失败，请检查数据目录、Muse 认证与代理配置。", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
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
    except MuseError as exc:
        detail = (
            str(exc.__cause__)
            if isinstance(exc.__cause__, ProxyRequiredError)
            else "Muse 网关请求失败，请检查网络或代理设置。"
        )
        print(detail, file=sys.stderr)
        return 1
    except (OSError, SQLiteError):
        print("读取已保存的代理设置失败，请检查 SQLite 数据库。", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 130


if __name__ == "__main__":
    raise SystemExit(cli())
