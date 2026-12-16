"""Persist logical routing separately from the physical account credentials."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException

from muse_connect.compat.schema import digest
from muse_connect.config import Settings
from muse_connect.models import IM_CHANNELS
from muse_connect.store import StateStore

PRIMARY = "default"
_KEY = "console:account_routing:v1"
_FAILOVER_STRATEGIES = {"priority", "least_used", "round_robin"}


@dataclass(frozen=True)
class FailoverPolicy:
    enabled: bool = False
    strategy: Literal["priority", "least_used", "round_robin"] = "priority"
    pool: list[str] = field(default_factory=list)
    quota_threshold_percent: float = 95.0


@dataclass(frozen=True)
class Destinations:
    service: str = PRIMARY
    channels: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    failover: FailoverPolicy = field(default_factory=FailoverPolicy)

    def channel(self, name: str) -> str:
        return self.channels.get(name, self.service)

    def api(self, owner: str) -> str:
        return self.keys.get(owner, self.service)

    def targets(self) -> set[str]:
        return {self.service, *self.channels.values(), *self.keys.values()}

    def im_accounts(self) -> list[str]:
        return list(dict.fromkeys(self.channel(ch.value) for ch in IM_CHANNELS))


class Routing:
    def __init__(self, settings: Settings, store: StateStore):
        self.settings = settings
        self.store = store
        self.current = Destinations()
        self._slots: dict[str, str] = {}
        self._positions: dict[str, int] = {}
        self._revision = uuid4().hex

    def _sync_keys(self) -> None:
        # Use the same owner identity as /v1. A slot is safe for the console and
        # only valid for the current key set; a replacement never inherits a binding.
        keys = self.settings.api_keys.replace(",", " ").split()
        positions: dict[str, int] = {}
        for i, key in enumerate(keys, 1):
            if key != self.settings.admin_token:
                positions.setdefault(digest(key), i)
        if positions != self._positions:
            self._positions = positions
            self._slots = {owner: uuid4().hex for owner in positions}
            self._revision = uuid4().hex

    async def load(self) -> None:
        self._sync_keys()
        raw = await self.store.get_kv(_KEY)
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                raw_failover = data.pop("failover", None)
                failover = FailoverPolicy()
                if isinstance(raw_failover, dict):
                    enabled = raw_failover.get("enabled")
                    strategy = raw_failover.get("strategy", "priority")
                    pool = raw_failover.get("pool", [])
                    threshold = raw_failover.get("quota_threshold_percent", 95.0)
                    valid_threshold = (
                        isinstance(threshold, (int, float))
                        and not isinstance(threshold, bool)
                        and math.isfinite(threshold)
                        and 1.0 <= float(threshold) <= 100.0
                    )
                    failover = FailoverPolicy(
                        enabled=enabled is True,
                        strategy=strategy
                        if strategy in _FAILOVER_STRATEGIES
                        else "priority",
                        pool=list(dict.fromkeys(
                            item for item in pool if isinstance(item, str)
                        ))
                        if isinstance(pool, list)
                        else [],
                        quota_threshold_percent=float(threshold) if valid_threshold else 95.0,
                    )
                self.current = Destinations(
                    service=str(data.get("service", PRIMARY)),
                    channels=data.get("channels") if isinstance(data.get("channels"), dict) else {},
                    keys=data.get("keys") if isinstance(data.get("keys"), dict) else {},
                    failover=failover,
                )
            await self.prune()

    async def prune(self, known: set[str] | None = None) -> None:
        self._sync_keys()
        routes = self.current
        keep = {owner: key for owner, key in routes.keys.items() if owner in self._slots}
        pool = list(routes.failover.pool)
        if known is not None:
            pool = [item for item in pool if item in known]
        if keep != routes.keys or pool != routes.failover.pool:
            await self.save(
                Destinations(
                    routes.service,
                    routes.channels,
                    keep,
                    replace(routes.failover, pool=pool),
                )
            )

    def view(self) -> dict:
        self._sync_keys()
        rules = self.current
        return {
            "revision": self._revision,
            "service": rules.service,
            "channels": rules.channels,
            "keys": [
                {"id": slot, "position": self._positions[owner], "account": rules.keys.get(owner)}
                for owner, slot in self._slots.items()
            ],
            "failover": {
                "enabled": rules.failover.enabled,
                "strategy": rules.failover.strategy,
                "pool": list(rules.failover.pool),
                "quota_threshold_percent": rules.failover.quota_threshold_percent,
            },
        }

    def change(self, body: dict, known: set[str]) -> Destinations:
        self._sync_keys()
        if body.get("revision") != self._revision:
            raise HTTPException(409, "账号分配或密钥列表已变化，请重新加载。")
        if set(body) - {"revision", "service", "channels", "keys", "failover"}:
            raise HTTPException(400, "请检查账号分配字段。")

        def target(value: object) -> str:
            if not isinstance(value, str) or value not in known:
                raise HTTPException(400, "请选择已保存的 Muse 账号。")
            return value

        def apply(current: dict[str, str], name: str, ids: dict[str, str]) -> dict[str, str]:
            values = body.get(name, {})
            if not isinstance(values, dict) or values.keys() - ids.keys():
                raise HTTPException(400, "渠道或密钥不存在，请重新加载。")
            result = current.copy()
            for slot, selected in values.items():
                if selected is None:
                    result.pop(ids[slot], None)
                else:
                    result[ids[slot]] = target(selected)
            return result

        current = self.current
        failover = current.failover
        if "failover" in body:
            raw = body["failover"]
            if not isinstance(raw, dict):
                raise HTTPException(400, "请检查故障转移设置。")
            if raw.keys() - {"enabled", "strategy", "pool", "quota_threshold_percent"}:
                raise HTTPException(400, "请检查故障转移设置。")
            enabled = raw.get("enabled", failover.enabled)
            if type(enabled) is not bool:
                raise HTTPException(400, "故障转移开关须为布尔值。")
            strategy = raw.get("strategy", failover.strategy)
            if strategy not in _FAILOVER_STRATEGIES:
                raise HTTPException(400, "请选择有效的调度策略。")
            pool = raw.get("pool", failover.pool)
            if not isinstance(pool, list) or any(
                not isinstance(item, str) or item not in known for item in pool
            ):
                raise HTTPException(400, "账号池只能包含已保存的 Muse 账号。")
            threshold = raw.get("quota_threshold_percent", failover.quota_threshold_percent)
            if (
                isinstance(threshold, bool)
                or not isinstance(threshold, (int, float))
                or not math.isfinite(threshold)
                or not 1.0 <= float(threshold) <= 100.0
            ):
                raise HTTPException(400, "额度切换阈值须在 1 到 100 之间。")
            failover = FailoverPolicy(
                enabled=enabled,
                strategy=strategy,
                pool=list(dict.fromkeys(pool)),
                quota_threshold_percent=float(threshold),
            )
        return Destinations(
            target(body.get("service", current.service)),
            apply(current.channels, "channels", {c.value: c.value for c in IM_CHANNELS}),
            apply(current.keys, "keys", {slot: owner for owner, slot in self._slots.items()}),
            failover,
        )

    async def save(self, routes: Destinations) -> None:
        await self.store.set_kv(
            _KEY,
            json.dumps(
                {
                    "service": routes.service,
                    "channels": routes.channels,
                    "keys": routes.keys,
                    "failover": {
                        "enabled": routes.failover.enabled,
                        "strategy": routes.failover.strategy,
                        "pool": list(routes.failover.pool),
                        "quota_threshold_percent": routes.failover.quota_threshold_percent,
                    },
                }
            ),
        )
        self.current = routes
        self._revision = uuid4().hex
