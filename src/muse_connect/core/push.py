"""Persist proactive push settings and resolve their IM destinations."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.models import (
    IM_CHANNELS,
    ChannelType,
    ChatScope,
    ProactivePushConfig,
    PushRoute,
    SessionBinding,
)
from muse_connect.store import StateStore

_LOG = logging.getLogger(__name__)
_CONFIG_KEY = "proactive:config"
_NO_TARGETS_WARNING = "未配置管理员或订阅目标，请在下方添加接收对象或在聊天内发送 /push here。"


def make_route_id(
    channel: ChannelType, scope: ChatScope, chat_id: str, thread_id: str | None = None
) -> str:
    key = StateStore.make_conversation_key(channel, scope, chat_id)
    return f"{key}:topic:{thread_id}" if thread_id else key


def parse_thread_id_from_conversation_key(conversation_key: str) -> str | None:
    _, marker, thread_id = conversation_key.rpartition(":topic:")
    return thread_id if marker and thread_id and ":" not in thread_id else None


def normalize_push_route(route: PushRoute | dict[str, Any]) -> PushRoute:
    if isinstance(route, PushRoute):
        route = route.model_dump()
    if not isinstance(route, dict):
        raise ValueError("每条推送路由应为对象。")
    raw_channel = route.get("channel")
    channel = raw_channel.strip().lower() if isinstance(raw_channel, str) else raw_channel
    if channel not in IM_CHANNELS:
        raise ValueError("请选择有效的 IM 推送频道。")
    raw_scope = route.get("scope", ChatScope.PRIVATE)
    scope = raw_scope.strip().lower() if isinstance(raw_scope, str) else raw_scope
    if scope not in (ChatScope.PRIVATE, ChatScope.GROUP):
        raise ValueError("请选择私聊（private）或群聊（group）。")
    chat_id = route.get("chat_id")
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise ValueError("请输入有效的聊天 ID。")
    chat_id = chat_id.strip()
    if channel == ChannelType.MATRIX:
        if any(ch.isspace() for ch in chat_id) or ":topic:" in chat_id:
            raise ValueError("请输入有效的 Matrix 房间或用户 ID。")
    elif ":" in chat_id:
        raise ValueError("请输入有效的聊天 ID。")
    thread_id = route.get("thread_id")
    if isinstance(thread_id, str):
        thread_id = thread_id.strip() or None
    if thread_id is not None:
        if channel not in (ChannelType.TELEGRAM, ChannelType.FEISHU, ChannelType.SLACK) or scope != ChatScope.GROUP:
            raise ValueError("话题 ID 仅适用于 Telegram、飞书或 Slack 群聊。")
        if channel == ChannelType.TELEGRAM:
            # An invalid ID would be omitted by the adapter, sending to the whole group instead.
            if not isinstance(thread_id, str) or not (
                thread_id.isascii() and thread_id.isdecimal() and thread_id.strip("0")
            ):
                raise ValueError("请输入有效的 Telegram 话题 ID。")
            thread_id = thread_id.lstrip("0")
        elif not isinstance(thread_id, str) or ":" in thread_id or any(ch.isspace() for ch in thread_id):
            raise ValueError("请输入有效的话题 ID。")

    channel, scope = ChannelType(channel), ChatScope(scope)
    return PushRoute(
        route_id=make_route_id(channel, scope, chat_id, thread_id),
        channel=channel,
        scope=scope,
        chat_id=chat_id,
        thread_id=thread_id,
        label=route.get("label", ""),
        enabled=route.get("enabled", True),
    )


def parse_env_routes(raw: str) -> list[PushRoute]:
    routes: dict[str, PushRoute] = {}
    for index, entry in enumerate(raw.split(","), 1):
        if not entry.strip():
            continue
        parts = [part.strip() for part in entry.strip().split(":", 2)]
        try:
            if len(parts) != 3:
                raise ValueError("格式应为 channel:scope:chat_id[:topic:thread_id]。")
            chat_part, topic_marker, thread_part = parts[2].rpartition(":topic:")
            if topic_marker:
                if not chat_part or not thread_part:
                    raise ValueError("格式应为 channel:scope:chat_id[:topic:thread_id]。")
                chat_id_raw, thread_raw = chat_part, thread_part
            else:
                chat_id_raw, thread_raw = parts[2], None
            route = normalize_push_route(
                dict(
                    channel=parts[0],
                    scope=parts[1],
                    chat_id=chat_id_raw,
                    thread_id=thread_raw,
                )
            )
        except ValueError as exc:
            _LOG.warning("已忽略 PROACTIVE_PUSH_ROUTES 第 %d 项：%s", index, exc)
        else:
            routes.setdefault(route.route_id, route)
    return list(routes.values())


def _validate_config(data: dict[str, Any]) -> ProactivePushConfig:
    unknown = data.keys() - ProactivePushConfig.model_fields.keys()
    if unknown:
        raise ValueError(f"未知推送配置字段：{'、'.join(sorted(unknown))}。")
    routes = data.get("routes", [])
    if not isinstance(routes, list):
        raise ValueError("推送路由应为列表。")
    unique: dict[str, PushRoute] = {}
    for item in routes:
        route = normalize_push_route(item)
        unique.setdefault(route.route_id, route)
    config = ProactivePushConfig.model_validate({**data, "routes": list(unique.values())})
    selected = [channel.strip().lower() for channel in config.channels]
    if any(channel not in IM_CHANNELS for channel in selected):
        raise ValueError("请选择有效的 IM 推送频道。")
    config.channels = list(dict.fromkeys(selected))
    return config


class PushConfigManager:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._defaults = ProactivePushConfig(
            enabled=settings.proactive_push_enabled,
            channels=list(dict.fromkeys(c for c in settings.push_targets if c in IM_CHANNELS)),
            routes=parse_env_routes(settings.proactive_push_routes),
            forward_mode=(
                "proactive_only"
                if settings.proactive_forward_mode.strip().lower() == "proactive_only"
                else "all_unhandled"
            ),
            watch_bound_sessions=settings.proactive_watch_bound_sessions,
            include_source_prefix=settings.proactive_include_source_prefix,
        )
        self._config = self._defaults.model_copy(deep=True)
        self.persisted = False
        self._lock = asyncio.Lock()

    @property
    def config(self) -> ProactivePushConfig:
        return self._config

    async def load_from_store(self, store: StateStore) -> ProactivePushConfig:
        async with self._lock:
            raw = await store.get_kv(_CONFIG_KEY)
            if raw is None:
                self._config = self._defaults.model_copy(deep=True)
            else:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("已保存的推送配置应为对象。")
                self._config = _validate_config(data)
            self.persisted = raw is not None
            return self._config

    async def _save(self, store: StateStore, config: ProactivePushConfig) -> ProactivePushConfig:
        await store.set_kv(_CONFIG_KEY, config.model_dump_json())
        self._config = config
        self.persisted = True
        return config

    async def save_to_store(
        self, store: StateStore, config: ProactivePushConfig
    ) -> ProactivePushConfig:
        async with self._lock:
            return await self._save(store, _validate_config(config.model_dump()))

    async def update(self, store: StateStore, patch: dict[str, Any]) -> ProactivePushConfig:
        async with self._lock:
            config = _validate_config(self._config.model_dump() | patch)
            return await self._save(store, config)

    async def add_route(self, store: StateStore, route: PushRoute) -> tuple[PushRoute, bool]:
        route = normalize_push_route(route)
        async with self._lock:
            routes = {item.route_id: item for item in self._config.routes}
            previous = routes.get(route.route_id)
            route = route.model_copy(
                update={
                    "enabled": True,
                    "label": route.label or (previous.label if previous else ""),
                }
            )
            routes[route.route_id] = route
            config = self._config.model_copy(
                update={
                    "routes": list(routes.values()),
                    "channels": list(dict.fromkeys([*self._config.channels, route.channel.value])),
                }
            )
            await self._save(store, config)
            return route, previous is None

    async def remove_route(self, store: StateStore, route_id: str) -> bool:
        async with self._lock:
            routes = [route for route in self._config.routes if route.route_id != route_id]
            if len(routes) == len(self._config.routes):
                return False
            await self._save(store, self._config.model_copy(update={"routes": routes}))
            return True

    def _admins(self, channel: ChannelType) -> set[str]:
        return getattr(self._settings, f"{channel.value}_admins")

    def _allowed_users(self, channel: ChannelType) -> list[str]:
        raw = getattr(self._settings, f"{channel.value}_allowed_users")
        return sorted({user.strip() for user in raw.split(",") if user.strip()})

    def resolve_targets(
        self,
        channels: ChannelRegistry,
        *,
        only_channels: list[str] | None = None,
        only_route_ids: list[str] | None = None,
        connected_only: bool = True,
        known_bindings: list[SessionBinding] | None = None,
    ) -> list[dict[str, Any]]:
        config = self._config
        statuses = {status.channel: status for status in channels.statuses()}
        active = [
            channel
            for value in config.channels
            if (only_channels is None or value in only_channels)
            and (channel := ChannelType(value)) in statuses
            and statuses[channel].enabled
            and (not connected_only or statuses[channel].connected)
        ]
        targets: dict[tuple[ChannelType, ChatScope, str, str | None], dict[str, Any]] = {}

        def add(
            channel: ChannelType,
            scope: ChatScope,
            chat_id: str,
            thread_id: str | None,
            source: str,
            label: str = "",
        ) -> None:
            targets.setdefault(
                (channel, scope, chat_id, thread_id),
                dict(
                    channel=channel,
                    scope=scope,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    label=label,
                    source=source,
                ),
            )

        for route in config.routes:
            if (
                route.enabled
                and route.channel in active
                and (only_route_ids is None or route.route_id in only_route_ids)
            ):
                add(
                    route.channel, route.scope, route.chat_id, route.thread_id, "route", route.label
                )

        if only_route_ids is None:
            if config.include_admins:
                for channel in active:
                    for chat_id in sorted(self._admins(channel)):
                        add(channel, ChatScope.PRIVATE, chat_id, None, "admin", f"管理员 {chat_id}")
            if config.fallback_to_allowed:
                targeted_channels = {key[0] for key in targets}
                for channel in active:
                    if channel in targeted_channels:
                        continue
                    allowed_users = self._allowed_users(channel)
                    if allowed_users:
                        for chat_id in allowed_users:
                            add(channel, ChatScope.PRIVATE, chat_id, None, "allowed_fallback")
                    else:
                        for binding in known_bindings or []:
                            if binding.channel == channel:
                                add(
                                    channel,
                                    binding.scope,
                                    binding.chat_id,
                                    parse_thread_id_from_conversation_key(binding.conversation_key),
                                    "allowed_fallback",
                                    binding.muse_session_title,
                                )
        return list(targets.values())

    def channel_diagnostics(
        self, channels: ChannelRegistry, *, known_bindings: list[SessionBinding] | None = None
    ) -> list[dict[str, Any]]:
        statuses = {status.channel: status for status in channels.statuses()}
        targets = self.resolve_targets(channels, known_bindings=known_bindings)
        config = self._config
        diagnostics = []
        # Keep the original QQ and Telegram positions in the diagnostics response.
        order = sorted(IM_CHANNELS, key=lambda c: c not in (ChannelType.QQ, ChannelType.TELEGRAM))
        for channel in order:
            status = statuses.get(channel)
            prefix = "onebot" if channel == ChannelType.QQ else channel.value
            enabled = status.enabled if status else getattr(self._settings, f"{prefix}_enabled")
            connected = status.connected if status else False
            push_enabled = config.enabled and channel.value in config.channels
            count = sum(target["channel"] == channel for target in targets)
            diagnostics.append(
                dict(
                    channel=channel.value,
                    enabled=enabled,
                    connected=connected,
                    push_enabled=push_enabled,
                    resolved_targets_count=count,
                    admin_count=len(self._admins(channel)),
                    route_count=sum(route.channel == channel for route in config.routes),
                    warning=_NO_TARGETS_WARNING
                    if enabled and connected and push_enabled and not count
                    else None,
                )
            )
        return diagnostics
