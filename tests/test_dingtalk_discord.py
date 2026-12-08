from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from websockets.asyncio.server import serve

from muse_connect.channels import dingtalk, discord
from muse_connect.channels.dingtalk import DingTalkAdapter
from muse_connect.channels.discord import DiscordAdapter
from muse_connect.config import Settings
from muse_connect.models import Attachment, AttachmentKind, ChannelType, ChatScope, OutboundMessage
from muse_connect.proxy import ProxyManager, ProxyRequiredError

_DINGTALK_API = "https://api.dingtalk.com/v1.0"
_DISCORD_API = "https://discord.com/api/v10"
_BOT_TOPIC = "/v1.0/im/bot/messages/get"
_DT_SECRET = "unit-dingtalk-client-secret"
_DC_TOKEN = "unit-discord-bot-token"
_WEBHOOK = "https://oapi.dingtalk.com/robot/sendBySession?session=unit-session-secret"
_PROXY = "http://unit-user:unit-proxy-secret@proxy.example:8080"
_TIMEOUT = 5


def _settings(tmp_path, **values):
    return Settings(
        _env_file=None,
        **{
            "MUSE_CONNECT_DATA_DIR": tmp_path,
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "MUSE_PROXY": "",
            "NO_PROXY": "localhost,127.0.0.1,::1",
            "PROXY_ENABLED": False,
            "PROXY_ONLY": False,
            "DINGTALK_ENABLED": True,
            "DINGTALK_CLIENT_ID": "unit-app",
            "DINGTALK_CLIENT_SECRET": _DT_SECRET,
            "DINGTALK_ROBOT_CODE": "",
            "DISCORD_ENABLED": True,
            "DISCORD_BOT_TOKEN": _DC_TOKEN,
            **values,
        },
    )


@pytest.fixture
def mock_http(monkeypatch):
    real_client = httpx.AsyncClient

    def install(handler):
        requests = []
        clients = []

        def record(request):
            requests.append(request)
            return handler(request)

        def client(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            route = kwargs.pop("proxy")
            instance = real_client(transport=httpx.MockTransport(record), **kwargs)
            clients.append((route, instance))
            return instance

        monkeypatch.setattr(httpx, "AsyncClient", client)
        return requests, clients

    return install


@asynccontextmanager
async def _ws_server():
    connections = asyncio.Queue()
    server_log = logging.Logger("test.mock_gateway")
    server_log.disabled = True

    async def accept(socket):
        connections.put_nowait(socket)
        await socket.wait_closed()

    async with serve(accept, "127.0.0.1", 0, logger=server_log) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}", connections


@asynccontextmanager
async def _started(adapter):
    await adapter.start()
    try:
        yield adapter
    finally:
        await adapter.stop()


async def _next(queue):
    return await asyncio.wait_for(queue.get(), _TIMEOUT)


async def _receive(socket):
    return json.loads(await asyncio.wait_for(socket.recv(), _TIMEOUT))


async def _eventually(check):
    async with asyncio.timeout(_TIMEOUT):
        while not check():
            await asyncio.sleep(0.01)


def _outbound(channel, chat_id, *, text="hello", scope=ChatScope.PRIVATE, **kwargs):
    return OutboundMessage(channel=channel, chat_id=chat_id, scope=scope, text=text, **kwargs)


def _dt_message(**overrides):
    return {
        "conversationType": "1",
        "senderStaffId": "staff-1",
        "senderId": "open-1",
        "senderNick": "Alice",
        "conversationId": "different-from-staff-1",
        "msgId": "dm-1",
        "msgtype": "text",
        "text": {"content": " private hello "},
        **overrides,
    }


async def _dt_frame(socket, message_id, data, *, topic=_BOT_TOPIC, kind="CALLBACK"):
    await socket.send(
        json.dumps(
            {
                "type": kind,
                "headers": {"topic": topic, "messageId": message_id},
                "data": data,
            }
        )
    )


def _dt_ack(message_id, data="{}"):
    return {
        "code": 200,
        "headers": {"contentType": "application/json", "messageId": message_id},
        "message": "OK",
        "data": data,
    }


