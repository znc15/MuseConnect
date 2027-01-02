"""Give every muse-cli connection its own, explicit proxy.

muse-cli takes no proxy argument, and libcurl would otherwise read the process
environment, which all accounts share. Its two network exits, the HTTP client
and the WebSocket class, are replaced once with versions that pin each call to
the route of the calling thread. A call outside a route is refused, so no
account can leave through another account's exit or without one.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from curl_cffi import CurlOpt
from curl_cffi import requests as curl_requests
from muse_cli import gateway as sdk

from muse_connect.muse.base import MuseGatewayError

SDK_UNSUPPORTED = "当前 muse-cli 的联网方式已变化，无法指定代理出口，已停止连接。请升级 MuseConnect。"
_VERBS = frozenset({"delete", "get", "head", "options", "patch", "post", "put"})


@dataclass
class _Route:
    proxy: str | None
    requests: int = 0
    sockets: int = 0

    @property
    def bypassed(self) -> bool:
        """A real handshake signs in over HTTP, then upgrades. Either one unseen went around us."""
        return not self.requests or not self.sockets


_ROUTE: ContextVar[_Route] = ContextVar("muse_sdk_route")


def _pinned(kwargs: dict[str, Any], counter: str) -> dict[str, Any]:
    route = _ROUTE.get(None)
    if route is None:
        raise RuntimeError("muse-cli opened a connection outside sdk_route()")
    setattr(route, counter, getattr(route, counter) + 1)
    # An explicit value, even "", stops libcurl from consulting the environment.
    options = {**(kwargs.get("curl_options") or {}), CurlOpt.PROXY: route.proxy or ""}
    options[CurlOpt.NOPROXY] = ""
    return {**kwargs, "curl_options": options}


class _Requests:
    """``curl_cffi.requests`` as muse-cli may use it: one-shot calls and error types only."""

    exceptions = curl_requests.exceptions

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        return curl_requests.request(method, url, **_pinned(kwargs, "requests"))

    def __getattr__(self, name: str) -> Any:
        if name in _VERBS:
            return lambda url, **kwargs: self.request(name.upper(), url, **kwargs)
        # Sessions and anything else would connect without a pinned route.
        raise AttributeError(f"curl_cffi.requests.{name} has no pinned route in MuseConnect")


class _WebSocket(curl_requests.WebSocket):
    def connect(self, url: str, **kwargs: Any) -> Any:
        return super().connect(url, **_pinned(kwargs, "sockets"))


def _install() -> bool:
    if isinstance(getattr(sdk, "rq", None), _Requests):
        return True
    if (
        getattr(sdk, "rq", None) is not curl_requests
        or getattr(sdk, "WebSocket", None) is not curl_requests.WebSocket
    ):
        return False
    sdk.rq = _Requests()
    sdk.WebSocket = _WebSocket
    return True


_INSTALLED = _install()


@contextmanager
def sdk_route(proxy: str | None) -> Iterator[_Route]:
    """Send this thread's muse-cli connections through ``proxy`` (``None``: direct)."""
    if not _INSTALLED:
        raise MuseGatewayError(SDK_UNSUPPORTED)
    route = _Route(proxy)
    token = _ROUTE.set(route)
    try:
        yield route
    finally:
        _ROUTE.reset(token)


def routed_proxy() -> str | None:
    """The proxy of the current route."""
    return _ROUTE.get().proxy

