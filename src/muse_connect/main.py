"""MuseConnect runtime assembly and command line."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI

from muse_connect import __version__
from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.diagnostics import failure_fields
from muse_connect.core.push import PushConfigManager
from muse_connect.core.router import MessageRouter
from muse_connect.core.settings_manager import RuntimeSettingsManager
from muse_connect.core.updater import OnlineUpdateManager, UpdateChecker
from muse_connect.models import (
    IM_CHANNELS,
    ChannelType,
    GatewayStatus,
    utc_now,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError
from muse_connect.muse.watcher import WatcherGateway as _WatcherGateway
from muse_connect.proxy import (
    ProxyChangeCallback,
    ProxyConfig,
    ProxyManager,
    ProxyRequiredError,
    ProxyValidationError,
    mask_proxy_url,
    validate_proxy_url,
)
from muse_connect.store import StateStore
from muse_connect.web.accounts import apply_service_exit
from muse_connect.web.app import AppContext, create_app

if TYPE_CHECKING:
    from muse_connect.channels.onebot_v11 import OneBotV11Adapter
    from muse_connect.muse.watcher import MuseWatcher

_LOG = logging.getLogger(__name__)


def _build_gateway(settings: Settings, *, proxy_manager: ProxyManager) -> MuseClient:
    if settings.muse_connect_mock:
        from muse_connect.muse.mock import MockMuseGateway

        return MockMuseGateway(settings)
    from muse_connect.muse.gateway import MuseGateway

    return MuseGateway(settings, proxy_manager=proxy_manager)


class ChannelLifecycleManager:
    """Own the live IM adapters and their proxy subscriptions."""

    def __init__(
        self,
        settings: Settings,
        channels: ChannelRegistry,
        router: MessageRouter,
        proxy_manager: ProxyManager,
        watcher: MuseWatcher | None = None,
        *,
        context: AppContext | None = None,
    ) -> None:
        self.settings = settings
        self.channels = channels
        self.router = router
        self.proxy_manager = proxy_manager
        self.watcher = watcher
        self._context = context
        self._lock = asyncio.Lock()
        self._proxy_listeners: dict[ChannelType, ProxyChangeCallback] = {}
        self._prepared: set[ChannelType] = set()
        self._managed: dict[ChannelType, ChannelAdapter] = {}

    def _is_enabled(self, channel_type: ChannelType) -> bool:
        return {
            ChannelType.QQ: self.settings.onebot_enabled,
            ChannelType.QQ_BOT: self.settings.qq_bot_enabled,
            ChannelType.TELEGRAM: self.settings.telegram_enabled,
            ChannelType.FEISHU: self.settings.feishu_enabled,
            ChannelType.DINGTALK: self.settings.dingtalk_enabled,
            ChannelType.DISCORD: self.settings.discord_enabled,
            ChannelType.WECOM: self.settings.wecom_enabled,
            ChannelType.SLACK: self.settings.slack_enabled,
            ChannelType.MATRIX: self.settings.matrix_enabled,
            ChannelType.WHATSAPP: self.settings.whatsapp_enabled,
            ChannelType.LINE: self.settings.line_enabled,
        }.get(channel_type, False)

    def _build_adapter(self, channel_type: ChannelType) -> ChannelAdapter:
        match channel_type:
            case ChannelType.QQ:
                from muse_connect.channels.onebot_v11 import OneBotV11Adapter

                return OneBotV11Adapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.QQ_BOT:
                from muse_connect.channels.qq_bot import QQBotAdapter

                return QQBotAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.TELEGRAM:
                from muse_connect.channels.telegram import TelegramAdapter

                return TelegramAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.FEISHU:
                from muse_connect.channels.feishu import FeishuAdapter

                return FeishuAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.DINGTALK:
                from muse_connect.channels.dingtalk import DingTalkAdapter

                return DingTalkAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.DISCORD:
                from muse_connect.channels.discord import DiscordAdapter

                return DiscordAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.WECOM:
                from muse_connect.channels.wecom import WeComAdapter

                return WeComAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.SLACK:
                from muse_connect.channels.slack import SlackAdapter

                return SlackAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.MATRIX:
                from muse_connect.channels.matrix import MatrixAdapter

                return MatrixAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.WHATSAPP:
                from muse_connect.channels.whatsapp import WhatsAppAdapter

                return WhatsAppAdapter(self.settings, proxy_manager=self.proxy_manager)
            case ChannelType.LINE:
                from muse_connect.channels.line import LineAdapter

                return LineAdapter(self.settings, proxy_manager=self.proxy_manager)
        raise ValueError(f"Unsupported IM channel: {channel_type}")

    def _register_adapter(self, channel_type: ChannelType) -> ChannelAdapter:
        adapter = self._build_adapter(channel_type)
        adapter.set_inbound_handler(self.router.handle_inbound)
        if (handle_reaction := getattr(self.router, "handle_reaction", None)) is not None:
            adapter.set_reaction_handler(handle_reaction)
        self.channels.register(adapter)
        self._managed[channel_type] = adapter
        if channel_type == ChannelType.QQ and self._context is not None:
            self._context.onebot_adapter = cast("OneBotV11Adapter", adapter)
        return adapter

    def prepare_legacy_channels(self) -> None:
        # Preserve assembly-time access to the original channels. Boot creates
        # the live adapters after loading persisted settings and proxy policy.
        for channel_type in (ChannelType.QQ, ChannelType.TELEGRAM):
            if self._is_enabled(channel_type):
                self._register_adapter(channel_type)
                self._prepared.add(channel_type)

    def _unregister_adapter(self, channel_type: ChannelType) -> ChannelAdapter | None:
        callback = self._proxy_listeners.pop(channel_type, None)
        if callback is not None:
            self.proxy_manager.remove_change_listener(callback)
        self._prepared.discard(channel_type)
        self._managed.pop(channel_type, None)
        adapter = self.channels.unregister(channel_type)
        if channel_type == ChannelType.QQ and self._context is not None:
            self._context.onebot_adapter = None
        return adapter

    async def _stop_channel(self, channel_type: ChannelType) -> None:
        adapter = self._unregister_adapter(channel_type)
        if adapter is not None:
            await adapter.stop()

    async def sync_channel(self, channel_type: ChannelType, *, start_now: bool = True) -> None:
        async with self._lock:
            existing = self.channels.get(channel_type)
            if not self._is_enabled(channel_type):
                if existing is not None and self._managed.get(channel_type) is existing:
                    await self._stop_channel(channel_type)
                return
            await self._stop_channel(channel_type)

            adapter = self._register_adapter(channel_type)
            reload_proxy = getattr(adapter, "reload_proxy", None)
            if reload_proxy is not None and (
                channel_type != ChannelType.QQ or self.settings.onebot_mode == "forward"
            ):

                async def reload_active(config: ProxyConfig) -> None:
                    async with self._lock:
                        # A proxy update may already have taken a snapshot of its listeners.
                        if self._proxy_listeners.get(channel_type) is reload_active:
                            await reload_proxy(config)

                self._proxy_listeners[channel_type] = reload_active
                self.proxy_manager.add_change_listener(reload_active)

            if start_now:
                try:
                    await adapter.start()
                except (Exception, asyncio.CancelledError) as exc:
                    await self._stop_channel(channel_type)
                    if self._context is not None and not isinstance(exc, asyncio.CancelledError):
                        await self._context.store.record_activity(
                            kind="channel",
                            level="error",
                            title="渠道启动失败",
                            channel=channel_type.value,
                            metadata={"code": "CHANNEL_START_FAILED", **failure_fields(exc)},
                        )
                    raise

    async def sync_all(self, *, start_now: bool = True) -> None:
        async with self._lock:
            for channel_type in tuple(self._prepared):
                self._unregister_adapter(channel_type)
        for channel_type in IM_CHANNELS:
            await self.sync_channel(channel_type, start_now=start_now)

    async def stop_all(self) -> None:
        async with self._lock, AsyncExitStack() as stack:
            for adapter in self.channels.all():
                if adapter.channel_type in IM_CHANNELS:
                    stack.push_async_callback(self._stop_channel, adapter.channel_type)

    async def on_settings_changed(self, changed_sections: set[str]) -> None:
        if "muse" in changed_sections and self.watcher is not None:
            self.watcher.poll_interval = max(0.5, self.settings.muse_watch_interval_sec)
            self.watcher.wake()
        for channel_type in IM_CHANNELS:
            if channel_type.value in changed_sections:
                try:
                    await self.sync_channel(channel_type, start_now=True)
                except Exception as exc:
                    _LOG.warning("Could not reload %s adapter (%s)", channel_type, type(exc).__name__)


def _iso_utc(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class _UtcTextFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return _iso_utc(record.created)


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "timestamp": _iso_utc(record.created),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def apply_logging_settings(settings: Settings) -> None:
    level = settings.muse_connect_log_level.upper()
    formatter = (
        _JsonLogFormatter()
        if settings.muse_log_format == "json"
        else _UtcTextFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        logging.basicConfig(level=level, handlers=[handler])
    else:
        root.setLevel(level)
        for handler in root.handlers:
            if isinstance(handler.formatter, (_UtcTextFormatter, _JsonLogFormatter)):
                handler.setFormatter(formatter)


def _configure_logging(settings: Settings) -> None:
    apply_logging_settings(settings)
    # Request URLs can contain a Telegram Bot token or a browser media/SSE token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn_error = logging.getLogger("uvicorn.error")
    if not any(isinstance(item, _WebSocketLogFilter) for item in uvicorn_error.filters):
        uvicorn_error.addFilter(_WebSocketLogFilter())


class _WebSocketLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # WebSockets debug frames include single-use login grants and screen data.
        if record.levelno <= logging.DEBUG and record.msg in ("< %s", "> %s"):
            return False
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
    settings_manager = RuntimeSettingsManager(settings)
    update_checker = UpdateChecker(settings, proxy_manager)
    update_manager = OnlineUpdateManager(settings, proxy_manager, checker=update_checker)
    muse = _build_gateway(settings, proxy_manager=proxy_manager)
    stt = STTClient(settings, proxy_manager=proxy_manager)
    tts = TTSClient(settings, proxy_manager=proxy_manager)
    channels = ChannelRegistry()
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
        settings_manager=settings_manager,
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
        followup_cursors=getattr(muse, "followup_cursors", None),
        on_followup=router.deliver_followup,
        is_push_enabled=lambda: push_manager.config.enabled,
        is_yolo_enabled=lambda: settings.muse_yolo_mode,
    )
    router.wake_watcher = getattr(watcher, "wake", None)
    router.approval_monitor = getattr(watcher, "approvals", None)
    context = AppContext(
        settings,
        store,
        muse,
        channels,
        router,
        watcher,
        stt,
        tts,
        proxy_manager=proxy_manager,
        started_at=started_at,
        push_manager=push_manager,
        settings_manager=settings_manager,
        update_checker=update_checker,
        update_manager=update_manager,
    )
    channel_manager = ChannelLifecycleManager(
        settings, channels, router, proxy_manager, watcher, context=context
    )
    channel_manager.prepare_legacy_channels()
    settings_listener_registered = False

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal settings_listener_registered
        settings.ensure_dirs()
        async with AsyncExitStack() as stack:
            stack.push_async_callback(store.close)
            await store.initialize()
            await settings_manager.load_from_store(store)
            apply_logging_settings(settings)
            await proxy_manager.load_from_store(store)
            await push_manager.load_from_store(store)
            stack.push_async_callback(muse.close)
            await apply_service_exit(muse, settings, store)
            await muse.connect()
            stack.push_async_callback(_app.state.accounts.close)
            await _app.state.accounts.initialize()
            stack.push_async_callback(channel_manager.stop_all)
            await channel_manager.sync_all(start_now=True)
            await _app.state.accounts.sync_watchers()
            if not settings_listener_registered:
                settings_manager.add_change_listener(channel_manager.on_settings_changed)
                settings_listener_registered = True
            stack.push_async_callback(watcher.stop)
            watcher.poll_interval = max(0.5, settings.muse_watch_interval_sec)
            await watcher.start()
            yield

    return create_app(context, lifespan)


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


async def _load_service_exit(settings: Settings, muse: MuseClient) -> None:
    if not settings.muse_connect_mock and settings.db_path.is_file():
        store = StateStore(settings.db_path)
        try:
            await store.initialize(read_only=True)
            await apply_service_exit(muse, settings, store)
        finally:
            await store.close()


async def _check_gateway(settings: Settings, *, cookie: str | None = None) -> GatewayStatus:
    proxy_manager = await _load_proxy_policy(settings)
    muse = _build_gateway(settings, proxy_manager=proxy_manager)
    await _load_service_exit(settings, muse)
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
            f"{mode}，总开关{'启用' if view.enabled else '关闭'}，{source}",
        )
        check_proxy_url("全局代理", proxy_manager.config.default_proxy)
        for scope, rule in proxy_manager.config.services.items():
            if rule.mode == "custom":
                check_proxy_url(f"{scope} 自定义代理", rule.url, required=True)
        active = {"muse", "tts"}
        if settings.telegram_enabled:
            active.add("telegram")
        stt_base = settings.stt_api_base_url.strip()
        if stt_base and (
            settings.stt_api_key.strip() or urlsplit(stt_base).hostname != "api.openai.com"
        ):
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

    def channel_enabled(enabled: bool, name: str, ok: bool, missing: str) -> None:
        if enabled:
            check(ok, name, "已配置" if ok else missing)
        else:
            check(True, name, "已关闭")

    channel_enabled(
        settings.qq_bot_enabled,
        "官方 QQ Bot",
        bool(
            settings.qq_bot_app_id.strip()
            and settings.qq_bot_client_secret.strip()
            and settings.qq_bot_mode in {"websocket", "webhook"}
        ),
        "请配置 QQ_BOT_APP_ID、QQ_BOT_CLIENT_SECRET 并将 QQ_BOT_MODE 设为 websocket 或 webhook。",
    )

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

    channel_enabled(
        settings.feishu_enabled,
        "飞书",
        bool(settings.feishu_app_id.strip() and settings.feishu_app_secret.strip())
        and settings.feishu_mode in {"long_connection", "webhook"},
        "请配置 FEISHU_APP_ID、FEISHU_APP_SECRET 和 FEISHU_MODE。",
    )
    channel_enabled(
        settings.dingtalk_enabled,
        "钉钉",
        bool(settings.dingtalk_client_id.strip() and settings.dingtalk_client_secret.strip()),
        "请配置 DINGTALK_CLIENT_ID 和 DINGTALK_CLIENT_SECRET。",
    )
    channel_enabled(
        settings.discord_enabled,
        "Discord",
        bool(settings.discord_bot_token.strip()),
        "请设置 DISCORD_BOT_TOKEN。",
    )
    channel_enabled(
        settings.wecom_enabled,
        "企业微信",
        all(
            value.strip()
            for value in (
                settings.wecom_corp_id,
                settings.wecom_agent_id,
                settings.wecom_secret,
                settings.wecom_token,
                settings.wecom_encoding_aes_key,
            )
        ),
        "请配置 WECOM_CORP_ID、WECOM_AGENT_ID、WECOM_SECRET、WECOM_TOKEN 和 WECOM_ENCODING_AES_KEY。",
    )
    channel_enabled(
        settings.slack_enabled,
        "Slack",
        bool(settings.slack_bot_token.strip() and settings.slack_app_token.strip()),
        "请配置 SLACK_BOT_TOKEN 和 SLACK_APP_TOKEN。",
    )
    channel_enabled(
        settings.matrix_enabled,
        "Matrix",
        _url_configured(settings.matrix_homeserver, {"http", "https"})
        and bool(settings.matrix_access_token.strip()),
        "请检查 MATRIX_HOMESERVER 并配置 MATRIX_ACCESS_TOKEN。",
    )
    channel_enabled(
        settings.whatsapp_enabled,
        "WhatsApp",
        all(
            value.strip()
            for value in (
                settings.whatsapp_phone_number_id,
                settings.whatsapp_access_token,
                settings.whatsapp_verify_token,
                settings.whatsapp_app_secret,
            )
        ),
        "请配置 WHATSAPP_PHONE_NUMBER_ID、WHATSAPP_ACCESS_TOKEN、WHATSAPP_VERIFY_TOKEN 和 WHATSAPP_APP_SECRET。",
    )
    channel_enabled(
        settings.line_enabled,
        "LINE",
        bool(
            settings.line_channel_access_token.strip()
            and settings.line_channel_secret.strip()
        ),
        "请配置 LINE_CHANNEL_ACCESS_TOKEN 和 LINE_CHANNEL_SECRET。",
    )
    return int(errors > 0)


def _reexec_current_process() -> None:
    args = [sys.executable, "-m", "muse_connect", *sys.argv[1:]]
    _LOG.info("正在重启 MuseConnect 进程以加载新版本。")
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "posix":
        os.execv(sys.executable, args)
    subprocess.Popen(args, close_fds=True)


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
        _configure_logging(settings)
        app = build_runtime(settings)
        restart_requested = False

        def _request_restart() -> None:
            nonlocal restart_requested
            restart_requested = True
            sig = signal.SIGTERM if os.name == "posix" else signal.SIGINT
            signal.raise_signal(sig)

        update_manager = getattr(getattr(app, "state", None), "update_manager", None)
        if update_manager is not None:
            update_manager.set_restart_callback(_request_restart)

        uvicorn.run(
            app,
            host=settings.muse_connect_host,
            port=settings.muse_connect_port,
            log_level=log_level.lower(),
            log_config=None,
            access_log=False,
        )
        if restart_requested:
            _reexec_current_process()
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