async def test_dingtalk_stream_ack_ping_dm_group_and_reconnect(tmp_path, mock_http, caplog):
    caplog.set_level(logging.DEBUG)
    ticket = "unit-ws-secret+/&="
    async with _ws_server() as (endpoint, connections):

        def http(request):
            if str(request.url) == _WEBHOOK:
                assert request.headers.get("x-acs-dingtalk-access-token") is None
                return httpx.Response(200, json={"errcode": 0})
            assert str(request.url) == f"{_DINGTALK_API}/gateway/connections/open"
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "clientId": "unit-app",
                "clientSecret": _DT_SECRET,
                "subscriptions": [{"type": "CALLBACK", "topic": _BOT_TOPIC}],
                "ua": "MuseConnect/0.5",
            }
            return httpx.Response(
                200, json={"endpoint": f"{endpoint}/connect?region=z", "ticket": ticket}
            )

        requests, clients = mock_http(http)
        adapter = DingTalkAdapter(_settings(tmp_path))
        incoming = asyncio.Queue()
        release_dm = asyncio.Event()

        async def handle(message):
            incoming.put_nowait(message)
            if message.message_id == "dm-1":
                await release_dm.wait()

        adapter.set_inbound_handler(handle)
        async with _started(adapter):
            socket = await _next(connections)
            path = urlsplit(socket.request.path)
            assert path.path == "/connect"
            assert parse_qs(path.query) == {"region": ["z"], "ticket": [ticket]}
            await _eventually(lambda: adapter.status().connected)
            data = _dt_message(
                sessionWebhook=_WEBHOOK,
                sessionWebhookExpiredTime=int(dingtalk.time() * 1000) + 60_000,
            )
            await _dt_frame(socket, "callback-1", json.dumps(data))
            assert await _receive(socket) == _dt_ack("callback-1")
            dm = await _next(incoming)
            assert (dm.scope, dm.chat_id, dm.user_id, dm.user_name, dm.text, dm.mentioned_bot) == (
                ChatScope.PRIVATE,
                "staff-1",
                "staff-1",
                "Alice",
                "private hello",
                True,
            )
            assert "sessionWebhook" not in dm.raw
            # The first Muse turn remains blocked; ACKs must keep flowing.
            ping = '{"opaque":"echo unchanged"}'
            await _dt_frame(socket, "ping-1", ping, topic="ping", kind="SYSTEM")
            assert await _receive(socket) == _dt_ack("ping-1", ping)
            await _dt_frame(socket, "retry-1", json.dumps(data))
            assert await _receive(socket) == _dt_ack("retry-1")
            for msg_id, (text, at_list, mentioned) in enumerate(
                (
                    ("first", True, True),
                    ("@bot second", False, True),
                    ("unaddressed", False, False),
                )
            ):
                group_data = _dt_message(
                    conversationType="2",
                    conversationId="cid-group",
                    senderStaffId="",
                    msgId=f"group-{msg_id}",
                    isInAtList=at_list,
                    text={"content": text},
                )
                await _dt_frame(socket, f"group-frame-{msg_id}", json.dumps(group_data))
                assert await _receive(socket) == _dt_ack(f"group-frame-{msg_id}")
                group = await _next(incoming)
                assert group.message_id == f"group-{msg_id}"
                assert (group.scope, group.chat_id, group.user_id) == (
                    ChatScope.GROUP,
                    "cid-group",
                    "open-1",
                )
                assert (group.text, group.mentioned_bot) == (text, mentioned)
            for reply_to in (dm.message_id, None):
                await adapter.send(
                    _outbound(
                        ChannelType.DINGTALK,
                        dm.chat_id,
                        reply_to_message_id=reply_to,
                    )
                )
            assert [str(req.url) for req in requests[1:]] == [_WEBHOOK, _WEBHOOK]
            assert json.loads(requests[1].content) == {
                "msgtype": "markdown",
                "markdown": {"title": "MuseConnect", "text": "hello"},
            }
            release_dm.set()
            await _dt_frame(socket, "bye", "{}", topic="disconnect", kind="SYSTEM")
            await asyncio.wait_for(socket.wait_closed(), _TIMEOUT)
            assert socket.close_code == 1000
            second = await _next(connections)
            assert second is not socket and len(requests) == 4
            await _eventually(lambda: adapter.status().connected)
        assert second.close_code == 1000
        assert not adapter.status().connected
        assert all(client.is_closed for _, client in clients)
    for secret in (_DT_SECRET, "unit-ws-secret", "unit-session-secret"):
        assert secret not in caplog.text + adapter.status().model_dump_json()


