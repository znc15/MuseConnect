"""Administrator authentication shared by the console API and media endpoints."""

from __future__ import annotations

from hmac import compare_digest

from fastapi import HTTPException, Request

from muse_connect.config import Settings

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def token_matches(candidate: str, expected: str) -> bool:
    return compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def verify_admin_request(
    request: Request, settings: Settings, *, allow_query_token: bool = False
) -> None:
    expected = settings.admin_token
    if not expected:
        if request.client is not None and request.client.host in _LOCAL_HOSTS:
            return
        raise HTTPException(403, "请设置 ADMIN_TOKEN 后从其他主机访问管理接口。")

    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token_matches(token.strip(), expected):
        return
    if allow_query_token and token_matches(request.query_params.get("token", ""), expected):
        return
    raise HTTPException(401, "Invalid admin token")
