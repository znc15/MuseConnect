"""Administrator authentication shared by the console API and media endpoints."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from hmac import compare_digest
from time import monotonic

from fastapi import HTTPException, Request

from muse_connect.config import Settings

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host", "cf-connecting-ip")


def token_matches(candidate: str, expected: str) -> bool:
    return compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


@dataclass(slots=True)
class _StreamTicket:
    scope: str
    expires_at: float
    one_time: bool


class StreamTicketStore:
    """Bounded, self-expiring tickets for short-lived stream and download URLs."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 60.0,
        max_entries: int = 2048,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._tickets: dict[str, _StreamTicket] = {}

    def _prune(self, now: float) -> None:
        for token in [token for token, ticket in self._tickets.items() if ticket.expires_at <= now]:
            self._tickets.pop(token, None)
        while len(self._tickets) >= self.max_entries:
            self._tickets.pop(next(iter(self._tickets)), None)

    def issue(self, *, scope: str = "stream", one_time: bool = False) -> str:
        now = self._clock()
        self._prune(now)
        token = secrets.token_urlsafe(32)
        self._tickets[token] = _StreamTicket(scope, now + self.ttl_seconds, one_time)
        return token

    def verify(self, token: str, *, scope: str | None = None) -> bool:
        if not isinstance(token, str) or not token or not token.isascii():
            return False
        now = self._clock()
        self._prune(now)
        matched = ""
        for candidate in self._tickets:
            if compare_digest(candidate, token):
                matched = candidate
                break
        if not matched:
            return False
        ticket = self._tickets[matched]
        if ticket.expires_at <= now:
            self._tickets.pop(matched, None)
            return False
        if scope is not None and ticket.scope != scope:
            return False
        if ticket.one_time:
            self._tickets.pop(matched, None)
        return True


def verify_admin_request(
    request: Request, settings: Settings, *, allow_query_token: bool = False
) -> None:
    expected = settings.admin_token
    if not expected:
        forwarded = any(header in request.headers for header in _PROXY_HEADERS)
        if (
            not forwarded
            and request.client is not None
            and request.client.host in _LOCAL_HOSTS
        ):
            return
        raise HTTPException(403, "请设置 ADMIN_TOKEN 后从其他主机访问管理接口。")

    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token_matches(token.strip(), expected):
        return
    if allow_query_token and token_matches(request.query_params.get("token", ""), expected):
        return
    raise HTTPException(401, "Invalid admin token")