@pytest.mark.parametrize(
    "endpoint",
    (
        "gateway.dingtalk.com:443/connect?region=z",
        "wss://gateway.dingtalk.com:443/connect?region=z",
    ),
)
def test_dingtalk_stream_url(endpoint):
    url = urlsplit(dingtalk._stream_url(endpoint, "ticket+/&="))
    assert (url.scheme, url.hostname, url.port, url.path) == (
        "wss",
        "gateway.dingtalk.com",
        443,
        "/connect",
    )
    assert parse_qs(url.query) == {"region": ["z"], "ticket": ["ticket+/&="]}


async def test_dingtalk_proactive_push_chunking_expiry_and_token_cache(
    tmp_path, monkeypatch, mock_http
):
    clock = 1000.0
    wall_clock = 1_700_000_000.0
    monkeypatch.setattr(dingtalk, "monotonic", lambda: clock)
    monkeypatch.setattr(dingtalk, "time", lambda: wall_clock)
    tokens = 0
    sends = []

    def http(request):
        nonlocal tokens
        body = json.loads(request.content)
        assert request.method == "POST"
        if request.url.path.endswith("/oauth2/accessToken"):
            assert body == {"appKey": "unit-app", "appSecret": _DT_SECRET}
            tokens += 1
            return httpx.Response(
                200, json={"accessToken": f"app-token-{tokens}", "expireIn": 3600}
            )
        assert request.headers["x-acs-dingtalk-access-token"] == f"app-token-{tokens}"
        assert body["robotCode"] == "unit-app" and body["msgKey"] == "sampleMarkdown"
        sends.append((request.url.path, body, json.loads(body["msgParam"])))
        return httpx.Response(200, json={"processQueryKey": f"query-{len(sends)}"})

    _, clients = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    try:
        await adapter._handle_message(
            _dt_message(
                sessionWebhook=_WEBHOOK,
                sessionWebhookExpiredTime=int(wall_clock * 1000) + 1000,
            )
        )
        wall_clock += 1
        long_text = "长" * 7601
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DINGTALK,
                    "staff-1",
                    text=long_text,
                    reply_to_message_id="dm-1",
                )
            )
            == "query-1"
        )
        assert [len(markdown["text"]) for _, _, markdown in sends] == [3800, 3800, 1]
        assert "".join(markdown["text"] for _, _, markdown in sends) == long_text
        assert all(path.endswith("/robot/oToMessages/batchSend") for path, _, _ in sends)
        assert all(body["userIds"] == ["staff-1"] for _, body, _ in sends)
        assert tokens == 1

        clock += 3600 - 121
        group = _outbound(
            ChannelType.DINGTALK,
            "cid-group",
            text="",
            scope=ChatScope.GROUP,
            attachments=[
                Attachment(
                    kind=AttachmentKind.FILE, filename="report.pdf", url="https://files.example/r"
                ),
                Attachment(
                    kind=AttachmentKind.FILE, filename="draft.pdf", local_path="/private/draft.pdf"
                ),
            ],
        )
        assert await adapter.send(group) == "query-4"
        path, body, markdown = sends[-1]
        assert (
            path.endswith("/robot/groupMessages/send") and body["openConversationId"] == "cid-group"
        )
        assert "report.pdf" in markdown["text"] and "https://files.example/r" in markdown["text"]
        assert "draft.pdf（未上传）" in markdown["text"] and "/private/" not in markdown["text"]
        assert tokens == 1
        clock += 1
        assert await adapter.send(group) == "query-5"
        assert tokens == 2
    finally:
        await adapter.stop()
    assert all(client.is_closed for _, client in clients)


