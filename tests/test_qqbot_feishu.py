"""Offline HTTP and loopback WebSocket coverage for the v0.5 bot adapters."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from itertools import cycle, islice
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from websockets.asyncio.server import ServerConnection, serve

from muse_connect.channels import feishu, qq_bot
from muse_connect.channels.feishu import (
    FeishuAdapter,
    FeishuFrame,
    decode_feishu_frame,
    encode_feishu_frame,
)
from muse_connect.channels.qq_bot import QQBotAdapter
from muse_connect.config import Settings
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    InboundMessage,
    OutboundMessage,
)
from muse_connect.proxy import ProxyManager, ProxyRequiredError

_QQ_SECRET = "测试-qq-secret"
_FEISHU_SECRET = "feishu-app-secret"
_VERIFICATION = "飞书-verification-token"
_ENCRYPT_KEY = "feishu-encrypt-key"
_QQ_TOKEN_PATH = "/app/getAppAccessToken"
_FEISHU_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
_FEISHU_BOT_PATH = "/open-apis/bot/v3/info"
_FEISHU_MESSAGES = "/open-apis/im/v1/messages"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values = {
        "MUSE_CONNECT_DATA_DIR": tmp_path,
        "PROXY_ENABLED": False,
        "PROXY_ONLY": False,
        "HTTP_PROXY": "",
        "HTTPS_PROXY": "",
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "QQ_BOT_ENABLED": True,
        "QQ_BOT_MODE": "webhook",
        "QQ_BOT_APP_ID": "qq-app",
        "QQ_BOT_CLIENT_SECRET": _QQ_SECRET,
        "FEISHU_ENABLED": True,
        "FEISHU_MODE": "webhook",
        "FEISHU_APP_ID": "feishu-app",
        "FEISHU_APP_SECRET": _FEISHU_SECRET,
        "FEISHU_VERIFICATION_TOKEN": _VERIFICATION,
        "FEISHU_ENCRYPT_KEY": "",
    }
    return Settings(_env_file=None, **(values | overrides))


def _json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode()


def _ok(data: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=data)


def _qq_auth(request: httpx.Request) -> httpx.Response:
    assert request.url.host == "bots.qq.com"
    assert request.url.path == _QQ_TOKEN_PATH and request.method == "POST"
    assert "authorization" not in request.headers
    assert json.loads(request.content) == {"appId": "qq-app", "clientSecret": _QQ_SECRET}
    return _ok({"access_token": "qq-access-token", "expires_in": "3600"})


def _feishu_auth(request: httpx.Request) -> httpx.Response:
    if request.url.path == _FEISHU_TOKEN_PATH:
        assert request.method == "POST" and "authorization" not in request.headers
        assert json.loads(request.content) == {"app_id": "feishu-app", "app_secret": _FEISHU_SECRET}
        return _ok({"code": 0, "tenant_access_token": "tenant-token", "expire": 3600})
    assert request.url.path == _FEISHU_BOT_PATH and request.method == "GET"
    assert request.headers["authorization"] == "Bearer tenant-token"
    return _ok({"code": 0, "bot": {"open_id": "ou_bot"}})


class _MockHTTP:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
    ) -> None:
        client_type = httpx.AsyncClient
        self.requests: list[httpx.Request] = []
        self.clients: list[httpx.AsyncClient] = []
        self.proxies: list[str | None] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            result = handler(request)
            return result if isinstance(result, httpx.Response) else await result

        def client(**kwargs: Any) -> httpx.AsyncClient:
            assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
            # Capture the actual ProxyManager decision, but keep network I/O in MockTransport.
            self.proxies.append(kwargs.pop("proxy"))
            result = client_type(transport=httpx.MockTransport(respond), **kwargs)
            self.clients.append(result)
            return result

        monkeypatch.setattr(httpx, "AsyncClient", client)


def _qq_event(
    message_id: str, *, event_id: str = "", group: bool = False, **fields: Any
) -> dict[str, Any]:
    author = {"member_openid": "member"} if group else {"user_openid": "friend"}
    return {
        "op": 0,
        "id": event_id or f"event-{message_id}",
        "t": "GROUP_AT_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE",
        "d": {
            "id": message_id,
            "author": author,
            "group_openid": "group-openid",
            "content": " \t<@!12345>  hello group " if group else " hello friend ",
            **fields,
        },
    }


def _qq_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(bytes(islice(cycle(_QQ_SECRET.encode()), 32)))


def _qq_signed(body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    return {
        "x-Signature-eD25519": _qq_key().sign(timestamp.encode() + body).hex(),
        "X-Signature-TimeStamp": timestamp,
    }


def _feishu_event(
    message_id: str,
    *,
    event_id: str = "",
    private: bool = False,
    message_type: str = "text",
    content: dict[str, Any] | None = None,
    sender_type: str = "user",
    sender_id: dict[str, str] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_type": "im.message.receive_v1",
            "event_id": event_id or f"event-{message_id}",
            "token": _VERIFICATION,
        },
        "event": {
            "sender": {
                "sender_type": sender_type,
                "sender_id": sender_id or {"open_id": "ou_user"},
            },
            "message": {
                "chat_type": "p2p" if private else "group",
                "chat_id": "oc_private" if private else "oc_group",
                "message_id": message_id,
                "message_type": message_type,
                "content": json.dumps(content or {"text": "hello"}, ensure_ascii=False),
                **fields,
            },
        },
    }


def _encrypt(data: dict[str, Any]) -> bytes:
    iv = bytes(range(16))
    padder = PKCS7(128).padder()
    padded = padder.update(_json(data)) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(hashlib.sha256(_ENCRYPT_KEY.encode()).digest()), modes.CBC(iv)
    ).encryptor()
    return _json(
        {"encrypt": base64.b64encode(iv + encryptor.update(padded) + encryptor.finalize()).decode()}
    )


def _feishu_signed(body: bytes) -> dict[str, str]:
    timestamp, nonce = "1725442341", "event-nonce"
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "x-lark-request-nonce": nonce,
        "X-Lark-Signature": hashlib.sha256(
            (timestamp + nonce + _ENCRYPT_KEY).encode() + body
        ).hexdigest(),
    }


async def _take(queue: asyncio.Queue[Any]) -> Any:
    return await asyncio.wait_for(queue.get(), 5)


@pytest.mark.parametrize(
    ("cls", "module", "method", "margin", "auth"),
    [
        (QQBotAdapter, qq_bot, "_get_access_token", 60, _qq_auth),
        (FeishuAdapter, feishu, "_get_tenant_token", 120, _feishu_auth),
    ],
)
async def test_token_cache_refresh_is_lock_protected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cls: Any,
    module: Any,
    method: str,
    margin: int,
    auth: Any,
) -> None:
    now = 10.0
    monkeypatch.setattr(module, "monotonic", lambda: now)

    async def slow_auth(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # Make concurrent callers contend for the refresh lock.
        return auth(request)

    http = _MockHTTP(monkeypatch, slow_auth)
    adapter = cls(_settings(tmp_path))
    token = getattr(adapter, method)
    try:
        initial = await asyncio.gather(*(token() for _ in range(8)))
        assert len(set(initial)) == 1 and len(http.requests) == 1
        now = 10 + 3600 - margin - 0.01
        assert await token() == initial[0] and len(http.requests) == 1
        now = 10 + 3600 - margin
        assert await asyncio.gather(*(token() for _ in range(8))) == initial
        assert len(http.requests) == 2
    finally:
        await adapter.stop()
    assert all(client.is_closed for client in http.clients)


async def test_qq_webhook_rejects_signature_oracle_and_stale_timestamp(
    tmp_path: Path,
) -> None:
    adapter = QQBotAdapter(_settings(tmp_path))
    forged = _json({"op": 0, "t": "C2C_MESSAGE_CREATE", "d": {"id": "forged"}})
    for token in (forged.decode(), '{"op":0}', "a b", "x" * 129, ""):
        code, _ = await adapter.handle_webhook(
            _json({"op": 13, "d": {"plain_token": token, "event_ts": "1725442341"}}), {}
        )
        assert code == 400
    for ts in ("abc", "-1", "1" * 21, ""):
        code, _ = await adapter.handle_webhook(
            _json({"op": 13, "d": {"plain_token": "safe-token", "event_ts": ts}}), {}
        )
        assert code == 400
    stale = str(int(time.time()) - 600)
    headers = {
        "X-Signature-Ed25519": _qq_key().sign(stale.encode() + forged).hex(),
        "X-Signature-Timestamp": stale,
    }
    assert await adapter.handle_webhook(forged, headers) == (401, {"error": "invalid signature"})


async def test_qq_signed_webhook_challenge_dispatch_and_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = _MockHTTP(monkeypatch, _qq_auth)
    adapter = QQBotAdapter(_settings(tmp_path))
    messages: asyncio.Queue[InboundMessage] = asyncio.Queue()
    adapter.set_inbound_handler(messages.put)
    await adapter.start()
    try:
        assert adapter.status().connected
        assert adapter.status().detail == "Webhook 模式已就绪 (/webhooks/qq-bot)"
        assert adapter._ws_task is None
        challenge = {"plain_token": "challenge-abc", "event_ts": str(int(time.time()))}
        code, result = await adapter.handle_webhook(_json({"op": 13, "d": challenge}), {})
        assert code == 200 and result["plain_token"] == challenge["plain_token"]
        _qq_key().public_key().verify(
            bytes.fromhex(result["signature"]),
            (challenge["event_ts"] + challenge["plain_token"]).encode(),
        )
        assert (await adapter.handle_webhook(b'{"op":13,"d":[]}', {}))[0] == 400
        private = _json(_qq_event("p1"))
        headers = _qq_signed(private)
        assert await adapter.handle_webhook(private, {}) == (401, {"error": "invalid signature"})
        assert await adapter.handle_webhook(private + b" ", headers) == (
            401,
            {"error": "invalid signature"},
        )
        assert await adapter.handle_webhook(private, headers) == (200, {"op": 12, "d": 0})
        duplicate_id = _json(_qq_event("p1", event_id="new-event"))
        duplicate_event = _json(_qq_event("other-message", event_id="event-p1"))
        group = _json(_qq_event("g1", group=True, content="  @bot  群聊"))
        for raw in (duplicate_id, duplicate_event, group):
            assert await adapter.handle_webhook(raw, _qq_signed(raw)) == (200, {"op": 12, "d": 0})
        direct = await _take(messages)
        assert (
            direct.channel,
            direct.scope,
            direct.chat_id,
            direct.user_id,
            direct.text,
            direct.message_id,
            direct.mentioned_bot,
        ) == (
            ChannelType.QQ_BOT,
            ChatScope.PRIVATE,
            "friend",
            "friend",
            "hello friend",
            "p1",
            True,
        )
        mentioned = await _take(messages)
        assert (
            mentioned.scope,
            mentioned.chat_id,
            mentioned.user_id,
            mentioned.text,
            mentioned.message_id,
            mentioned.mentioned_bot,
        ) == (
            ChatScope.GROUP,
            "group-openid",
            "member",
            "群聊",
            "g1",
            True,
        )
        assert messages.empty()
        await adapter.reload_proxy()
        assert http.clients[0].is_closed and len(http.clients) == 2
        assert adapter.status().connected
    finally:
        await adapter.stop()


async def test_qq_gateway_identify_heartbeat_dispatch_resume_and_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="websockets.client")
    handshakes: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    observed_heartbeat: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    messages: asyncio.Queue[InboundMessage] = asyncio.Queue()
    connections = 0

    async def gateway(socket: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        connection = connections
        await socket.send(_json({"op": 10, "d": {"heartbeat_interval": 40}}))
        handshake = json.loads(await socket.recv())
        handshakes.put_nowait(handshake)
        if connection == 1:
            await socket.send(
                _json({"op": 0, "t": "READY", "s": 9, "d": {"session_id": "session"}})
            )
            await socket.send(_json({**_qq_event("first", group=True), "s": 10}))
            observed_heartbeat.put_nowait(json.loads(await socket.recv()))
            await socket.send(_json({"op": 11}))
            await socket.send(_json({"op": 7}))
        elif connection == 2:
            await socket.send(_json({"op": 0, "t": "RESUMED", "s": 11, "d": {}}))
            await socket.send(_json({**_qq_event("first", group=True), "s": 12}))
            await socket.send(_json({**_qq_event("second"), "s": 13}))
            async for heartbeat in socket:
                if json.loads(heartbeat)["op"] == 1:
                    await socket.send(_json({"op": 11}))
        else:
            await socket.wait_closed()

    async with serve(gateway, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == _QQ_TOKEN_PATH:
                return _qq_auth(request)
            assert request.url.host == "sandbox.api.sgroup.qq.com"
            assert request.url.path == "/gateway/bot" and request.method == "GET"
            assert request.headers["authorization"] == "QQBot qq-access-token"
            return _ok({"url": url, "shards": 1})

        http = _MockHTTP(monkeypatch, respond)
        # A poisoned environment WS proxy must not override an explicit direct route.
        monkeypatch.setenv("WS_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "")
        adapter = QQBotAdapter(_settings(tmp_path, QQ_BOT_MODE="websocket", QQ_BOT_SANDBOX=True))
        adapter.set_inbound_handler(messages.put)
        try:
            await adapter.start()
            assert await _take(handshakes) == {
                "op": 2,
                "d": {
                    "token": "QQBot qq-access-token",
                    "intents": (1 << 25) | (1 << 30),
                    "shard": [0, 1],
                },
            }
            assert (await _take(messages)).text == "hello group"
            assert await _take(observed_heartbeat) == {"op": 1, "d": 10}
            assert await _take(handshakes) == {
                "op": 6,
                "d": {"token": "QQBot qq-access-token", "session_id": "session", "seq": 10},
            }
            assert (await _take(messages)).message_id == "second"
            assert adapter.status().connected and messages.empty()
            await adapter.reload_proxy()
            assert (await _take(handshakes))["d"]["seq"] == 13
            assert http.clients[0].is_closed and len(http.clients) == 2
            assert sum(r.url.path == _QQ_TOKEN_PATH for r in http.requests) == 1
        finally:
            await adapter.stop()
    assert not adapter.status().connected and all(client.is_closed for client in http.clients)
    assert "qq-access-token" not in caplog.text and _QQ_SECRET not in caplog.text


class _OversizedStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        part = b"x" * (1024 * 1024)
        for _ in range(21):
            yield part


async def test_qq_attachment_download_limits_and_redirect_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _QQ_TOKEN_PATH:
            return _qq_auth(request)
        assert "authorization" not in request.headers
        match request.url.path:
            case "/image":
                return httpx.Response(
                    302, headers={"Location": "https://multimedia.nt.qq.com.cn/binary"}
                )
            case "/binary":
                return httpx.Response(200, content=b"img", headers={"Content-Type": "image/png"})
            case "/document":
                return httpx.Response(
                    200, content=b"data", headers={"Content-Type": "application/pdf"}
                )
            case "/unsafe-redirect":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/private"})
            case "/advertised":
                return httpx.Response(200, headers={"Content-Length": str(20 * 1024 * 1024 + 1)})
            case "/stream":
                return httpx.Response(200, stream=_OversizedStream())
        pytest.fail(f"Unexpected attachment request: {request.url}")

    http = _MockHTTP(monkeypatch, respond)
    proxy = "http://proxy.example:3128"
    settings = _settings(tmp_path, PROXY_ENABLED=True, HTTPS_PROXY=proxy, NO_PROXY="gchat.qpic.cn")
    manager = ProxyManager(settings)
    resolve = Mock(wraps=manager.resolve)
    monkeypatch.setattr(manager, "resolve", resolve)
    adapter = QQBotAdapter(settings, proxy_manager=manager)
    messages: asyncio.Queue[InboundMessage] = asyncio.Queue()
    adapter.set_inbound_handler(messages.put)
    base = "https://gchat.qpic.cn"
    refs = [
        {"url": "//gchat.qpic.cn/image", "filename": r"..\outside\sample.png", "size": 3},
        {"url": f"{base}/document", "filename": "report.pdf", "content_type": "file"},
        {"url": "file:///etc/passwd"},
        {"url": "https://gchat.qpic.cn.example.org/forged"},
        {"url": f"{base}/oversized", "size": 21 * 1024 * 1024},
        {"url": f"{base}/unsafe-redirect"},
        {"url": f"{base}/advertised"},
        {"url": f"{base}/stream"},
    ]
    try:
        await adapter.start()
        raw = _json(_qq_event("with-media", attachments=refs))
        assert (await adapter.handle_webhook(raw, _qq_signed(raw)))[0] == 200
        received = await _take(messages)
        assert [(a.kind, a.filename, a.size_bytes) for a in received.attachments] == [
            (AttachmentKind.IMAGE, "sample.png", 3),
            (AttachmentKind.FILE, "report.pdf", 4),
        ]
        paths = [Path(a.local_path) for a in received.attachments]
        assert all(path.parent == settings.media_dir for path in paths)
        assert [path.read_bytes() for path in paths] == [b"img", b"data"]
        assert set(settings.media_dir.iterdir()) == set(paths)
        assert [r.url.path for r in http.requests] == [
            _QQ_TOKEN_PATH,
            "/image",
            "/binary",
            "/document",
            "/unsafe-redirect",
            "/advertised",
            "/stream",
        ]
        resolve.assert_any_call("qq_bot", target_url=f"{base}/image")
        resolve.assert_any_call("qq_bot", target_url="https://multimedia.nt.qq.com.cn/binary")
        assert http.proxies == [proxy, None]
    finally:
        await adapter.stop()


async def test_qq_passive_sequences_proactive_push_and_image_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _QQ_TOKEN_PATH:
            return _qq_auth(request)
        assert request.url.host == "api.sgroup.qq.com" and request.method == "POST"
        assert request.headers["authorization"] == "QQBot qq-access-token"
        if request.url.path.endswith("/files"):
            upload = json.loads(request.content)
            if upload.get("url", "").endswith("missing.png"):
                return httpx.Response(400, json={"message": _QQ_SECRET})
            return _ok({"file_info": "media-key"})
        return _ok({"id": f"sent-{len(http.requests)}"})

    http = _MockHTTP(monkeypatch, respond)
    adapter = QQBotAdapter(_settings(tmp_path))
    long_text = "甲" * 1880 + "\n\n" + "乙" * 1900 + "end"
    body = OutboundMessage(
        channel=ChannelType.QQ_BOT,
        chat_id="group-openid",
        scope=ChatScope.GROUP,
        reply_to_message_id="inbound",
    )
    inline = Attachment(kind=AttachmentKind.IMAGE, filename="inline.png", data_b64="aW1n")
    linked = Attachment(kind=AttachmentKind.IMAGE, url="https://cdn.example.org/linked.png")
    failed = Attachment(
        kind=AttachmentKind.IMAGE, filename="missing.png", url="https://cdn.example.org/missing.png"
    )
    try:
        assert await adapter.send(body.model_copy(update={"text": long_text})) == "sent-2"
        await adapter.send(body.model_copy(update={"attachments": [inline, linked]}))
        await adapter.send(
            OutboundMessage(
                channel=ChannelType.QQ_BOT,
                chat_id="friend",
                text="proactive",
                attachments=[failed],
                metadata={"caption": "image caption"},
            )
        )
    finally:
        await adapter.stop()

    by_path = [(r.url.path, json.loads(r.content)) for r in http.requests[1:]]
    group_messages = [body for path, body in by_path if path == "/v2/groups/group-openid/messages"]
    assert [v["msg_seq"] for v in group_messages] == [1, 2, 3, 4, 5]
    assert all(v["msg_id"] == "inbound" for v in group_messages)
    chunks = [v["content"] for v in group_messages if v["msg_type"] == 0]
    assert "".join(chunks) == long_text and all(len(chunk) <= 1900 for chunk in chunks)
    assert [v["media"] for v in group_messages if v["msg_type"] == 7] == [
        {"file_info": "media-key"}
    ] * 2
    assert [body for path, body in by_path if path == "/v2/groups/group-openid/files"] == [
        {"file_type": 1, "srv_send_msg": False, "file_name": "inline.png", "file_data": "aW1n"},
        {"file_type": 1, "srv_send_msg": False, "url": "https://cdn.example.org/linked.png"},
    ]
    proactive = [body for path, body in by_path if path == "/v2/users/friend/messages"]
    assert proactive == [
        {"content": "proactive\n\nimage caption", "msg_type": 0},
        {"content": "[图片上传失败：missing.png]", "msg_type": 0},
    ]


def test_feishu_frame_matches_protobuf_wire_fixture_and_keeps_header_order() -> None:
    # Independent field-by-field pbbp2 wire vector, including every optional field.
    golden = bytes.fromhex(
        "08 96 01 10 01 18 07 20 01 "
        "2a 0d 0a 04 74 79 70 65 12 05 65 76 65 6e 74 "
        "32 04 75 74 66 38 3a 04 6a 73 6f 6e 42 02 7b 7d 4a 01 4c",
    )
    frame = FeishuFrame(150, 1, 7, 1, (("type", "event"),), "utf8", "json", b"{}", "L")
    assert encode_feishu_frame(frame) == golden
    assert decode_feishu_frame(golden) == frame
    unknown_fields = b"\x50\x01\x59" + b"\0" * 8 + b"\x62\x01x\x6d" + b"\0" * 4
    assert decode_feishu_frame(golden + unknown_fields) == frame
    edge = replace(
        frame,
        seq_id=(1 << 64) - 1,
        log_id=1 << 63,
        service=-1,
        headers=(("type", "event"), ("trace", "追踪"), ("trace", "duplicate")),
    )
    encoded = encode_feishu_frame(edge)
    assert b"\x18" + b"\xff" * 9 + b"\x01" in encoded  # sign extension for int32
    assert decode_feishu_frame(encoded) == edge


@pytest.mark.parametrize(
    "wire",
    [
        b"",
        b"\x08\x80",
        b"\x08" + b"\xff" * 10,
        b"\x00",
        b"\x08\0\x10\0\x18\0\x20\0\x42\x10x",
        b"\x08\0\x10\0\x18\0\x20\0\x2a\x03\x0a\x01x",  # Header missing required value.
    ],
)
def test_feishu_codec_rejects_invalid_wire_frames(wire: bytes) -> None:
    with pytest.raises(ValueError):
        decode_feishu_frame(wire)


async def test_feishu_long_connection_pings_acknowledges_and_dispatches_before_handler_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="websockets.client")
    inbound: asyncio.Queue[InboundMessage] = asyncio.Queue()
    seen_pings: asyncio.Queue[FeishuFrame] = asyncio.Queue()
    ack_frames: asyncio.Queue[FeishuFrame] = asyncio.Queue()
    handler_cancelled = asyncio.Event()
    frame = FeishuFrame(
        seq_id=150,
        log_id=44,
        service=17,
        method=1,
        headers=(("type", "event"), ("message_id", "delivery"), ("trace_id", "trace")),
        payload_type="json",
        payload=_json(_feishu_event("ws-first", private=True)),
        log_id_new="log-new",
    )
    second = _json(
        _feishu_event(
            "ws-second",
            content={"text": "@_user_1  bonjour"},
            mentions=[{"id": {"open_id": "ou_bot"}}],
        )
    )
    part0 = replace(
        frame,
        seq_id=151,
        payload=second[:29],
        headers=(
            ("type", "event"),
            ("message_id", "split"),
            ("sum", "2"),
            ("seq", "0"),
        ),
    )
    part1 = replace(
        part0,
        seq_id=152,
        payload=second[29:],
        headers=(
            ("type", "event"),
            ("message_id", "split"),
            ("sum", "2"),
            ("seq", "1"),
        ),
    )

    async def receive(message: InboundMessage) -> None:
        inbound.put_nowait(message)
        try:
            await asyncio.Future()
        finally:
            handler_cancelled.set()

    async def gateway(socket: ServerConnection) -> None:
        seen_pings.put_nowait(decode_feishu_frame(await socket.recv()))
        await socket.send(b"\x08")  # Malformed frame must leave the connection usable.
        for outgoing in (frame, part1, part0):
            await socket.send(encode_feishu_frame(outgoing))
        async for packet in socket:
            received = decode_feishu_frame(packet)
            (seen_pings if received.method == 0 else ack_frames).put_nowait(received)

    async with serve(gateway, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "open.feishu.cn"
            if request.url.path != "/callback/ws/endpoint":
                return _feishu_auth(request)
            assert request.method == "POST" and request.headers["locale"] == "zh"
            assert "authorization" not in request.headers
            assert json.loads(request.content) == {
                "AppID": "feishu-app",
                "AppSecret": _FEISHU_SECRET,
            }
            return _ok(
                {
                    "code": 0,
                    "data": {
                        "URL": f"ws://127.0.0.1:{port}/ws?service_id=17&ticket=private-ws-ticket",
                        "ClientConfig": {"PingInterval": 0.03, "ReconnectInterval": 0.05},
                    },
                }
            )

        http = _MockHTTP(monkeypatch, respond)
        adapter = FeishuAdapter(_settings(tmp_path, FEISHU_MODE="long_connection"))
        adapter.set_inbound_handler(receive)
        try:
            await adapter.start()
            ping = FeishuFrame(service=17, headers=(("type", "ping"),))
            assert await _take(seen_pings) == ping
            assert await _take(ack_frames) == replace(frame, payload=b'{"code":200}')
            assert await _take(ack_frames) == replace(part0, payload=b'{"code":200}')
            private, group = await _take(inbound), await _take(inbound)
            assert private.message_id == "ws-first" and private.scope == ChatScope.PRIVATE
            assert group.message_id == "ws-second" and group.text == "bonjour"
            assert group.mentioned_bot and group.scope == ChatScope.GROUP
            assert await _take(seen_pings) == ping  # Keepalive continues while handlers await Muse.
            assert adapter.status().connected and ack_frames.empty()
            assert [r.url.path for r in http.requests] == [
                _FEISHU_TOKEN_PATH,
                _FEISHU_BOT_PATH,
                "/callback/ws/endpoint",
            ]
        finally:
            await adapter.stop()
    assert handler_cancelled.is_set() and not adapter.status().connected
    assert all(client.is_closed for client in http.clients)
    assert "private-ws-ticket" not in caplog.text and _FEISHU_SECRET not in caplog.text


async def test_feishu_webhook_challenge_verification_and_encrypted_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockHTTP(monkeypatch, _feishu_auth)
    adapter = FeishuAdapter(_settings(tmp_path, FEISHU_ENCRYPT_KEY=_ENCRYPT_KEY))
    events: asyncio.Queue[InboundMessage] = asyncio.Queue()
    adapter.set_inbound_handler(events.put)
    await adapter.start()
    try:
        assert adapter.status().connected
        assert adapter.status().detail == "Webhook 模式已就绪 (/webhooks/feishu)"
        challenge = {"type": "url_verification", "challenge": "answer", "token": _VERIFICATION}
        assert await adapter.handle_webhook(_json(challenge), {}) == (200, {"challenge": "answer"})
        assert await adapter.handle_webhook(_encrypt(challenge), {}) == (
            200,
            {"challenge": "answer"},
        )
        assert await adapter.handle_webhook(_json({**challenge, "token": "wrong"}), {}) == (
            401,
            {"error": "invalid token"},
        )
        wrong = _feishu_event("rejected")
        wrong["header"]["token"] = "wrong"
        assert await adapter.handle_webhook(_encrypt(wrong), {}) == (
            401,
            {"error": "invalid token"},
        )
        assert await adapter.handle_webhook(b'{"encrypt":"broken"}', {}) == (
            401,
            {"error": "invalid token"},
        )
        encrypted = _encrypt(_feishu_event("encrypted", private=True))
        signature = _feishu_signed(encrypted)
        assert await adapter.handle_webhook(encrypted + b" ", signature) == (
            401,
            {"error": "invalid signature"},
        )
        assert await adapter.handle_webhook(encrypted, signature) == (200, {"ok": True})
        assert await adapter.handle_webhook(_encrypt(_feishu_event("token-auth", private=True)), {}) == (
            401,
            {"error": "invalid signature"},
        )
        first = await _take(events)
        assert first.message_id == "encrypted" and "token" not in first.raw["header"]
        assert events.empty()
    finally:
        await adapter.stop()


async def test_feishu_webhook_with_encrypt_key_only_requires_signature_for_messages(
    tmp_path: Path,
) -> None:
    adapter = FeishuAdapter(
        _settings(tmp_path, FEISHU_ENCRYPT_KEY=_ENCRYPT_KEY, FEISHU_VERIFICATION_TOKEN="")
    )
    events: asyncio.Queue[InboundMessage] = asyncio.Queue()
    adapter.set_inbound_handler(events.put)
    encrypted = _encrypt(_feishu_event("encrypted", content={"text": "@_user_1 hello"}))
    try:
        challenge = _encrypt({"type": "url_verification", "challenge": "answer"})
        assert await adapter.handle_webhook(challenge, {}) == (200, {"challenge": "answer"})
        assert await adapter.handle_webhook(encrypted, {}) == (401, {"error": "invalid signature"})
        assert await adapter.handle_webhook(encrypted, _feishu_signed(encrypted)) == (
            200,
            {"ok": True},
        )
        received = await _take(events)
        assert (received.message_id, received.text, received.mentioned_bot) == (
            "encrypted",
            "hello",
            True,
        )
        assert events.empty()
    finally:
        await adapter.stop()


async def test_feishu_private_group_mentions_self_and_event_id_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockHTTP(monkeypatch, _feishu_auth)
    adapter = FeishuAdapter(_settings(tmp_path))
    events: asyncio.Queue[InboundMessage] = asyncio.Queue()
    adapter.set_inbound_handler(events.put)
    await adapter.start()
    try:
        target = _feishu_event(
            "group",
            content={"text": " @_user_1  please help "},
            mentions=[{"id": {"open_id": "ou_bot"}}],
            thread_id="omt_thread",
        )
        for event in (
            _feishu_event("private", private=True, sender_id={"user_id": "legacy-id"}),
            target,
            _feishu_event("group", event_id="different-event"),
            _feishu_event("duplicate-event", event_id="event-group"),
            _feishu_event("app", sender_type="app"),
            _feishu_event("self", sender_id={"open_id": "ou_bot"}),
            _feishu_event(
                "other",
                content={"text": "@_user_2  ask other"},
                mentions=[{"id": {"open_id": "ou_other"}}],
            ),
        ):
            assert await adapter.handle_webhook(_json(event), {}) == (200, {"ok": True})
        private, group, other = [await _take(events) for _ in range(3)]
        assert (
            private.channel,
            private.scope,
            private.chat_id,
            private.user_id,
            private.mentioned_bot,
        ) == (
            ChannelType.FEISHU,
            ChatScope.PRIVATE,
            "oc_private",
            "legacy-id",
            True,
        )
        assert (
            group.scope,
            group.chat_id,
            group.user_id,
            group.message_id,
            group.thread_id,
            group.text,
            group.mentioned_bot,
        ) == (
            ChatScope.GROUP,
            "oc_group",
            "ou_user",
            "group",
            "omt_thread",
            "please help",
            True,
        )
        assert (other.message_id, other.text, other.mentioned_bot) == ("other", "ask other", False)
        assert events.empty()
    finally:
        await adapter.stop()


async def test_feishu_post_and_binary_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "/resources/" not in request.url.path:
            return _feishu_auth(request)
        assert request.headers["authorization"] == "Bearer tenant-token" and request.method == "GET"
        key = request.url.path.rsplit("/", 1)[-1]
        if key.startswith("img"):
            assert request.url.params["type"] == "image"
            mime, name = "image/png", key + ".png"
        elif key == "recording":
            assert request.url.params["type"] == "file"
            mime, name = "audio/ogg", "voice.ogg"
        else:
            assert request.url.params["type"] == "file"
            mime, name = "application/octet-stream", "file.bin"
        return httpx.Response(
            200,
            content=key.encode(),
            headers={
                "content-type": mime,
                "content-disposition": f'attachment; filename="{name}"',
            },
        )

    http = _MockHTTP(monkeypatch, respond)
    adapter = FeishuAdapter(_settings(tmp_path))
    inbound: asyncio.Queue[InboundMessage] = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    await adapter.start()
    try:
        for msg in (
            _feishu_event(
                "post",
                message_type="post",
                content={
                    "zh_cn": {
                        "title": "标题",
                        "content": [
                            [
                                {"tag": "at", "user_id": "ou_bot"},
                                {"tag": "text", "text": "看看"},
                                {"tag": "a", "href": "https://example.org/", "text": "链接"},
                            ],
                            [{"tag": "img", "image_key": "img-inline"}],
                        ],
                    }
                },
            ),
            _feishu_event(
                "image", private=True, message_type="image", content={"image_key": "img-one"}
            ),
            _feishu_event(
                "audio", private=True, message_type="audio", content={"file_key": "recording"}
            ),
            _feishu_event(
                "document",
                private=True,
                message_type="file",
                content={"file_key": "document-key", "file_name": r"..\report.pdf"},
            ),
        ):
            assert (await adapter.handle_webhook(_json(msg), {}))[0] == 200
        messages = {
            message.message_id: message for message in [await _take(inbound) for _ in range(4)]
        }
        assert messages["post"].text == "标题\n看看链接" and messages["post"].mentioned_bot
        assert messages["audio"].is_voice_input
        for msg, key, kind, name in (
            ("post", "img-inline", AttachmentKind.IMAGE, "img-inline.png"),
            ("image", "img-one", AttachmentKind.IMAGE, "img-one.png"),
            ("audio", "recording", AttachmentKind.AUDIO, "voice.ogg"),
            ("document", "document-key", AttachmentKind.FILE, "report.pdf"),
        ):
            (attachment,) = messages[msg].attachments
            assert (attachment.kind, attachment.filename, attachment.source_ref) == (
                kind,
                name,
                key,
            )
            saved = Path(attachment.local_path)
            assert (
                saved.parent == adapter._settings.media_dir and saved.read_bytes() == key.encode()
            )
            assert any(
                r.url.path == f"{_FEISHU_MESSAGES}/{msg}/resources/{key}" for r in http.requests
            )
    finally:
        await adapter.stop()


def _multipart(request: httpx.Request) -> dict[str, bytes | str]:
    raw = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    message = BytesParser(policy=policy.default).parsebytes(raw)
    return {
        part.get_param("name", header="content-disposition"): (
            part.get_payload(decode=True) if part.get_filename() else part.get_content()
        )
        for part in message.iter_parts()
    }


async def test_feishu_lark_reply_push_upload_and_optional_reaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.larksuite.com"
        path = request.url.path
        if path in (_FEISHU_TOKEN_PATH, _FEISHU_BOT_PATH):
            return _feishu_auth(request)
        assert request.headers["authorization"] == "Bearer tenant-token"
        if path.endswith("/images"):
            assert _multipart(request) == {"image_type": "message", "image": b"image-content"}
            return _ok({"code": 0, "data": {"image_key": "img_uploaded"}})
        if path.endswith("/files"):
            assert _multipart(request) == {
                "file_type": "stream",
                "file_name": "notes.txt",
                "file": b"notes",
            }
            return _ok({"code": 0, "data": {"file_key": "file_uploaded"}})
        if path.endswith("/reactions"):
            return _ok({"code": 7 if "/rejected/" in path else 0})
        return _ok({"code": 0, "data": {"message_id": f"sent-{len(http.requests)}"}})

    http = _MockHTTP(monkeypatch, respond)
    adapter = FeishuAdapter(_settings(tmp_path, FEISHU_DOMAIN="lark"))
    local = tmp_path / "notes.txt"
    local.write_bytes(b"notes")
    long_text = "长" * 3810
    await adapter.start()
    try:
        result = await adapter.send(
            OutboundMessage(
                channel=ChannelType.FEISHU,
                chat_id="oc_group",
                scope=ChatScope.GROUP,
                thread_id="omt_thread",
                reply_to_message_id="om_original",
                text=long_text,
                attachments=[
                    Attachment(
                        kind=AttachmentKind.IMAGE,
                        filename="image.png",
                        data_b64=base64.b64encode(b"image-content").decode(),
                    ),
                    Attachment(kind=AttachmentKind.FILE, local_path=str(local)),
                ],
            )
        )
        assert result == "sent-3"
        for chat_id, scope in (
            ("oc_group", ChatScope.PRIVATE),
            ("ou_person", ChatScope.GROUP),
            ("on_union", ChatScope.PRIVATE),
            ("other-group", ChatScope.GROUP),
            ("other-person", ChatScope.PRIVATE),
        ):
            await adapter.send(
                OutboundMessage(
                    channel=ChannelType.FEISHU, chat_id=chat_id, scope=scope, text="notification"
                )
            )
        for emoji in ("👀", "👍", "😢"):
            assert await adapter.set_reaction("oc_group", "om_original", emoji)
        assert not await adapter.set_reaction("oc_group", "rejected", "👀")
        assert not await adapter.set_reaction("oc_group", "om_original", None)
    finally:
        await adapter.stop()

    replies = [
        json.loads(r.content)
        for r in http.requests
        if r.url.path == f"{_FEISHU_MESSAGES}/om_original/reply"
    ]
    assert [reply["msg_type"] for reply in replies] == ["text", "text", "image", "file"]
    assert all(reply["reply_in_thread"] is True and "receive_id" not in reply for reply in replies)
    chunks = [json.loads(reply["content"])["text"] for reply in replies[:2]]
    assert "".join(chunks) == long_text and max(map(len, chunks)) == 3800
    assert [json.loads(reply["content"]) for reply in replies[2:]] == [
        {"image_key": "img_uploaded"},
        {"file_key": "file_uploaded"},
    ]
    proactive = [
        (r.url.params["receive_id_type"], json.loads(r.content)["receive_id"])
        for r in http.requests
        if r.url.path == _FEISHU_MESSAGES
    ]
    assert proactive == [
        ("chat_id", "oc_group"),
        ("open_id", "ou_person"),
        ("union_id", "on_union"),
        ("chat_id", "other-group"),
        ("open_id", "other-person"),
    ]
    reactions = [
        json.loads(r.content)["reaction_type"]["emoji_type"]
        for r in http.requests
        if "/om_original/reactions" in r.url.path
    ]
    assert reactions == ["EYES", "THUMBSUP", "CRY"]


@pytest.mark.parametrize("adapter_class", [QQBotAdapter, FeishuAdapter])
async def test_proxy_only_blocks_http_and_websocket_without_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter_class: type[QQBotAdapter] | type[FeishuAdapter],
) -> None:
    settings = _settings(tmp_path, PROXY_ENABLED=True, PROXY_ONLY=True, NO_PROXY="*")
    adapter = adapter_class(settings)
    denied = Mock(side_effect=AssertionError("Unexpected transport construction"))
    monkeypatch.setattr(httpx, "AsyncClient", denied)
    monkeypatch.setattr(qq_bot.websockets, "connect", denied)
    try:
        await adapter.start()
        assert not adapter.status().connected and "仅走代理" in adapter.status().detail
        with pytest.raises(ProxyRequiredError):
            await adapter.send(
                OutboundMessage(channel=adapter.channel_type, chat_id="external", text="hi")
            )
        with pytest.raises(ProxyRequiredError):
            if isinstance(adapter, QQBotAdapter):
                await adapter._run_gateway("wss://gateway.example.org/ws", "QQBot token")
            else:
                await adapter._run_long_connection("wss://gateway.example.org/ws?service_id=10")
        denied.assert_not_called()
    finally:
        await adapter.stop()


@pytest.mark.parametrize("adapter_class", [QQBotAdapter, FeishuAdapter])
async def test_websocket_receives_resolved_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter_class: type[QQBotAdapter] | type[FeishuAdapter],
) -> None:
    class ConnectionIntercepted(Exception):
        pass

    proxy = "http://user:password@proxy.example:3128"
    settings = _settings(tmp_path, PROXY_ENABLED=True, PROXY_ONLY=True, HTTPS_PROXY=proxy)
    adapter = adapter_class(settings)
    connect = Mock(side_effect=ConnectionIntercepted)
    monkeypatch.setattr(qq_bot.websockets, "connect", connect)
    url = "wss://gateway.example.org/ws?service_id=10"
    with pytest.raises(ConnectionIntercepted):
        if isinstance(adapter, QQBotAdapter):
            await adapter._run_gateway(url, "QQBot token")
        else:
            await adapter._run_long_connection(url)
    assert connect.call_args.args == (url,)
    assert connect.call_args.kwargs["proxy"] == proxy


@pytest.mark.parametrize("adapter_class", [QQBotAdapter, FeishuAdapter])
async def test_missing_socks_websocket_dependency_reports_block_and_never_dials_direct(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter_class: type[QQBotAdapter] | type[FeishuAdapter],
) -> None:
    url = "wss://gateway.example.org/ws?service_id=10"
    proxy = "socks5h://username:proxy-secret@proxy.example:1080"
    settings = _settings(
        tmp_path,
        PROXY_ENABLED=True,
        PROXY_ONLY=True,
        HTTPS_PROXY=proxy,
        QQ_BOT_MODE="websocket",
        FEISHU_MODE="long_connection",
    )
    attempted = asyncio.Event()

    def connect(*args: Any, **kwargs: Any) -> None:
        assert args == (url,) and kwargs["proxy"] == proxy
        attempted.set()
        raise ImportError("connecting through a SOCKS proxy requires python-socks")

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gateway/bot":
            return _ok({"url": url})
        if request.url.path == "/callback/ws/endpoint":
            return _ok({"code": 0, "data": {"URL": url}})
        return _qq_auth(request) if request.url.path == _QQ_TOKEN_PATH else _feishu_auth(request)

    _MockHTTP(monkeypatch, respond)
    dial = Mock(side_effect=connect)
    monkeypatch.setattr(qq_bot.websockets, "connect", dial)
    adapter = adapter_class(settings)
    try:
        await adapter.start()
        await asyncio.wait_for(attempted.wait(), 5)
        assert not adapter.status().connected
        assert "python-socks[asyncio]" in adapter.status().detail
        assert "proxy-secret" not in adapter.status().detail
        assert dial.call_count == 1
    finally:
        await adapter.stop()


@pytest.mark.parametrize("adapter_class", [QQBotAdapter, FeishuAdapter])
async def test_startup_status_and_logs_omit_upstream_response_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    adapter_class: type[QQBotAdapter] | type[FeishuAdapter],
) -> None:
    marker = f"{_QQ_SECRET} {_FEISHU_SECRET} qq-access-token tenant-token"
    _MockHTTP(monkeypatch, lambda _: httpx.Response(403, json={"message": marker}))
    adapter = adapter_class(_settings(tmp_path))
    try:
        await adapter.start()
        assert not adapter.status().connected and "HTTP 403" in adapter.status().detail
        for secret in (_QQ_SECRET, _FEISHU_SECRET, "qq-access-token", "tenant-token"):
            assert secret not in adapter.status().detail and secret not in caplog.text
    finally:
        await adapter.stop()
