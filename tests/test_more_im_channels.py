"""Tests for the 5 newly added IM adapters (WeCom, Slack, Matrix, WhatsApp, LINE) and Docker/installer config."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import struct
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient

from muse_connect.channels.line import LineAdapter, verify_line_signature
from muse_connect.channels.matrix import MatrixAdapter
from muse_connect.channels.slack import SlackAdapter
from muse_connect.channels.wecom import WeComAdapter, decrypt_wecom_payload, verify_wecom_signature
from muse_connect.channels.whatsapp import WhatsAppAdapter, verify_whatsapp_signature
from muse_connect.core.push import normalize_push_route, parse_env_routes
from muse_connect.main import build_runtime
from muse_connect.models import ChannelType, ChatScope, InboundMessage, OutboundMessage
from tests.test_router import isolated_settings

_AES_KEY_RAW = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii").rstrip("=")


def _encrypt_wecom(aes_key_43: str, corp_id: str, plaintext: bytes) -> str:
    key = base64.b64decode(aes_key_43 + "=")
    raw = b"0123456789abcdef" + struct.pack("!I", len(plaintext)) + plaintext + corp_id.encode("utf-8")
    pad = 32 - (len(raw) % 32)
    padded = raw + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return base64.b64encode(enc.update(padded) + enc.finalize()).decode("ascii")


def _wecom_sig(token: str, ts: str, nonce: str, encrypt: str) -> str:
    return hashlib.sha1("".join(sorted([token, ts, nonce, encrypt])).encode("utf-8")).hexdigest()


async def test_wecom_crypto_webhook_verify_inbound_and_send(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        WECOM_ENABLED=True,
        WECOM_CORP_ID="ww-corp-01",
        WECOM_AGENT_ID="1000002",
        WECOM_SECRET="sec-wecom",
        WECOM_TOKEN="tok-wecom",
        WECOM_ENCODING_AES_KEY=_AES_KEY_RAW,
    )
    adapter = WeComAdapter(cfg)
    received: list[InboundMessage] = []

    async def on_msg(msg: InboundMessage) -> None:
        received.append(msg)

    adapter.set_inbound_handler(on_msg)

    echostr_enc = _encrypt_wecom(_AES_KEY_RAW, "ww-corp-01", b"echo-challenge-123")
    sig = _wecom_sig("tok-wecom", "1700000000", "nonce1", echostr_enc)
    assert verify_wecom_signature("tok-wecom", "1700000000", "nonce1", echostr_enc, sig)
    assert decrypt_wecom_payload(_AES_KEY_RAW, "ww-corp-01", echostr_enc) == b"echo-challenge-123"

    code, plain = await adapter.handle_webhook_verify(
        {"msg_signature": sig, "timestamp": "1700000000", "nonce": "nonce1", "echostr": echostr_enc}
    )
    assert code == 200 and plain == "echo-challenge-123"

    bad_code, _ = await adapter.handle_webhook_verify(
        {"msg_signature": "bad", "timestamp": "1700000000", "nonce": "nonce1", "echostr": echostr_enc}
    )
    assert bad_code == 403

    inner_xml = (
        b"<xml><ToUserName><![CDATA[ww-corp-01]]></ToUserName>"
        b"<FromUserName><![CDATA[zhangsan]]></FromUserName>"
        b"<MsgType><![CDATA[text]]></MsgType>"
        b"<Content><![CDATA[hello muse]]></Content>"
        b"<MsgId>99887766</MsgId></xml>"
    )
    enc_msg = _encrypt_wecom(_AES_KEY_RAW, "ww-corp-01", inner_xml)
    outer_xml = f"<xml><Encrypt><![CDATA[{enc_msg}]]></Encrypt></xml>".encode()
    msg_sig = _wecom_sig("tok-wecom", "1700000001", "nonce2", enc_msg)

    post_code, post_body = await adapter.handle_webhook(
        outer_xml,
        {},
        {"msg_signature": msg_sig, "timestamp": "1700000001", "nonce": "nonce2"},
    )
    assert post_code == 200 and post_body == "success"
    # Wait for background dispatch task
    if adapter._inbound_tasks:
        await next(iter(adapter._inbound_tasks))
    assert len(received) == 1
    assert received[0].channel == ChannelType.WECOM
    assert received[0].user_id == "zhangsan" and received[0].text == "hello muse"

    # Duplicate MsgId is ignored
    await adapter.handle_webhook(
        outer_xml,
        {},
        {"msg_signature": msg_sig, "timestamp": "1700000001", "nonce": "nonce2"},
    )
    assert len(received) == 1

    # Reject XXE payload
    xxe_code, _ = await adapter.handle_webhook(b"<!DOCTYPE foo><xml/>", {}, {})
    assert xxe_code == 400

    # Active send (private + group)
    posted: list[tuple[str, dict]] = []

    async def fake_post(path: str, payload: dict) -> dict:
        posted.append((path, payload))
        return {"errcode": 0, "msgid": "m-1"}

    adapter._post_json = fake_post  # type: ignore[method-assign]
    # Group callbacks visible to the self-built app must not be dropped as unmentioned.
    group_xml = (
        b"<xml><ToUserName><![CDATA[ww-corp-01]]></ToUserName>"
        b"<FromUserName><![CDATA[zhangsan]]></FromUserName>"
        b"<ChatId><![CDATA[group-chat-1]]></ChatId>"
        b"<MsgType><![CDATA[text]]></MsgType>"
        b"<Content><![CDATA[group hello]]></Content>"
        b"<MsgId>11223344</MsgId></xml>"
    )
    group_enc = _encrypt_wecom(_AES_KEY_RAW, "ww-corp-01", group_xml)
    group_outer = f"<xml><Encrypt><![CDATA[{group_enc}]]></Encrypt></xml>".encode()
    group_sig = _wecom_sig("tok-wecom", "1700000002", "nonce3", group_enc)
    await adapter.handle_webhook(
        group_outer,
        {},
        {"msg_signature": group_sig, "timestamp": "1700000002", "nonce": "nonce3"},
    )
    if adapter._inbound_tasks:
        await next(iter(adapter._inbound_tasks))
    assert received[-1].scope == ChatScope.GROUP and received[-1].mentioned_bot is True
    sent_id = await adapter.send(
        OutboundMessage(channel=ChannelType.WECOM, chat_id="zhangsan", scope=ChatScope.PRIVATE, text="hi")
    )
    assert sent_id == "m-1"
    assert posted[-1] == (
        "/message/send",
        {"touser": "zhangsan", "agentid": 1000002, "msgtype": "text", "text": {"content": "hi"}},
    )
    await adapter.send(
        OutboundMessage(channel=ChannelType.WECOM, chat_id="chat-grp-1", scope=ChatScope.GROUP, text="team")
    )
    assert posted[-1][0] == "/appchat/send" and posted[-1][1]["chatid"] == "chat-grp-1"
    await adapter.stop()


async def test_slack_proxy_resolution_redirect_upload_and_split_fallback(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        SLACK_ENABLED=True,
        SLACK_BOT_TOKEN="xoxb-test-token",
        SLACK_APP_TOKEN="xapp-test-token",
    )
    adapter = SlackAdapter(cfg)
    requested: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        if request.url.host == "files.slack.com":
            return httpx.Response(
                302,
                headers={"location": "https://cdn.example.test/private/file.txt"},
            )
        if request.url.host == "cdn.example.test":
            return httpx.Response(200, content=b"slack-file", headers={"content-type": "text/plain"})
        if request.url.path.endswith("/files.getUploadURLExternal"):
            return httpx.Response(200, json={"ok": True, "upload_url": "https://upload.example.test/u", "file_id": "F1"})
        if request.url.host == "upload.example.test":
            return httpx.Response(500)
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    clients: list[httpx.AsyncClient] = []
    factory_calls: list[dict] = []

    def client_factory(**kwargs):
        factory_calls.append(kwargs)
        kwargs.pop("proxy", None)
        client = real_client(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    old_factory = httpx.AsyncClient
    httpx.AsyncClient = client_factory
    try:
        # resolve() must be used instead of the removed resolve_proxy() method.
        assert adapter._proxy_manager.resolve("slack", target_url="wss://wss.slack.com/") is None
        attachment = await adapter._download_file(
            {
                "url_private_download": "https://files.slack.com/files-private/report.txt",
                "name": "report.txt",
                "mimetype": "text/plain",
            }
        )
        assert attachment is not None and attachment.local_path is not None
        assert Path(attachment.local_path).parent == cfg.media_dir
        assert Path(attachment.local_path).read_bytes() == b"slack-file"
        first_request, redirect_request = requested[0], requested[1]
        assert first_request.headers["authorization"] == "Bearer xoxb-test-token"
        assert "authorization" not in redirect_request.headers

        completed: list[str] = []

        async def fake_api(method: str, *, payload=None, token=None, http_method="POST"):
            if method == "files.completeUploadExternal":
                completed.append(method)
                return {"ok": True}
            if method == "files.getUploadURLExternal":
                return {
                    "ok": True,
                    "upload_url": "https://upload.example.test/u",
                    "file_id": "F1",
                }
            return {"ok": True}

        adapter._api = fake_api  # type: ignore[method-assign]
        await adapter._upload_file("C1", attachment, None)
        assert completed == []
        # Long unbroken text falls back to hard slicing when split_message rejects it.
        from muse_connect.channels import slack as slack_module

        chunks = slack_module._split_text("x" * 100, 30)
        assert [len(chunk) for chunk in chunks] == [30, 30, 30, 10]
    finally:
        httpx.AsyncClient = old_factory
        for client in clients:
            await client.aclose()
        await adapter.stop()


async def test_slack_without_ws_proxy_support_blocks_configured_proxy(tmp_path, monkeypatch):
    from muse_connect.channels import slack as slack_module

    cfg = isolated_settings(
        tmp_path,
        SLACK_ENABLED=True,
        SLACK_BOT_TOKEN="xoxb-test",
        SLACK_APP_TOKEN="xapp-test",
        HTTPS_PROXY="http://proxy.local:8080",
    )
    adapter = SlackAdapter(cfg)

    async def fake_api(method: str, *, payload=None, token=None, http_method="POST"):
        if method == "auth.test":
            return {"ok": True, "user_id": "U_BOT", "user": "bot"}
        return {"ok": True, "url": "wss://wss.slack.com/link"}

    async def stop_sleep(_delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "_api", fake_api)
    monkeypatch.setattr(slack_module, "_WS_SUPPORTS_PROXY", False)
    monkeypatch.setattr(slack_module.asyncio, "sleep", stop_sleep)
    with pytest.raises(asyncio.CancelledError):
        await adapter._run_socket()
    assert "不支持 WebSocket 代理" in (adapter._last_error or "")
    await adapter.stop()


async def test_five_new_channels_store_attachments_in_media_root(tmp_path):
    from muse_connect.channels.wecom import WeComAdapter
    from muse_connect.models import Attachment, AttachmentKind
    from muse_connect.web.app import _attachment_json

    AES = _AES_KEY_RAW
    received: dict[str, Attachment] = {}
    created: list[httpx.AsyncClient] = []

    def client_for(handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        created.append(client)
        return lambda _url: client

    # WeCom
    wecom_cfg = isolated_settings(tmp_path / "wecom", WECOM_SECRET="s", WECOM_TOKEN="t", WECOM_ENCODING_AES_KEY=AES, WECOM_CORP_ID="c", WECOM_AGENT_ID="100")
    wecom = WeComAdapter(wecom_cfg)
    wecom._get_access_token = AsyncMock(return_value="tok")  # type: ignore[method-assign]
    wecom._client_for = client_for(  # type: ignore[method-assign]
        lambda request: httpx.Response(200, content=b"wav", headers={"content-type": "audio/amr"})
    )
    received["wecom"] = await wecom._download_media("m1", AttachmentKind.VOICE, ".amr")
    await wecom.stop()

    # Slack
    slack_cfg = isolated_settings(tmp_path / "slack", SLACK_ENABLED=True, SLACK_BOT_TOKEN="xoxb-test", SLACK_APP_TOKEN="xapp")
    slack = SlackAdapter(slack_cfg)
    slack._client_for = client_for(  # type: ignore[method-assign]
        lambda request: httpx.Response(200, content=b"slack", headers={"content-type": "text/plain"})
    )
    received["slack"] = await slack._download_file(
        {"url_private_download": "https://files.slack.com/files/f.txt", "name": "f.txt", "mimetype": "text/plain"}
    )
    await slack.stop()

    # Matrix
    matrix_cfg = isolated_settings(tmp_path / "matrix", MATRIX_ENABLED=True, MATRIX_ACCESS_TOKEN="tok", MATRIX_USER_ID="@muse:x")
    matrix = MatrixAdapter(matrix_cfg)
    matrix._client_for = client_for(  # type: ignore[method-assign]
        lambda request: httpx.Response(200, content=b"matrix", headers={"content-type": "text/plain"})
    )
    received["matrix"] = await matrix._download_mxc("mxc://srv/id", AttachmentKind.FILE, "f.txt", "text/plain")
    await matrix.stop()

    # WhatsApp
    wa_cfg = isolated_settings(tmp_path / "wa", WHATSAPP_ENABLED=True, WHATSAPP_ACCESS_TOKEN="wa", WHATSAPP_PHONE_NUMBER_ID="1", WHATSAPP_APP_SECRET="sec")
    wa = WhatsAppAdapter(wa_cfg)
    wa._client_for = client_for(  # type: ignore[method-assign]
        lambda request: httpx.Response(200, json={"url": "https://cdn.example/media"})
        if request.url.path.endswith("/mid")
        else httpx.Response(200, content=b"wa", headers={"content-type": "image/png"})
    )
    received["whatsapp"] = await wa._download_media("mid", AttachmentKind.IMAGE, "a.png", "image/png")
    await wa.stop()

    # LINE
    line_cfg = isolated_settings(tmp_path / "line", LINE_ENABLED=True, LINE_CHANNEL_ACCESS_TOKEN="tok", LINE_CHANNEL_SECRET="sec")
    line = LineAdapter(line_cfg)
    line._client_for = client_for(  # type: ignore[method-assign]
        lambda request: httpx.Response(200, content=b"line", headers={"content-type": "image/png"})
    )
    received["line"] = await line._download_media("mid", AttachmentKind.IMAGE, "a.png")
    await line.stop()

    prefixes = {"wecom": "wecom_", "slack": "slack_", "matrix": "matrix_", "whatsapp": "whatsapp_", "line": "line_"}
    for name, attachment in received.items():
        assert attachment is not None, name
        path = Path(attachment.local_path)
        cfg_ref = {
            "wecom": wecom_cfg,
            "slack": slack_cfg,
            "matrix": matrix_cfg,
            "whatsapp": wa_cfg,
            "line": line_cfg,
        }[name]
        assert path.parent == cfg_ref.media_dir.resolve()
        assert path.name.startswith(prefixes[name])
        public = _attachment_json(attachment, cfg_ref.media_dir.resolve())
        assert public["url"] == f"/api/media/{path.name}"
    for client in created:
        await client.aclose()


async def test_wecom_voice_conversion_fallback_and_httpx_query_redaction(
    tmp_path, monkeypatch, caplog
):
    from muse_connect.channels import wecom as wecom_module
    from muse_connect.models import Attachment, AttachmentKind

    cfg = isolated_settings(
        tmp_path,
        WECOM_ENABLED=True,
        WECOM_SECRET="wecom-secret-marker",
        WECOM_TOKEN="wecom-token",
        WECOM_ENCODING_AES_KEY=_AES_KEY_RAW,
        WECOM_CORP_ID="ww-corp-01",
        WECOM_AGENT_ID="1000002",
    )
    adapter = WeComAdapter(cfg)
    source = tmp_path / "voice.ogg"
    source.write_bytes(b"ogg-bytes")
    attachment = Attachment(kind=AttachmentKind.VOICE, filename="voice.ogg", local_path=str(source))

    seen_urls: list[httpx.URL] = []

    class FakeClient:
        async def post(self, url, **kwargs):
            seen_urls.append(httpx.URL(url))
            return httpx.Response(200, json={"errcode": 0, "media_id": "media-1"})

    adapter._client_for = lambda _url: FakeClient()  # type: ignore[method-assign]
    adapter._get_access_token = AsyncMock(return_value="access-token-marker")  # type: ignore[method-assign]

    async def converted(src: Path, ext: str, *, output_dir: Path | None = None) -> Path:
        dest = (output_dir or src.parent) / f"{src.stem}.{ext}"
        dest.write_bytes(b"amr-bytes")
        return dest

    monkeypatch.setattr(wecom_module, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(wecom_module, "convert_audio", converted)
    assert await adapter._upload_media(attachment) == ("voice", "media-1")
    assert "type=voice" in str(seen_urls[-1])

    monkeypatch.setattr(wecom_module, "ffmpeg_available", lambda: False)
    assert await adapter._upload_media(attachment) == ("file", "media-1")
    assert "type=file" in str(seen_urls[-1])

    caplog.set_level(logging.INFO, logger="httpx")
    logging.getLogger("httpx").info(
        "HTTP Request: GET %s",
        httpx.URL(
            "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
            "?corpid=c&corpsecret=topsecret&access_token=token-marker"
        ),
    )
    assert "topsecret" not in caplog.text
    assert "token-marker" not in caplog.text
    assert "[REDACTED]" in caplog.text
    await adapter.stop()


async def test_slack_socket_events_dedup_threads_and_send(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        SLACK_ENABLED=True,
        SLACK_BOT_TOKEN="xoxb-test-token",
        SLACK_APP_TOKEN="xapp-test-token",
    )
    adapter = SlackAdapter(cfg)
    adapter.bot_user_id = "U_BOT"
    received: list[InboundMessage] = []
    adapter.set_inbound_handler(AsyncMock(side_effect=received.append))

    # Channel mention + duplicate message event sharing ts
    ev = {
        "event": {
            "type": "app_mention",
            "user": "U123",
            "channel": "C999",
            "ts": "1700000000.000100",
            "thread_ts": "1700000000.000001",
            "text": "<@U_BOT> 总结一下进度",
        }
    }
    await adapter._handle_event_payload(ev)
    await adapter._handle_event_payload(
        {"event": {**ev["event"], "type": "message"}}
    )
    # Self message ignored
    await adapter._handle_event_payload(
        {"event": {**ev["event"], "ts": "1700000000.000200", "user": "U_BOT"}}
    )
    assert len(received) == 1
    assert received[0].scope == ChatScope.GROUP
    assert received[0].mentioned_bot is True
    assert received[0].thread_id == "1700000000.000001"
    assert received[0].text == "总结一下进度"

    # Outbound DM to Slack User ID opens DM channel first
    calls: list[tuple[str, dict]] = []

    async def fake_api(method: str, *, payload=None, **_kwargs):
        calls.append((method, payload or {}))
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D_OPENED"}}
        return {"ok": True, "ts": "1700000001.000100"}

    adapter._api = fake_api  # type: ignore[method-assign]
    ts = await adapter.send(
        OutboundMessage(
            channel=ChannelType.SLACK,
            chat_id="U123",
            scope=ChatScope.PRIVATE,
            text="你好",
        )
    )
    assert ts == "1700000001.000100"
    assert calls[0] == ("conversations.open", {"users": "U123"})
    assert calls[1] == ("chat.postMessage", {"channel": "D_OPENED", "text": "你好"})
    await adapter.stop()


async def test_matrix_events_send_and_colon_push_routes(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        MATRIX_ENABLED=True,
        MATRIX_HOMESERVER="https://matrix.example.org",
        MATRIX_USER_ID="@muse:matrix.example.org",
        MATRIX_ACCESS_TOKEN="syt_test_token",
    )
    adapter = MatrixAdapter(cfg)
    adapter._resolved_user_id = "@muse:matrix.example.org"
    received: list[InboundMessage] = []
    adapter.set_inbound_handler(AsyncMock(side_effect=received.append))

    await adapter._handle_room_event(
        "!room1:matrix.example.org",
        {
            "type": "m.room.message",
            "event_id": "$ev1",
            "sender": "@alice:matrix.example.org",
            "content": {"msgtype": "m.text", "body": "@muse:matrix.example.org 查一下任务"},
        },
        member_count=5,
    )
    assert len(received) == 1
    assert received[0].scope == ChatScope.GROUP
    assert received[0].mentioned_bot is True
    assert received[0].text == "查一下任务"

    # Send to room
    sent_calls: list[tuple[str, str, dict]] = []

    async def fake_api(method: str, path: str, *, json_body=None, **_kwargs):
        sent_calls.append((method, path, json_body or {}))
        return {"event_id": "$out1"}

    adapter._api = fake_api  # type: ignore[method-assign]
    out_id = await adapter.send(
        OutboundMessage(
            channel=ChannelType.MATRIX,
            chat_id="!room1:matrix.example.org",
            scope=ChatScope.GROUP,
            text="收到",
        )
    )
    assert out_id == "$out1"
    assert sent_calls[0][0] == "PUT" and "%21room1%3Amatrix.example.org" in sent_calls[0][1]

    # Push routes with colons in Matrix room/user IDs
    route = normalize_push_route(
        {"channel": "matrix", "scope": "group", "chat_id": "!room1:matrix.example.org"}
    )
    assert route.route_id == "matrix:group:!room1:matrix.example.org"
    parsed = parse_env_routes(
        "matrix:group:!room1:matrix.example.org,slack:group:C123:topic:1700.123"
    )
    assert [(r.channel, r.chat_id, r.thread_id) for r in parsed] == [
        (ChannelType.MATRIX, "!room1:matrix.example.org", None),
        (ChannelType.SLACK, "C123", "1700.123"),
    ]
    await adapter.stop()


async def test_whatsapp_webhook_verify_signature_inbound_and_send(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        WHATSAPP_ENABLED=True,
        WHATSAPP_PHONE_NUMBER_ID="10998877",
        WHATSAPP_ACCESS_TOKEN="wa-access",
        WHATSAPP_VERIFY_TOKEN="wa-verify",
        WHATSAPP_APP_SECRET="wa-secret",
    )
    adapter = WhatsAppAdapter(cfg)
    received: list[InboundMessage] = []
    adapter.set_inbound_handler(AsyncMock(side_effect=received.append))

    code, challenge = await adapter.handle_webhook_verify(
        {"hub.mode": "subscribe", "hub.verify_token": "wa-verify", "hub.challenge": "9911"}
    )
    assert code == 200 and challenge == "9911"
    bad_code, _ = await adapter.handle_webhook_verify(
        {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "9911"}
    )
    assert bad_code == 403

    raw = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "contacts": [{"wa_id": "8613800138000", "profile": {"name": "Alice"}}],
                                "messages": [
                                    {
                                        "id": "wamid.1",
                                        "from": "8613800138000",
                                        "type": "text",
                                        "text": {"body": "ping whatsapp"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(b"wa-secret", raw, hashlib.sha256).hexdigest()
    assert verify_whatsapp_signature("wa-secret", raw, sig)

    unconfigured = WhatsAppAdapter(
        isolated_settings(
            tmp_path / "unconfigured",
            WHATSAPP_ENABLED=True,
            WHATSAPP_PHONE_NUMBER_ID="10998877",
            WHATSAPP_ACCESS_TOKEN="wa-access",
            WHATSAPP_VERIFY_TOKEN="wa-verify",
            WHATSAPP_APP_SECRET="",
        )
    )
    blocked, _ = await unconfigured.handle_webhook(raw, {"X-Hub-Signature-256": sig})
    assert blocked == 403
    await unconfigured.stop()

    deny_code, _ = await adapter.handle_webhook(raw, {"X-Hub-Signature-256": "sha256=0000"})
    assert deny_code == 403

    ok_code, _ = await adapter.handle_webhook(raw, {"X-Hub-Signature-256": sig})
    assert ok_code == 200
    if adapter._inbound_tasks:
        await next(iter(adapter._inbound_tasks))
    assert len(received) == 1
    assert received[0].user_id == "8613800138000" and received[0].text == "ping whatsapp"

    sent_payloads: list[dict] = []

    async def fake_send_graph(payload: dict) -> str:
        sent_payloads.append(payload)
        return "wamid.out1"

    adapter._send_graph = fake_send_graph  # type: ignore[method-assign]
    out_id = await adapter.send(
        OutboundMessage(channel=ChannelType.WHATSAPP, chat_id="8613800138000", text="pong")
    )
    assert out_id == "wamid.out1" and sent_payloads[0]["text"]["body"] == "pong"
    await adapter.stop()


async def test_line_webhook_signature_reply_and_push_fallback(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        LINE_ENABLED=True,
        LINE_CHANNEL_ACCESS_TOKEN="line-access-token",
        LINE_CHANNEL_SECRET="line-secret-key",
    )
    adapter = LineAdapter(cfg)
    received: list[InboundMessage] = []
    adapter.set_inbound_handler(AsyncMock(side_effect=received.append))

    raw = json.dumps(
        {
            "events": [
                {
                    "type": "message",
                    "webhookEventId": "evt-line-1",
                    "replyToken": "rtok-12345",
                    "source": {"type": "group", "groupId": "G_100", "userId": "U_200"},
                    "message": {
                        "id": "m-line-1",
                        "type": "text",
                        "text": "@Muse 你好",
                        "mention": {"mentionees": [{"isSelf": True}]},
                    },
                }
            ]
        }
    ).encode("utf-8")
    sig = base64.b64encode(hmac.new(b"line-secret-key", raw, hashlib.sha256).digest()).decode("ascii")
    assert verify_line_signature("line-secret-key", raw, sig)

    assert (await adapter.handle_webhook(raw, {"X-Line-Signature": "bad"}))[0] == 403
    assert (await adapter.handle_webhook(raw, {"X-Line-Signature": sig}))[0] == 200
    if adapter._inbound_tasks:
        await next(iter(adapter._inbound_tasks))
    assert len(received) == 1
    assert received[0].scope == ChatScope.GROUP and received[0].chat_id == "G_100"
    assert received[0].mentioned_bot is True

    # First send uses cached replyToken via /message/reply; second falls back to /message/push
    urls: list[str] = []
    sent_messages: list[dict] = []
    fake_client = MagicMock(spec=httpx.AsyncClient)

    async def fake_post(url: str, **kwargs):
        urls.append(url)
        sent_messages.append(kwargs.get("json", {}))
        resp = MagicMock()
        resp.is_success = True
        resp.status_code = 200
        return resp

    fake_client.post = fake_post
    adapter._client_for = lambda _u: fake_client  # type: ignore[method-assign]
    from muse_connect.models import Attachment

    sent_messages.clear()
    await adapter.send(
        OutboundMessage(
            channel=ChannelType.LINE,
            chat_id="G_100",
            scope=ChatScope.GROUP,
            attachments=[Attachment(kind="audio", filename="voice.mp3", local_path="/tmp/voice.mp3")],
        )
    )
    assert sent_messages and "无法直接发送本地附件" in sent_messages[-1]["messages"][0]["text"]
    urls.clear()
    sent_messages.clear()
    adapter._store_reply_token("G_100", "rtok-second")
    await adapter.send(OutboundMessage(channel=ChannelType.LINE, chat_id="G_100", scope=ChatScope.GROUP, text="r1"))
    await adapter.send(OutboundMessage(channel=ChannelType.LINE, chat_id="G_100", scope=ChatScope.GROUP, text="r2"))
    assert urls[0].endswith("/message/reply") and urls[1].endswith("/message/push")
    await adapter.stop()


def test_web_app_exposes_new_webhook_routes_and_dockerfile_has_optional_ffmpeg(tmp_path):
    cfg = isolated_settings(tmp_path, ADMIN_TOKEN="local-test")
    app = build_runtime(cfg)
    with TestClient(app) as client:
        # Unenabled channels return 404 cleanly
        assert client.get("/webhooks/wecom").status_code == 404
        assert client.post("/webhooks/wecom").status_code == 404
        assert client.get("/webhooks/whatsapp").status_code == 404
        assert client.post("/webhooks/whatsapp").status_code == 404
        assert client.post("/webhooks/line").status_code == 404
        app.state.context.channels.register(WhatsAppAdapter(cfg))
        oversized = client.post(
            "/webhooks/whatsapp",
            content=b"x" * (2 * 1024 * 1024 + 1),
            headers={"Authorization": "Bearer local-test"},
        )
        assert oversized.status_code == 413

    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG INSTALL_FFMPEG=false" in dockerfile
    release_yml = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "INSTALL_FFMPEG=${{ matrix.install_ffmpeg }}" in release_yml
    assert "-ffmpeg" in release_yml
    install_sh = (root / "install.sh").read_bytes()
    assert b"\r" not in install_sh and b"MUSE_CONNECT_IMAGE_TAG" in install_sh
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "MUSE_CONNECT_IMAGE:-ghcr.io/znc15/museconnect" in compose


def test_install_script_env_roundtrip_is_idempotent_for_special_tokens(tmp_path):
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None or os.name == "nt":
        pytest.skip("bash roundtrip test requires POSIX bash")
    root = Path(__file__).resolve().parents[1]
    token = "pa'$word\"tail"
    env_dir = tmp_path / "install"
    base = [
        bash,
        str(root / "install.sh"),
        "--dir",
        str(env_dir),
        "--port",
        "9095",
        "--no-browser",
        "--yes",
        "--dry-run",
    ]
    first = subprocess.run(
        [*base, "--token", token],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert first.returncode == 0
    first_line = next(
        line for line in (env_dir / ".env").read_text(encoding="utf-8").splitlines()
        if line.startswith("ADMIN_TOKEN=")
    )
    second = subprocess.run(base, cwd=root, capture_output=True, text=True, check=True)
    second_line = next(
        line for line in (env_dir / ".env").read_text(encoding="utf-8").splitlines()
        if line.startswith("ADMIN_TOKEN=")
    )
    assert first_line == second_line
    assert f"管理员 Token:   {token}" in second.stdout