@pytest.mark.parametrize(
    ("msgtype", "fields", "kind", "mime", "filename", "text"),
    [
        (
            "picture",
            {"downloadCode": "media-code"},
            AttachmentKind.IMAGE,
            "image/png",
            "image.png",
            "",
        ),
        (
            "file",
            {"downloadCode": "media-code", "fileName": "..\\report.pdf"},
            AttachmentKind.FILE,
            "application/pdf",
            "report.pdf",
            "",
        ),
        (
            "audio",
            {"downloadCode": "media-code"},
            AttachmentKind.VOICE,
            "audio/ogg",
            "voice.ogg",
            "",
        ),
        (
            "richText",
            {
                "richText": [
                    {"text": "before "},
                    {"type": "picture", "pictureDownloadCode": "media-code"},
                    {"text": "after"},
                ]
            },
            AttachmentKind.IMAGE,
            "image/png",
            "image.png",
            "before after",
        ),
    ],
)
async def test_dingtalk_downloads_inbound_media(
    tmp_path,
    mock_http,
    caplog,
    msgtype,
    fields,
    kind,
    mime,
    filename,
    text,
):
    caplog.set_level(logging.DEBUG)
    download = "https://files.dingtalk.example/media?signature=unit-dt-download-secret"

    def http(request):
        if request.url.path.endswith("/oauth2/accessToken"):
            return httpx.Response(200, json={"accessToken": "media-access-token", "expireIn": 3600})
        if request.url.path.endswith("/robot/messageFiles/download"):
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "downloadCode": "media-code",
                "robotCode": "media-robot",
            }
            assert request.headers["x-acs-dingtalk-access-token"] == "media-access-token"
            return httpx.Response(200, json={"downloadUrl": download})
        assert request.method == "GET" and str(request.url) == download
        assert "x-acs-dingtalk-access-token" not in request.headers
        return httpx.Response(200, content=b"fixture media", headers={"Content-Type": mime})

    requests, clients = mock_http(http)
    settings = _settings(
        tmp_path,
        DINGTALK_ROBOT_CODE="media-robot",
        HTTPS_PROXY=_PROXY,
        PROXY_ENABLED=True,
        NO_PROXY="files.dingtalk.example",
    )
    adapter = DingTalkAdapter(settings)
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    try:
        await adapter._handle_message(_dt_message(msgtype=msgtype, content=fields, text={}))
        message = await _next(inbound)
        (attachment,) = message.attachments
        assert (attachment.kind, attachment.mime_type, attachment.filename) == (
            kind,
            mime,
            filename,
        )
        assert message.text == text
        assert message.is_voice_input == (kind == AttachmentKind.VOICE)
        path = Path(attachment.local_path)
        assert path.parent == settings.media_dir
        assert path.read_bytes() == b"fixture media" and attachment.size_bytes == 13
        assert len(requests) == 3 and [route for route, _ in clients] == [_PROXY, None]
    finally:
        await adapter.stop()
    assert "unit-dt-download-secret" not in caplog.text


async def test_dingtalk_callback_dedup_window(tmp_path):
    adapter = DingTalkAdapter(_settings(tmp_path))
    seen = []

    async def record(message):
        seen.append(message.message_id)

    adapter.set_inbound_handler(record)
    for index in range(501):
        await adapter._handle_message(_dt_message(msgId=str(index)))
    await adapter._handle_message(_dt_message(msgId="500"))
    await adapter._handle_message(_dt_message(msgId="0"))
    assert seen == [str(index) for index in range(501)] + ["0"]


async def _dc_event(socket, op, data=None, *, seq=None, name=None):
    await socket.send(json.dumps({"op": op, "d": data, "s": seq, "t": name}))


async def _dc_hello(socket, interval=60_000):
    await _dc_event(socket, 10, {"heartbeat_interval": interval})
    return await _receive(socket)


async def _dc_ready(socket, endpoint, *, seq=1):
    await _dc_event(
        socket,
        0,
        {
            "user": {"id": "100", "username": "muse-bot"},
            "session_id": "session-1",
            "resume_gateway_url": f"{endpoint}/resume",
        },
        seq=seq,
        name="READY",
    )


def _dc_message(**overrides):
    return {
        "id": "201",
        "channel_id": "301",
        "author": {"id": "401", "username": "alice", "global_name": "Alice"},
        "content": "hello DM",
        **overrides,
    }


