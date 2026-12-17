"""Manage editable settings shared by the running application."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from muse_connect.config import Settings
from muse_connect.media.tts import (
    SUPPORTED_TTS_PROVIDERS,
    parse_tts_custom_body,
    parse_tts_custom_headers,
    validate_tts_url,
)
from muse_connect.models import IM_CHANNELS, VoiceMode
from muse_connect.store import StateStore
from muse_connect.web.login_display import parse_vnc_address, validate_driver_url

SETTINGS_KV_KEY = "system:runtime_settings"
SECRET_MASK = "••••••••"

_LOG = logging.getLogger(__name__)
_ALLOWLIST_FIELDS = ("admin_users", "allowed_users", "allowed_groups")


def _prefixed(prefix: str, *fields: str) -> dict[str, str]:
    return {field: f"{prefix}_{field}" for field in fields}


_SECTION_FIELDS = {
    "qq": _prefixed("onebot", "enabled", "mode", "forward_ws_url", "access_token")
    | _prefixed(
        "qq",
        "group_trigger_mode",
        "group_trigger_keywords",
        "group_context_messages",
        *_ALLOWLIST_FIELDS,
    ),
    "qq_bot": _prefixed(
        "qq_bot",
        "enabled",
        "mode",
        "sandbox",
        "app_id",
        "client_secret",
        "group_trigger_mode",
        "group_trigger_keywords",
        "group_context_messages",
        *_ALLOWLIST_FIELDS,
    ),
    "telegram": _prefixed(
        "telegram",
        "enabled",
        "bot_token",
        *_ALLOWLIST_FIELDS,
        "sync_commands",
        "reactions_enabled",
        "reaction_approvals",
        "parse_mode",
    ),
    "feishu": _prefixed(
        "feishu",
        "enabled",
        "mode",
        "domain",
        "app_id",
        "app_secret",
        "verification_token",
        "encrypt_key",
        *_ALLOWLIST_FIELDS,
    ),
    "dingtalk": _prefixed(
        "dingtalk", "enabled", "client_id", "client_secret", "robot_code", *_ALLOWLIST_FIELDS
    ),
    "discord": _prefixed("discord", "enabled", "bot_token", *_ALLOWLIST_FIELDS),
    "wecom": _prefixed(
        "wecom",
        "enabled",
        "corp_id",
        "agent_id",
        "secret",
        "token",
        "encoding_aes_key",
        *_ALLOWLIST_FIELDS,
    ),
    "slack": _prefixed("slack", "enabled", "bot_token", "app_token", *_ALLOWLIST_FIELDS),
    "matrix": _prefixed(
        "matrix",
        "enabled",
        "homeserver",
        "user_id",
        "access_token",
        "auto_join",
        *_ALLOWLIST_FIELDS,
    ),
    "whatsapp": _prefixed(
        "whatsapp",
        "enabled",
        "phone_number_id",
        "access_token",
        "verify_token",
        "app_secret",
        "api_version",
        *_ALLOWLIST_FIELDS,
    ),
    "line": _prefixed(
        "line",
        "enabled",
        "channel_access_token",
        "channel_secret",
        *_ALLOWLIST_FIELDS,
    ),
    "voice": {
        field: field
        for field in (
            "stt_api_base_url",
            "stt_api_key",
            "stt_model",
            "stt_language",
            "tts_provider",
            "tts_api_base_url",
            "tts_api_key",
            "tts_model",
            "tts_language",
            "tts_voice",
            "tts_rate",
            "tts_default_mode",
            "tts_cartesia_version",
            "tts_custom_headers",
            "tts_custom_body",
        )
    },
    "muse": _prefixed(
        "muse",
        "watch_interval_sec",
        "reply_timeout_sec",
        "reply_quiet_sec",
        "media_quiet_sec",
        "interject_enabled",
        "yolo_mode",
    ),
    "acp": _prefixed(
        "acp",
        "enabled",
        "default_mode",
        "approval_mode",
        "allow_outside_cwd",
        "project_instructions",
        "persist_sessions",
        "compact_threshold_chars",
        "warm_pool_size",
        "remote_url",
        "remote_token",
    ),
    "media": {
        "retention_hours": "media_retention_hours",
        "upload_max_file_bytes": "upload_max_file_bytes",
        "upload_max_files": "upload_max_files",
    },
    "logging": {
        "level": "muse_connect_log_level",
        "format": "muse_log_format",
    },
    "api": _prefixed(
        "api",
        "enabled",
        "keys",
        "default_mode",
        "tools_enabled",
        "max_prompt_chars",
        "side_idle_hours",
        "files_enabled",
        "file_max_bytes",
        "file_total_bytes",
        "file_ttl_hours",
        "conversations_enabled",
        "lock_timeout_sec",
        "tool_validation",
        "tool_repair_retries",
        "tool_repeat_limit",
        "tool_nudge",
        "rate_limit_per_min",
        "max_concurrency",
        "retry_max",
    ),
    "update": {
        "repo": "update_check_repo",
        "channel": "update_channel",
        "github_token": "update_github_token",
        "check_interval_hours": "update_check_interval_hours",
        "webhook_url": "update_webhook_url",
        "webhook_secret": "update_webhook_secret",
        "webhook_mode": "update_webhook_mode",
        "backup_keep": "update_backup_keep",
    },
    "browser": _prefixed(
        "browser", "login_mode", "allow_remote_http", "driver_url", "vnc_address", "vnc_password"
    ),
}
_FIELD_LABELS = {
    attr: f"{section}.{key}"
    for section, fields in _SECTION_FIELDS.items()
    for key, attr in fields.items()
}
_SECRET_FIELDS = {
    "onebot_access_token",
    "qq_bot_client_secret",
    "telegram_bot_token",
    "feishu_app_secret",
    "feishu_verification_token",
    "feishu_encrypt_key",
    "dingtalk_client_secret",
    "discord_bot_token",
    "wecom_secret",
    "wecom_token",
    "wecom_encoding_aes_key",
    "slack_bot_token",
    "slack_app_token",
    "matrix_access_token",
    "whatsapp_access_token",
    "whatsapp_verify_token",
    "whatsapp_app_secret",
    "line_channel_access_token",
    "line_channel_secret",
    "stt_api_key",
    "tts_api_key",
    "api_keys",
    "acp_remote_token",
    "update_github_token",
    "update_webhook_secret",
    "browser_vnc_password",
}
_CLEARABLE_SECRETS = {"update_github_token", "update_webhook_secret", "browser_vnc_password"}
_WEBHOOK_PATHS = {
    "qq_bot": "/webhooks/qq-bot",
    "feishu": "/webhooks/feishu",
    "wecom": "/webhooks/wecom",
    "whatsapp": "/webhooks/whatsapp",
    "line": "/webhooks/line",
}
_CHOICES = {
    "onebot_mode": ("reverse", "forward"),
    "qq_group_trigger_mode": ("mention_or_keyword", "all"),
    "qq_bot_mode": ("websocket", "webhook"),
    "qq_bot_group_trigger_mode": ("mention_or_keyword", "all"),
    "telegram_parse_mode": ("HTML", "PLAIN"),
    "feishu_mode": ("long_connection", "webhook"),
    "feishu_domain": ("feishu", "lark"),
    "tts_provider": SUPPORTED_TTS_PROVIDERS,
    "tts_default_mode": tuple(mode.value for mode in VoiceMode),
    "acp_default_mode": ("local_coding", "cloud_muse"),
    "acp_approval_mode": ("ask", "read_only", "auto"),
    "api_default_mode": ("side", "main", "ephemeral"),
    "update_channel": ("stable", "prerelease"),
    "update_webhook_mode": ("watchtower", "custom_post"),
    "browser_login_mode": ("auto", "cdp", "embedded", "chrome", "edge", "docker", "off"),
    "muse_connect_log_level": ("DEBUG", "INFO", "WARNING", "ERROR"),
    "muse_log_format": ("text", "json"),
}
_RANGES = {
    "muse_watch_interval_sec": (0.5, 60.0),
    "muse_reply_timeout_sec": (10.0, 900.0),
    "muse_reply_quiet_sec": (0.2, 30.0),
    "muse_media_quiet_sec": (1.0, 120.0),
    "qq_group_context_messages": (0, 50),
    "qq_bot_group_context_messages": (0, 50),
    "acp_compact_threshold_chars": (20000, 2000000),
    "acp_warm_pool_size": (0, 10),
    "api_max_prompt_chars": (4000, 2000000),
    "api_side_idle_hours": (0, 8760),
    "api_file_max_bytes": (1024, 33554432),
    "api_file_total_bytes": (1024, 536870912),
    "api_file_ttl_hours": (1, 720),
    "api_lock_timeout_sec": (1, 900),
    "api_tool_repair_retries": (0, 3),
    "api_tool_repeat_limit": (0, 20),
    "api_rate_limit_per_min": (0, 6000),
    "api_max_concurrency": (1, 64),
    "api_retry_max": (0, 5),
    "update_check_interval_hours": (0, 168),
    "update_backup_keep": (1, 30),
    "media_retention_hours": (0, 8760),
    "upload_max_file_bytes": (1048576, 536870912),
    "upload_max_files": (1, 50),
}
_ONEBOT_CONNECTION_FIELDS = {"onebot_enabled", "onebot_mode", "onebot_forward_ws_url"}
_REPO_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _validate_value(attr: str, value: Any) -> Any:
    label = _FIELD_LABELS[attr]
    expected = Settings.model_fields[attr].annotation
    if attr in _CHOICES:
        choices = _CHOICES[attr]
        candidate = value.upper() if attr == "muse_connect_log_level" and isinstance(value, str) else value
        if not isinstance(candidate, str) or candidate not in choices:
            raise ValueError(f"{label} 请选择：{'、'.join(choices)}。")
        return VoiceMode(candidate) if expected is VoiceMode else candidate
    if attr in _RANGES:
        minimum, maximum = _RANGES[attr]
        numeric_types = (float, int) if expected is float else (int,)
        if (
            isinstance(value, bool)
            or not isinstance(value, numeric_types)
            or not minimum <= value <= maximum
        ):
            kind = "数值" if expected is float else "整数"
            raise ValueError(f"{label} 须为 {minimum} 至 {maximum} 之间的{kind}。")
        return float(value) if expected is float else value
    if expected is bool and not isinstance(value, bool):
        raise ValueError(f"{label} 须为布尔值。")
    if expected is str and not isinstance(value, str):
        raise ValueError(f"{label} 须为字符串。")
    if attr == "update_check_repo" and not _REPO_PATTERN.fullmatch(value):
        raise ValueError("update.repo 须为 owner/repo 格式，仅使用字母、数字、点、下划线或连字符。")
    if attr == "update_webhook_url" and value:
        _validate_http_url(value, "update.webhook_url 须为有效的 http:// 或 https:// 地址。")
    if attr == "acp_remote_url" and value:
        _validate_http_url(value, "acp.remote_url 须为有效的 http:// 或 https:// 地址。")
    if attr == "matrix_homeserver" and value:
        _validate_http_url(value, "matrix.homeserver 须为有效的 http:// 或 https:// 地址。")
    if attr == "browser_driver_url" and value:
        _validate_driver_url(value)
    if attr == "browser_vnc_address" and value:
        _validate_vnc_address(value)
    if attr == "tts_api_base_url" and value:
        validate_tts_url(value)
    elif attr == "tts_custom_headers":
        parse_tts_custom_headers(value)
    elif attr == "tts_custom_body":
        parse_tts_custom_body(value)
    return value


def _validate_http_url(url: str, message: str) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and (port is None or port > 0)
            and not parsed.fragment
            and not any(char.isspace() for char in url)
        ):
            return
    except ValueError:
        pass
    raise ValueError(message)


def _validate_driver_url(url: str) -> None:
    try:
        validate_driver_url(url)
    except ValueError:
        raise ValueError(
            "browser.driver_url 须为不含凭据的 http:// 或 https:// 地址，端口须为 1 至 65535。"
        ) from None


def _validate_vnc_address(raw: str) -> None:
    try:
        parse_vnc_address(raw)
    except ValueError:
        raise ValueError(
            "browser.vnc_address 须为 host:port 格式，支持域名、IPv4 与 [IPv6]，端口默认 5900。"
        ) from None


def _validate_onebot_connection(values: dict[str, Any]) -> None:
    if not values["onebot_enabled"] or values["onebot_mode"] != "forward":
        return
    url = values["onebot_forward_ws_url"]
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if (
            parsed.scheme in {"ws", "wss"}
            and parsed.hostname
            and (port is None or port > 0)
            and not parsed.fragment
            and not any(char.isspace() for char in url)
        ):
            return
    except ValueError:
        pass
    raise ValueError("启用 QQ 正向连接时，qq.forward_ws_url 须为有效的 ws:// 或 wss:// 地址。")


def _section_patch(section: str, payload: Any, *, preview: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"{section} 设置须为对象。")
    fields = _SECTION_FIELDS[section]
    patch = {}
    for key, value in payload.items():
        attr = fields.get(key)
        if attr is None:
            prefix, _, field = key.partition("_")
            if prefix in {"has", "clear"} and fields.get(field) in _SECRET_FIELDS:
                continue
            if key == "webhook_path" and section in _WEBHOOK_PATHS:
                continue
            if preview:
                raise ValueError(f"{section} 包含未知设置字段。")
            raise ValueError(f"未知设置字段：{section}.{key}。")
        if attr in _SECRET_FIELDS and value == SECRET_MASK:
            continue
        value = _validate_value(attr, value)
        if attr == "tts_api_key" and not preview and not value.strip():
            continue
        patch[attr] = value
    for key, attr in fields.items():
        clear_key = f"clear_{key}"
        if attr not in _CLEARABLE_SECRETS or clear_key not in payload:
            continue
        clear = payload[clear_key]
        if not isinstance(clear, bool):
            raise ValueError(f"{section}.{clear_key} 须为布尔值。")
        if clear:
            patch[attr] = ""
    if section == "voice" and "clear_tts_api_key" in payload:
        clear = payload["clear_tts_api_key"]
        if not isinstance(clear, bool):
            raise ValueError("voice.clear_tts_api_key 须为布尔值。")
        if clear:
            patch["tts_api_key"] = ""
    return patch


def _parse_patch(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("运行设置须为对象。")
    patch: dict[str, Any] = {}
    for section, value in payload.items():
        if section == "channels":
            if not isinstance(value, dict):
                raise ValueError("channels 设置须为对象。")
            for channel, channel_payload in value.items():
                if channel not in IM_CHANNELS:
                    raise ValueError(f"未知 IM 频道：{channel}。")
                patch.update(_section_patch(channel, channel_payload))
        elif section in _SECTION_FIELDS and section not in IM_CHANNELS:
            patch.update(_section_patch(section, value))
        elif section not in {"source", "secret_mask", "runtime"}:
            raise ValueError(f"未知设置区段：{section}。")
    return patch


def _section_view(section: str, values: dict[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {}
    for key, attr in _SECTION_FIELDS[section].items():
        value = values[attr]
        if attr in _SECRET_FIELDS:
            view[key] = SECRET_MASK if value else ""
            view[f"has_{key}"] = bool(value)
        elif attr == "muse_connect_log_level" and isinstance(value, str):
            view[key] = value.upper()
        else:
            view[key] = value.value if isinstance(value, VoiceMode) else value
    if section in _WEBHOOK_PATHS:
        view["webhook_path"] = _WEBHOOK_PATHS[section]
    return view


class RuntimeSettingsManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._env_snapshot: dict[str, Any] = self._read_values()
        self._listeners: list[Callable[[set[str]], Awaitable[None]]] = []
        self._lock = asyncio.Lock()

    def _read_values(self) -> dict[str, Any]:
        values = {attr: getattr(self.settings, attr) for attr in _FIELD_LABELS}
        if isinstance(values.get("muse_connect_log_level"), str):
            values["muse_connect_log_level"] = values["muse_connect_log_level"].upper()
        return values

    def is_overridden(self, attr: str) -> bool:
        """True when the runtime settings page changed this value since startup."""
        if attr not in self._env_snapshot:
            return False
        return getattr(self.settings, attr) != self._env_snapshot[attr]

    def _apply(self, values: dict[str, Any]) -> set[str]:
        changed = set()
        for section, fields in _SECTION_FIELDS.items():
            for attr in fields.values():
                if getattr(self.settings, attr) != values[attr]:
                    setattr(self.settings, attr, values[attr])
                    changed.add(section)
        return changed

    def add_change_listener(self, callback: Callable[[set[str]], Awaitable[None]]) -> None:
        self._listeners.append(callback)

    async def load_from_store(self, store: StateStore) -> dict[str, Any]:
        """Apply stored overrides and return the masked view."""
        async with self._lock:
            raw = await store.get_kv(SETTINGS_KV_KEY)
            data = json.loads(raw) if raw is not None else {}
            if not isinstance(data, dict):
                raise ValueError("已保存的运行设置须为对象。")
            overrides = {
                attr: _validate_value(attr, value)
                for attr, value in data.items()
                if attr in _FIELD_LABELS
            }
            self._apply(self._env_snapshot | overrides)
            return self.to_view()

    def to_view(self) -> dict[str, Any]:
        values = self._read_values()
        return {
            "source": "runtime" if values != self._env_snapshot else "env",
            "secret_mask": SECRET_MASK,
            "channels": {
                channel.value: _section_view(channel.value, values) for channel in IM_CHANNELS
            },
            **{
                section: _section_view(section, values)
                for section in _SECTION_FIELDS
                if section not in IM_CHANNELS
            },
            "runtime": {
                "host": self.settings.muse_connect_host,
                "port": self.settings.muse_connect_port,
                "data_dir": str(self.settings.data_dir),
                "mock_mode": self.settings.muse_connect_mock,
                "has_admin_token": bool(self.settings.admin_token),
            },
        }

    def voice_candidate(self, draft: dict[str, Any]) -> Settings:
        """Validate a voice draft without mutating live or persisted settings."""
        return self.settings.model_copy(update=_section_patch("voice", draft, preview=True))

    async def _commit(
        self, store: StateStore, values: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str]]:
        if values["tts_provider"].strip().lower() == "custom":
            validate_tts_url(values["tts_api_base_url"], custom=True)
        overrides = {
            attr: value for attr, value in values.items() if value != self._env_snapshot[attr]
        }
        await store.set_kv(SETTINGS_KV_KEY, json.dumps(overrides, ensure_ascii=False))
        changed = self._apply(values)
        if changed:
            for callback in tuple(self._listeners):
                try:
                    await callback(changed.copy())
                except Exception as exc:
                    _LOG.warning("运行设置热重载监听器执行失败（%s）。", type(exc).__name__)
        return self.to_view(), sorted(changed)

    async def update(
        self, store: StateStore, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str]]:
        patch = _parse_patch(payload)
        async with self._lock:
            values = self._read_values() | patch
            if patch.keys() & _ONEBOT_CONNECTION_FIELDS:
                _validate_onebot_connection(values)
            return await self._commit(store, values)

    async def reset_to_env(
        self, store: StateStore, *, section: str | None = None
    ) -> tuple[dict[str, Any], list[str]]:
        async with self._lock:
            if section is None:
                values = self._env_snapshot
            elif section in _SECTION_FIELDS:
                values = self._read_values() | {
                    attr: self._env_snapshot[attr] for attr in _SECTION_FIELDS[section].values()
                }
            else:
                raise ValueError(f"未知设置区段：{section}。")
            return await self._commit(store, values)