async def test_discord_gateway_messages_and_passive_dm(tmp_path, mock_http, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(discord, "random", lambda: 0.0)
    async with _ws_server() as (endpoint, connections):

        def http(request):
            assert request.headers["authorization"] == f"Bot {_DC_TOKEN}"
            assert (
                request.headers["user-agent"]
                == "MuseConnect (https://github.com/znc15/MuseConnect, 0.5)"
            )
            if str(request.url) == f"{_DISCORD_API}/gateway/bot":
                assert request.method == "GET"
                return httpx.Response(200, json={"url": f"{endpoint}/gateway"})
            assert str(request.url) == f"{_DISCORD_API}/channels/301/messages"
            return httpx.Response(200, json={"id": "sent"})

        requests, clients = mock_http(http)
        adapter = DiscordAdapter(_settings(tmp_path))
        inbound = asyncio.Queue()
        release_dm = asyncio.Event()

        async def handle(message):
            inbound.put_nowait(message)
            if message.scope == ChatScope.PRIVATE:
                await release_dm.wait()

        adapter.set_inbound_handler(handle)
        async with _started(adapter):
            socket = await _next(connections)
            assert socket.request.path == "/gateway?v=10&encoding=json"
            identify = await _dc_hello(socket)
            assert identify["op"] == 2 and identify["d"]["token"] == _DC_TOKEN
            assert identify["d"]["intents"] == (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)
            assert identify["d"]["properties"]["browser"] == "MuseConnect"
            assert await _receive(socket) == {"op": 1, "d": None}
            await _dc_event(socket, 11)
            await _dc_ready(socket, endpoint)
            await _dc_event(socket, 0, _dc_message(), seq=2, name="MESSAGE_CREATE")
            dm = await _next(inbound)
            assert (dm.scope, dm.chat_id, dm.user_id, dm.user_name, dm.text) == (
                ChatScope.PRIVATE,
                "301",
                "401",
                "Alice",
                "hello DM",
            )
            assert dm.mentioned_bot and adapter.status().connected
            assert (adapter.bot_id, adapter.bot_username) == ("100", "muse-bot")
            await _dc_event(socket, 1)
            assert await _receive(socket) == {"op": 1, "d": 2}
            await _dc_event(socket, 11)

            for seq, author in ((3, {"id": "999", "bot": True}), (4, {"id": "100"})):
                await _dc_event(
                    socket, 0, _dc_message(author=author), seq=seq, name="MESSAGE_CREATE"
                )
            guild = _dc_message(
                guild_id="501",
                channel_id="302",
                id="202",
                content="<@!100>：  check this",
                mentions=[{"id": "100"}],
                referenced_message={
                    "id": "180",
                    "content": "old answer",
                    "author": {"id": "100", "username": "muse-bot"},
                },
            )
            await _dc_event(socket, 0, guild, seq=5, name="MESSAGE_CREATE")
            message = await _next(inbound)
            assert (message.scope, message.chat_id, message.message_id) == (
                ChatScope.GROUP,
                "302",
                "202",
            )
            assert message.text == "check this" and message.mentioned_bot
            assert (
                message.reply_to_message_id,
                message.reply_to_text,
                message.reply_to_sender,
            ) == (
                "180",
                "old answer",
                "muse-bot",
            )
            guild.update(id="203", content="reply without ping", mentions=[])
            await _dc_event(socket, 0, guild, seq=6, name="MESSAGE_CREATE")
            assert (await _next(inbound)).mentioned_bot
            guild.update(id="204", referenced_message=None, content="<@100> hello")
            await _dc_event(socket, 0, guild, seq=7, name="MESSAGE_CREATE")
            assert (await _next(inbound)).text == "hello"
            guild.update(id="205", content="ordinary guild message")
            await _dc_event(socket, 0, guild, seq=8, name="MESSAGE_CREATE")
            assert not (await _next(inbound)).mentioned_bot

            assert (
                await adapter.send(
                    _outbound(
                        ChannelType.DISCORD,
                        dm.chat_id,
                        reply_to_message_id=dm.message_id,
                    )
                )
                == "sent"
            )
            assert len(requests) == 2
            assert json.loads(requests[1].content)["message_reference"] == {"message_id": "201"}
            release_dm.set()
        assert socket.close_code == 1000
        assert not adapter.status().connected and all(client.is_closed for _, client in clients)
    # The server sees the IDENTIFY frame; the client must never log it at DEBUG.
    assert "unit-discord-bot-" not in caplog.text + adapter.status().model_dump_json()


async def test_discord_reconnect_resumes_then_identifies_after_invalid_session(tmp_path, mock_http):
    async with _ws_server() as (endpoint, connections):
        requests, _ = mock_http(lambda _: httpx.Response(200, json={"url": f"{endpoint}/new"}))
        adapter = DiscordAdapter(_settings(tmp_path))
        async with _started(adapter):
            first = await _next(connections)
            assert (await _dc_hello(first))["op"] == 2
            await _dc_ready(first, endpoint, seq=0)
            await _eventually(lambda: adapter.status().connected)
            await _dc_event(first, 7)

            second = await _next(connections)
            assert first.close_code == 4000
            assert second.request.path == "/resume?v=10&encoding=json"
            assert await _dc_hello(second) == {
                "op": 6,
                "d": {"token": _DC_TOKEN, "session_id": "session-1", "seq": 0},
            }
            await _dc_event(second, 0, {}, seq=5, name="RESUMED")
            await _eventually(lambda: adapter.status().connected)
            await _dc_event(second, 9, False)

            third = await _next(connections)
            assert second.close_code == 1000
            assert third.request.path == "/new?v=10&encoding=json"
            assert (await _dc_hello(third))["op"] == 2
            assert [str(req.url) for req in requests] == [f"{_DISCORD_API}/gateway/bot"] * 2


async def test_discord_periodic_heartbeat_closes_after_missing_ack(
    tmp_path, mock_http, monkeypatch
):
    monkeypatch.setattr(discord, "random", lambda: 0.0)
    async with _ws_server() as (endpoint, connections):
        mock_http(lambda _: httpx.Response(200, json={"url": endpoint}))
        adapter = DiscordAdapter(_settings(tmp_path))
        async with _started(adapter):
            socket = await _next(connections)
            assert (await _dc_hello(socket, interval=250))["op"] == 2
            assert await _receive(socket) == {"op": 1, "d": None}
            await _dc_event(socket, 11)
            await _dc_ready(socket, endpoint, seq=8)
            assert await _receive(socket) == {"op": 1, "d": 8}
            await asyncio.wait_for(socket.wait_closed(), _TIMEOUT)
            assert socket.close_code == 4000
            await _eventually(
                lambda: not adapter.status().connected and "心跳未确认" in adapter.status().detail
            )


async def test_discord_downloads_media_without_bot_auth_and_checks_actual_size(
    tmp_path, mock_http, caplog
):
    caplog.set_level(logging.DEBUG)

    class OversizeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            block = b"x" * (1024 * 1024)
            for _ in range(21):
                yield block

    def http(request):
        assert "authorization" not in request.headers
        assert request.method == "GET"
        if request.url.path == "/lying-size":
            return httpx.Response(200, stream=OversizeStream())
        return httpx.Response(200, content=request.url.path.encode())

    requests, clients = mock_http(http)
    settings = _settings(tmp_path, HTTPS_PROXY=_PROXY, PROXY_ENABLED=True)
    adapter = DiscordAdapter(settings)
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)

    def file(path, filename, size):
        return {
            "filename": filename,
            "url": f"https://cdn.discordapp.com/{path}?ex=unit-cdn-secret",
            "size": size,
        }

    try:
        await adapter._handle_message(
            _dc_message(
                attachments=[
                    file("image", "..\\photo.png", 6),
                    file("audio", "clip.ogg", 6) | {"content_type": "audio/ogg"},
                    file("file", "doc.txt", 5),
                    file("too-large", "too-large.txt", 20 * 1024 * 1024 + 1),
                    file("lying-size", "lying.txt", 1),
                ]
            )
        )
        message = await _next(inbound)
        assert [req.url.path for req in requests] == ["/image", "/audio", "/file", "/lying-size"]
        assert [route for route, _ in clients] == [_PROXY]
        assert [(file.kind, file.filename) for file in message.attachments] == [
            (AttachmentKind.IMAGE, "photo.png"),
            (AttachmentKind.AUDIO, "clip.ogg"),
            (AttachmentKind.FILE, "doc.txt"),
        ]
        paths = [Path(file.local_path) for file in message.attachments]
        assert all(path.parent == settings.media_dir for path in paths)
        assert [path.read_bytes() for path in paths] == [b"/image", b"/audio", b"/file"]
        assert len(list(settings.media_dir.iterdir())) == 3
    finally:
        await adapter.stop()
    assert "unit-cdn-secret" not in caplog.text


async def test_discord_rest_chunking_proactive_dm_cache_and_multipart(tmp_path, mock_http):
    upload_attempts = 0

    def http(request):
        nonlocal upload_attempts
        if request.url.path.endswith("/users/@me/channels"):
            assert request.method == "POST"
            assert json.loads(request.content) == {"recipient_id": "person"}
            return httpx.Response(200, json={"id": "dm-channel", "type": 1})
        assert request.method == "POST" and request.url.path.endswith(
            "/channels/dm-channel/messages"
        )
        if request.headers["content-type"].startswith("multipart/form-data"):
            upload_attempts += 1
            if upload_attempts == 1:
                return httpx.Response(429, json={"retry_after": 0})
        return httpx.Response(200, json={"id": "sent"})

    requests, _ = mock_http(http)
    adapter = DiscordAdapter(_settings(tmp_path))
    path = tmp_path / "report.txt"
    path.write_bytes(b"report bytes")
    text = "x" * 4001
    try:
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DISCORD,
                    "person",
                    text=text,
                    reply_to_message_id="original",
                )
            )
            == "sent"
        )
        chunks = [json.loads(req.content) for req in requests[1:]]
        assert [len(chunk["content"]) for chunk in chunks] == [1950, 1950, 101]
        assert "".join(chunk["content"] for chunk in chunks) == text
        assert chunks[0]["message_reference"] == {"message_id": "original"}
        assert all("message_reference" not in chunk for chunk in chunks[1:])
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DISCORD,
                    "person",
                    text="report",
                    attachments=[Attachment(kind=AttachmentKind.FILE, local_path=str(path))],
                )
            )
            == "sent"
        )
        assert len(requests) == 6 and upload_attempts == 2
        upload = requests[-1]
        mime = f"Content-Type: {upload.headers['content-type']}\r\n\r\n".encode()
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in BytesParser(policy=policy.default)
            .parsebytes(mime + upload.content)
            .iter_parts()
        }
        payload = json.loads(parts["payload_json"].get_payload(decode=True))
        assert payload["content"] == "report"
        assert payload["attachments"] == [{"id": 0, "filename": "report.txt"}]
        file = parts["files[0]"]
        assert file.get_filename() == "report.txt" and file.get_content_type() == "text/plain"
        assert file.get_payload(decode=True) == b"report bytes"
    finally:
        await adapter.stop()


@pytest.mark.parametrize("channel_type", (1, 0))
async def test_discord_saved_dm_id_is_verified_before_sending(tmp_path, mock_http, channel_type):
    def http(request):
        if request.url.path.endswith("/users/@me/channels"):
            return httpx.Response(404, json={"code": 10013})
        if request.method == "GET":
            assert request.url.path.endswith("/channels/saved")
            return httpx.Response(200, json={"id": "saved", "type": channel_type})
        assert request.method == "POST" and request.url.path.endswith("/channels/saved/messages")
        return httpx.Response(200, json={"id": "sent"})

    requests, _ = mock_http(http)
    adapter = DiscordAdapter(_settings(tmp_path))
    message = _outbound(ChannelType.DISCORD, "saved")
    try:
        if channel_type == 1:
            assert await adapter.send(message) == "sent"
            assert await adapter.send(message) == "sent"
            assert [req.method for req in requests] == ["POST", "GET", "POST", "POST"]
        else:
            with pytest.raises(RuntimeError, match="私聊目标"):
                await adapter.send(message)
            assert [req.method for req in requests] == ["POST", "GET"]
    finally:
        await adapter.stop()


async def test_discord_typing_reaction_progress_edit_and_delete(tmp_path, mock_http):
    def http(request):
        if request.url.path.endswith("/typing") or "/reactions/" in request.url.path:
            status = 403 if "denied" in request.url.path else 204
            return httpx.Response(status)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": "progress"})

    requests, _ = mock_http(http)
    adapter = DiscordAdapter(_settings(tmp_path))
    try:
        await adapter.send_typing("channel")
        assert await adapter.set_reaction("channel", "message", "👀")
        await adapter.send_typing("denied")
        assert not await adapter.set_reaction("denied", "message", "👀")
        assert (
            await adapter.send_progress("channel", "working...", reply_to_message_id="message")
            == "progress"
        )
        assert await adapter.edit_progress("channel", "progress", "new progress")
        assert not await adapter.edit_progress("channel", "progress", "x" * 1951)
        assert await adapter.delete_message("channel", "progress")
        assert [(req.method, req.url.raw_path.decode()) for req in requests] == [
            ("POST", "/api/v10/channels/channel/typing"),
            ("PUT", f"/api/v10/channels/channel/messages/message/reactions/{quote('👀')}/@me"),
            ("POST", "/api/v10/channels/denied/typing"),
            ("PUT", f"/api/v10/channels/denied/messages/message/reactions/{quote('👀')}/@me"),
            ("POST", "/api/v10/channels/channel/messages"),
            ("PATCH", "/api/v10/channels/channel/messages/progress"),
            ("DELETE", "/api/v10/channels/channel/messages/progress"),
        ]
        assert json.loads(requests[4].content)["message_reference"] == {"message_id": "message"}
        assert json.loads(requests[5].content)["content"] == "new progress"
    finally:
        await adapter.stop()


@pytest.mark.parametrize("adapter_type", (DingTalkAdapter, DiscordAdapter))
async def test_proxy_only_blocks_adapter_rest_and_status_is_chinese(
    tmp_path, mock_http, adapter_type
):
    def no_io(_request):
        pytest.fail("Proxy-only policy let an external HTTP request through")

    requests, clients = mock_http(no_io)
    settings = _settings(tmp_path, PROXY_ONLY=True, PROXY_ENABLED=True, NO_PROXY="*")
    adapter = adapter_type(settings)
    async with _started(adapter):
        await _eventually(lambda: "已拦截" in adapter.status().detail)
        with pytest.raises(ProxyRequiredError, match="仅走代理"):
            await adapter.send(_outbound(adapter.channel_type, "target", scope=ChatScope.GROUP))
        assert not adapter.status().connected
        assert not requests and not clients


@pytest.mark.parametrize("adapter_type", (DingTalkAdapter, DiscordAdapter))
@pytest.mark.parametrize("block_gateway", (False, True))
async def test_websocket_uses_resolved_proxy_or_blocks_before_open(
    tmp_path,
    mock_http,
    monkeypatch,
    adapter_type,
    block_gateway,
):
    settings = _settings(tmp_path, HTTPS_PROXY=_PROXY, PROXY_ENABLED=True, PROXY_ONLY=True)
    manager = ProxyManager(settings)
    endpoint = "wss://gateway.example/connect"

    def http(_request):
        if block_gateway:
            manager.config.default_proxy = ""
        return httpx.Response(200, json={"endpoint": endpoint, "url": endpoint, "ticket": "t"})

    requests, clients = mock_http(http)
    calls = []

    def connect(url, **kwargs):
        calls.append((url, kwargs))
        raise OSError(f"error containing credentials: {_PROXY}")

    module = dingtalk if adapter_type is DingTalkAdapter else discord
    monkeypatch.setattr(module.websockets, "connect", connect)
    adapter = adapter_type(settings, proxy_manager=manager)
    async with _started(adapter):
        await _eventually(lambda: adapter.status().extra["last_error"] is not None)
        assert [route for route, _ in clients] == [_PROXY] and len(requests) == 1
        if block_gateway:
            assert not calls and "已拦截" in adapter.status().detail
        else:
            ((url, kwargs),) = calls
            assert url.startswith(endpoint + "?")
            assert kwargs["proxy"] == _PROXY
            assert "unit-proxy-secret" not in adapter.status().model_dump_json()


@pytest.mark.parametrize("adapter_type", (DingTalkAdapter, DiscordAdapter))
async def test_reload_proxy_reconnects_and_replaces_http_client(tmp_path, mock_http, adapter_type):
    async with _ws_server() as (endpoint, connections):

        def http(request):
            if request.url.path.endswith(("/connections/open", "/gateway/bot")):
                return httpx.Response(
                    200, json={"endpoint": endpoint, "url": endpoint, "ticket": "t"}
                )
            if request.url.path.endswith("/accessToken"):
                return httpx.Response(200, json={"accessToken": "access", "expireIn": 3600})
            return httpx.Response(200, json={"id": "sent", "processQueryKey": "sent"})

        _, clients = mock_http(http)
        settings = _settings(tmp_path)
        manager = ProxyManager(settings)
        adapter = adapter_type(settings, proxy_manager=manager)
        async with _started(adapter):
            first = await _next(connections)
            if adapter_type is DiscordAdapter:
                assert (await _dc_hello(first))["op"] == 2
                await _dc_ready(first, endpoint)
            await _eventually(lambda: adapter.status().connected)
            assert clients[0][0] is None and not clients[0][1].is_closed
            manager.config.enabled = True
            manager.config.default_proxy = _PROXY
            await adapter.reload_proxy(manager.config)
            await asyncio.wait_for(first.wait_closed(), _TIMEOUT)
            assert clients[0][1].is_closed
            second = await _next(connections)
            if adapter_type is DiscordAdapter:
                assert second.request.path.startswith("/resume?")
                assert (await _dc_hello(second))["op"] == 6
                await _dc_event(second, 0, {}, seq=2, name="RESUMED")
            await _eventually(lambda: adapter.status().connected)
            assert (
                await adapter.send(
                    _outbound(
                        adapter.channel_type,
                        "group",
                        scope=ChatScope.GROUP,
                    )
                )
                == "sent"
            )
            assert [route for route, _ in clients] == [None, _PROXY]
        assert all(client.is_closed for _, client in clients) and not adapter.status().connected
