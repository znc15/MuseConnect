"""Regression tests for concurrency, storage, channel, media and proxy hardening."""

from __future__ import annotations

import asyncio
import gc
import json
import weakref
from datetime import timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from muse_connect import main
from muse_connect.channels.discord import DiscordAdapter
from muse_connect.channels.feishu import FeishuAdapter
from muse_connect.channels.line import LineAdapter
from muse_connect.channels.matrix import MatrixAdapter, _matrix_markdown_to_html
from muse_connect.channels.slack import SlackAdapter
from muse_connect.channels.telegram import TelegramAdapter
from muse_connect.compat import files as files_module
from muse_connect.compat.files import CompatFiles, FileRecord
from muse_connect.config import Settings
from muse_connect.core.formatter import format_for_channel
from muse_connect.core.group_chat import GroupChatManager, GroupMessage
from muse_connect.media import tts as tts_module
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    OutboundMessage,
    SessionBinding,
    utc_now,
)
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.proxy import ProxyManager, ProxyUpdateRequest
from muse_connect.store import StateStore
from muse_connect.web.accounts import AccountManager
from muse_connect.web.app import AppContext
from tests.test_muse import make_watcher
from tests.test_muse import settings as settings
from tests.test_muse import store as store
from tests.test_router import FakeChannel, isolated_settings
from tests.test_router import harness as harness


async def test_watcher_stop_during_startup_poll_never_creates_orphan_task(settings, store):
    gateway = MockMuseGateway(settings)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = gateway.poll_session_events

    async def slow_poll(session_id, after_seq, *, include_quoted=True):
        entered.set()
        await release.wait()
        return await original(session_id, after_seq, include_quoted=include_quoted)

    gateway.poll_session_events = slow_poll
    watcher = make_watcher(gateway, store)
    starting = asyncio.create_task(watcher.start())
    await entered.wait()
    stopping = asyncio.create_task(watcher.stop())
    await asyncio.sleep(0)
    release.set()
    await starting
    await stopping
    assert watcher._task is None
    await asyncio.sleep(0.02)
    assert watcher._task is None


@pytest.mark.parametrize("outcome", ["error", "cancel"])
async def test_watcher_failed_startup_never_creates_background_task(
    settings, store, monkeypatch, outcome
):
    gateway = MockMuseGateway(settings)
    watcher = make_watcher(gateway, store)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def failing_poll():
        entered.set()
        await release.wait()
        if outcome == "error":
            raise RuntimeError("poll failed")

    monkeypatch.setattr(watcher, "poll_once", failing_poll)
    starting = asyncio.create_task(watcher.start())
    await entered.wait()
    if outcome == "cancel":
        starting.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await starting
    else:
        release.set()
        with pytest.raises(RuntimeError):
            await starting
    assert watcher._task is None
    assert watcher._starting is False
    await asyncio.sleep(0.02)
    assert watcher._task is None


@pytest.mark.parametrize("failure", [RuntimeError("delivery failed"), False, 0])
async def test_watcher_retries_when_delivery_fails_or_is_rejected(settings, store, failure):
    gateway = MockMuseGateway(settings)
    watcher = make_watcher(gateway, store)
    await watcher.poll_once()
    message = gateway.enqueue_proactive_message("重试消息")
    key = f"main:seq:{message.seq}"
    if isinstance(failure, Exception):
        watcher.on_proactive_message = AsyncMock(side_effect=failure)
    else:
        watcher.on_proactive_message = AsyncMock(return_value=failure)
    await watcher.poll_once()
    assert not await store.is_event_handled(key)
    assert watcher.forwarded_count == 0
    assert await store.get_kv("muse:main_last_seq") != str(message.seq)

    watcher.on_proactive_message = AsyncMock(return_value=None)
    await watcher.poll_once()
    assert await store.is_event_handled(key)
    assert watcher.forwarded_count == 1
    watcher.on_proactive_message.assert_awaited_once_with(message)


async def test_watcher_recovers_from_corrupt_binding_cursor(settings, store):
    gateway = MockMuseGateway(settings)
    await store.upsert_binding(
        SessionBinding(
            conversation_key="qq:private:100",
            channel="qq",
            scope="private",
            chat_id="100",
            muse_session_id="mock-research",
        )
    )
    await store.set_kv("muse:session_last_seq:mock-research", "corrupt")
    watcher = make_watcher(
        gateway,
        store,
        should_watch_bound_sessions=lambda: True,
        on_bound_session_message=AsyncMock(),
    )
    await watcher.poll_once()
    assert watcher.last_error is None
    stored = await store.get_kv("muse:session_last_seq:mock-research")
    assert stored is not None and int(stored) >= 0


async def test_store_migration_creates_indexes_and_records_schema_version(tmp_path):
    path = tmp_path / "state.db"
    first = StateStore(path)
    await first.initialize()
    version = (await first.conn.execute_fetchall("PRAGMA user_version"))[0][0]
    assert version == 1
    indexes = {
        row[0]
        for row in await first.conn.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )
    }
    assert {
        "idx_group_members_account",
        "idx_session_bindings_muse_session",
        "idx_session_bindings_updated",
    } <= indexes
    await first.close()

    second = StateStore(path)
    await second.initialize()
    try:
        assert (await second.conn.execute_fetchall("PRAGMA user_version"))[0][0] == 1
    finally:
        await second.close()


async def test_activity_pruning_is_batched_but_reads_keep_latest_thousand(tmp_path):
    store = StateStore(Path(":memory:"))
    await store.initialize()
    try:
        for index in range(1005):
            await store.record_activity(title=f"事件 {index}")
        raw_count = (await store.conn.execute_fetchall("SELECT COUNT(*) FROM activity_events"))[0][0]
        assert raw_count > 1000
        rows, total, _, _ = await store.query_activities(limit=3)
        assert total == 1000
        assert [row.title for row in rows] == ["事件 1004", "事件 1003", "事件 1002"]
        recent = await store.list_activities(limit=2)
        assert [row.title for row in recent] == ["事件 1003", "事件 1004"]
    finally:
        await store.close()


async def test_group_list_excludes_archived_rows_and_deliver_runs_concurrently(store):
    now = utc_now().isoformat()
    async with store.transaction() as db:
        await db.executemany(
            """INSERT INTO group_chats(group_id,name,archived,created_at,updated_at)
               VALUES (?,?,?,?,?)""",
            [("active", "活跃群", 0, now, now), ("archived", "归档群", 1, now, now)],
        )
        await db.executemany(
            """INSERT INTO group_members(member_id,group_id,account_id,display_name,created_at)
               VALUES (?,?,?,?,?)""",
            [
                ("m1", "active", "default", "甲", now),
                ("m2", "archived", "default", "乙", now),
            ],
        )
        await db.executemany(
            """INSERT INTO group_output_bindings(binding_id,group_id,route_id,channel,scope,chat_id,created_at)
               VALUES (?,?,?,?,?,?,?)""",
            [
                ("o1", "active", "qq:group:1", "qq", "group", "1", now),
                ("o2", "archived", "qq:group:2", "qq", "group", "2", now),
            ],
        )
        await db.executemany(
            """INSERT INTO group_messages(group_id,sender_type,sender_name,text,created_at)
               VALUES (?,?,?,?,?)""",
            [
                ("active", "user", "甲", "活跃消息", now),
                ("archived", "user", "乙", "归档消息", now),
            ],
        )

    manager = GroupChatManager.__new__(GroupChatManager)
    manager.store = store
    manager._rounds = {}
    manager._thinking = {}
    groups = await manager.list_groups(include_archived=False)
    assert [group.group_id for group in groups] == ["active"]
    active = groups[0]
    assert [member.member_id for member in active.members] == ["m1"]
    assert [output.binding_id for output in active.outputs] == ["o1"]
    assert active.last_message_preview == "甲: 活跃消息"

    started = asyncio.Event()
    proceed = asyncio.Event()
    calls: list[str] = []

    async def send(output, text, attachments=None):
        calls.append(output.binding_id)
        if len(calls) == 2:
            started.set()
        await asyncio.wait_for(proceed.wait(), 2)
        return SimpleNamespace(
            model_dump_json=lambda: "{}",
            model_dump=lambda mode="json": {"binding_id": output.binding_id},
        )

    manager._send = send
    manager._emit = Mock()
    message = GroupMessage(
        id=1,
        group_id="active",
        round_id="r1",
        sender_type="bot",
        sender_name="甲",
        text="内容",
    )
    first = SimpleNamespace(binding_id="o1", enabled=True, sync_mode="all_bot_replies")
    second = SimpleNamespace(binding_id="o2", enabled=True, sync_mode="all_bot_replies")
    delivery_task = asyncio.create_task(manager._deliver(message, [first, second]))
    await asyncio.wait_for(started.wait(), 2)
    proceed.set()
    await delivery_task
    assert calls == ["o1", "o2"]


async def test_router_weak_locks_and_bounded_session_cache(harness):
    router = harness.router
    lock = router._conversation_lock("weak-key")
    reference = weakref.ref(lock)
    del lock
    gc.collect()
    assert reference() is None
    assert "weak-key" not in router._conversation_locks

    for index in range(40):
        router._remember_sessions(f"key-{index}", [])
    assert len(router._session_lists) <= router._SESSION_CACHE_LIMIT
    router._session_list_seen["key-39"] = monotonic() - router._SESSION_CACHE_TTL - 1.0
    assert router._cached_sessions("key-39") is None


async def test_router_push_delivers_concurrently_and_preserves_order(harness):
    router = harness.router
    registry = router.channels
    third = FakeChannel(ChannelType.DISCORD)
    registry.register(third)
    active = 0
    peak = 0

    async def deliver(adapter, chat_id, text, *args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        if chat_id == "bad":
            raise RuntimeError("offline")

    router._deliver = deliver
    targets = [
        {"channel": ChannelType.QQ, "scope": ChatScope.PRIVATE, "chat_id": "10", "thread_id": None},
        {"channel": ChannelType.DISCORD, "scope": ChatScope.PRIVATE, "chat_id": "bad", "thread_id": None},
        {"channel": ChannelType.TELEGRAM, "scope": ChatScope.PRIVATE, "chat_id": "20", "thread_id": None},
    ]
    result = await asyncio.wait_for(router._deliver_push(targets, "hello"), 2)
    assert peak == 3
    assert [item["chat_id"] for item in result["deliveries"]] == ["10", "bad", "20"]
    assert [item["ok"] for item in result["deliveries"]] == [True, False, True]
    assert result["sent_count"] == 2 and result["failed_count"] == 1


async def test_compat_files_caps_expired_ownership(monkeypatch, tmp_path):
    monkeypatch.setattr(files_module, "_EXPIRED_LIMIT", 2)
    store = StateStore(Path(":memory:"))
    await store.initialize()
    files = CompatFiles(store, tmp_path / "files")
    now = utc_now()
    try:
        records = []
        for index in range(3):
            record = FileRecord(
                id=f"file-{index:024x}",
                owner="owner",
                filename="a.txt",
                purpose="assistants",
                kind="text",
                bytes=1,
                sha256="0" * 64,
                created_at=now - timedelta(hours=2),
                expires_at=now - timedelta(hours=1),
            )
            records.append(record)
            files.directory.mkdir(parents=True, exist_ok=True)
            files._path(record).write_bytes(b"x")
        await store.set_kv(
            files_module.FILE_INDEX_KEY,
            json.dumps(
                {
                    "files": {r.id: r.model_dump(mode="json") for r in records},
                    "expired": {},
                }
            ),
        )
        await files.cleanup()
        saved = json.loads(await store.get_kv(files_module.FILE_INDEX_KEY))
        assert len(saved["expired"]) == 2
        assert set(saved["expired"]) == {records[1].id, records[2].id}
    finally:
        await store.close()


async def test_account_engine_lease_blocks_remove_and_proxy_listener_unregisters(harness):
    service = AppContext(
        harness.settings,
        harness.store,
        harness.muse,
        harness.router.channels,
        harness.router,
        None,
    )
    proxy = ProxyManager(harness.settings)
    accounts = AccountManager(service, proxy, None)
    await accounts.initialize()
    try:
        key = await accounts.save({"cookie": "demo-user-b"})
        workspace = accounts._open[key]
        assert workspace.proxy_listener in proxy._callbacks
        reload_proxy = AsyncMock()
        workspace.context.muse.reload_proxy = reload_proxy
        await workspace.proxy_listener(proxy.config)
        reload_proxy.assert_awaited_once()

        async with accounts.engine(key) as engine:
            assert engine is workspace.engine
            assert workspace.users == 1
            with pytest.raises(HTTPException) as error:
                await accounts.remove(key)
            assert error.value.status_code == 409
        assert workspace.users == 0

        listener = workspace.proxy_listener
        await accounts.remove(key)
        assert listener not in proxy._callbacks
        assert key not in accounts._open
    finally:
        await accounts.close()


def test_channel_capabilities_and_matrix_html_conversion():
    settings = isolated_settings(Path("."))
    assert TelegramAdapter(settings).supports_reactions
    assert TelegramAdapter(settings).supports_typing_heartbeat
    assert DiscordAdapter(settings).supports_reactions
    assert DiscordAdapter(settings).supports_typing_heartbeat
    assert FeishuAdapter(settings).supports_reactions
    assert not SlackAdapter(settings).supports_reactions
    assert not FeishuAdapter(settings).supports_typing_heartbeat

    html = _matrix_markdown_to_html(
        "**粗体** *斜体* `code` <script>alert(1)</script> [站](https://example.com/?a=1&b=2)\n"
        "```python\nprint('<x>')\n```"
    )
    assert "<strong>粗体</strong>" in html
    assert "<em>斜体</em>" in html
    assert "<code>code</code>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert '<a href="https://example.com/?a=1&amp;b=2">站</a>' in html
    assert '<pre><code class="language-python">print(' in html and "&lt;x&gt;" in html

    inline_code = _matrix_markdown_to_html("`<script>&`")
    assert inline_code == "<code>&lt;script&gt;&amp;</code>"
    assert "&amp;lt;" not in inline_code


async def test_router_uses_capability_flags_for_reactions_and_typing(harness):
    router = harness.router
    discord = FakeChannel(ChannelType.DISCORD)
    discord.supports_reactions = True
    discord.supports_typing_heartbeat = True
    registry = router.channels
    registry.register(discord)
    from tests.test_router import inbound

    discord.set_reaction = AsyncMock(return_value=True)
    qq_reaction = AsyncMock(return_value=True)
    harness.qq.set_reaction = qq_reaction
    await router._react(discord, inbound("hi", channel=ChannelType.DISCORD), "👀")
    discord.set_reaction.assert_awaited_once()
    await router._react(harness.qq, inbound("hi"), "👀")
    qq_reaction.assert_not_awaited()

    await router._typing_and_progress(discord, inbound("hi", channel=ChannelType.DISCORD))
    assert discord.typing == []
    await router._typing_and_progress(harness.qq, inbound("hi"))
    assert harness.qq.typing == [("10", ChatScope.PRIVATE)]

    heartbeat = AsyncMock()
    router._typing_heartbeat = heartbeat
    original = harness.muse.send_message

    async def slow_send(*args, **kwargs):
        await asyncio.sleep(0)
        return await original(*args, **kwargs)

    harness.muse.send_message = slow_send
    inbound_message = inbound("hi", channel=ChannelType.DISCORD, chat_id="chan", user_id="1")
    await router._send_to_muse(
        "hi", None, None, ChannelType.DISCORD, message=inbound_message
    )
    heartbeat.assert_awaited_once_with(discord, inbound_message)

    qq_heartbeat = AsyncMock()
    router._typing_heartbeat = qq_heartbeat
    await router._send_to_muse(
        "hi", None, None, ChannelType.QQ, message=inbound("hi")
    )
    qq_heartbeat.assert_not_awaited()


async def test_media_disk_io_uses_worker_threads(monkeypatch, tmp_path):
    calls: list[str] = []
    original = asyncio.to_thread

    async def spy(func, *args, **kwargs):
        calls.append(getattr(func, "__name__", ""))
        return await original(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy)

    matrix_cfg = isolated_settings(
        tmp_path / "matrix",
        MATRIX_ENABLED=True,
        MATRIX_HOMESERVER="https://matrix.example.org",
        MATRIX_ACCESS_TOKEN="token",
    )
    matrix = MatrixAdapter(matrix_cfg)
    path = tmp_path / "upload.txt"
    path.write_text("hello", encoding="utf-8")

    async def fake_api(method, url_path, *, params=None, content=None, content_type=None, **_kwargs):
        assert content == b"hello"
        return {"content_uri": "mxc://server/file"}

    matrix._api = fake_api
    uploaded = await matrix._upload_media(
        Attachment(
            kind=AttachmentKind.FILE,
            filename="upload.txt",
            local_path=str(path),
            mime_type="text/plain",
        )
    )
    assert uploaded is not None and uploaded[0] == "mxc://server/file"
    assert "read_bytes" in calls

    line_cfg = isolated_settings(
        tmp_path / "line",
        LINE_ENABLED=True,
        LINE_CHANNEL_ACCESS_TOKEN="test-line-token",
        LINE_CHANNEL_SECRET="test-line-secret",
    )
    line = LineAdapter(line_cfg)

    class _Client:
        async def get(self, _url, *, headers=None, timeout=None):
            return httpx.Response(
                200, content=b"image-bytes", headers={"content-type": "image/png"}
            )

    line._client_for = lambda _url: _Client()
    attachment = await line._download_media("message-id", AttachmentKind.IMAGE, "photo.png")
    assert attachment is not None
    assert Path(attachment.local_path).read_bytes() == b"image-bytes"
    assert "write_bytes" in calls
    await line.stop()


async def test_matrix_persists_sync_token_and_sends_html(tmp_path):
    cfg = isolated_settings(
        tmp_path,
        MATRIX_ENABLED=True,
        MATRIX_HOMESERVER="https://matrix.example.org",
        MATRIX_USER_ID="@muse:matrix.example.org",
        MATRIX_ACCESS_TOKEN="syt_test",
    )
    first = MatrixAdapter(cfg)
    await first._save_sync_token("batch-42")
    token_path = tmp_path / "matrix_sync_token.txt"
    assert token_path.read_text(encoding="utf-8") == "batch-42"
    assert [path.name for path in tmp_path.iterdir() if path.name.startswith("matrix_sync_token")] == [
        "matrix_sync_token.txt"
    ]

    second = MatrixAdapter(cfg)
    second._start_sync = Mock()
    await second.start()
    assert second._next_batch == "batch-42"
    await second.stop()

    adapter = MatrixAdapter(cfg)
    adapter._resolved_user_id = "@muse:matrix.example.org"
    sent: list[dict] = []

    async def fake_api(method, path, *, json_body=None, **_kwargs):
        sent.append(json_body or {})
        return {"event_id": "$event"}

    adapter._api = fake_api
    await adapter.send(
        OutboundMessage(
            channel=ChannelType.MATRIX,
            chat_id="!room:example.org",
            scope=ChatScope.GROUP,
            text="**重要** <b>x</b>",
        )
    )
    assert sent[0]["format"] == "org.matrix.custom.html"
    assert sent[0]["body"] == "**重要** <b>x</b>"
    assert sent[0]["formatted_body"] == "<strong>重要</strong> &lt;b&gt;x&lt;/b&gt;"
    await adapter.stop()


def test_slack_formatter_renders_mrkdwn_and_keeps_code_blocks():
    raw = "**重点** 与 [链接](https://example.com/a_b)\n\n```python\nx = **raw**\n```"
    [rendered] = format_for_channel(raw, ChannelType.SLACK)
    assert "*重点*" in rendered
    assert "<https://example.com/a_b|链接>" in rendered
    assert "`**重点**`" not in rendered
    assert "```python\nx = **raw**\n```" in rendered


async def test_proxy_connectivity_candidate_can_disable_proxy_only(monkeypatch):
    cfg = isolated_settings(
        Path("."),
        PROXY_ENABLED=True,
        PROXY_ONLY=True,
        MUSE_PROXY="http://proxy.example:8080",
    )
    manager = ProxyManager(cfg)
    assert manager.proxy_only

    class _Response:
        status_code = 200
        is_success = True

        def json(self):
            return {"ip": "192.0.2.1"}

    seen_proxies: list[str | None] = []

    class _Client:
        def __init__(self, **kwargs):
            seen_proxies.append(kwargs.get("proxy"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return _Response()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    report = await manager.test_connectivity(ProxyUpdateRequest(enabled=False))
    assert report.ok is True
    assert report.proxy_only is False
    assert all(not item.via_proxy for item in report.results)
    assert all(proxy is None for proxy in seen_proxies)
    assert "拦截直连探测" not in " ".join(item.detail for item in report.results)


def test_doctor_covers_all_eleven_im_channels(tmp_path, capsys):
    settings = isolated_settings(
        tmp_path,
        MUSE_CONNECT_MOCK=False,
        MUSE_COOKIE="test-session",
        ONEBOT_ENABLED=True,
        QQ_BOT_ENABLED=True,
        TELEGRAM_ENABLED=True,
        FEISHU_ENABLED=True,
        DINGTALK_ENABLED=True,
        DISCORD_ENABLED=True,
        WECOM_ENABLED=True,
        SLACK_ENABLED=True,
        MATRIX_ENABLED=True,
        WHATSAPP_ENABLED=True,
        LINE_ENABLED=True,
    )
    assert main._doctor(settings) == 1
    output = capsys.readouterr().out
    for name in (
        "QQ",
        "官方 QQ Bot",
        "Telegram",
        "飞书",
        "钉钉",
        "Discord",
        "企业微信",
        "Slack",
        "Matrix",
        "WhatsApp",
        "LINE",
    ):
        assert f"{name}：" in output
    assert output.count("FAIL") >= 10


async def test_openai_tts_requests_opus_directly_for_ogg(tmp_path, monkeypatch):
    requested: list[dict] = []

    async def respond(request):
        requested.append(json.loads(request.content))
        return httpx.Response(200, content=b"OggSopus", headers={"content-type": "audio/ogg"})

    real_client = httpx.AsyncClient
    factory = Mock(
        side_effect=lambda **kwargs: real_client(
            transport=httpx.MockTransport(respond),
            trust_env=False,
            timeout=kwargs["timeout"],
        )
    )
    monkeypatch.setattr(tts_module.httpx, "AsyncClient", factory)
    monkeypatch.setattr(tts_module, "ffmpeg_available", lambda: False)
    settings = Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        TTS_PROVIDER="openai",
        TTS_API_KEY="test-key",
        TTS_API_BASE_URL="",
        TTS_MODEL="",
        TTS_RATE="+0%",
        TTS_VOICE="",
    )
    result = await tts_module.TTSClient(settings).synthesize("你好", tmp_path, fmt="ogg")
    assert requested[0]["response_format"] == "opus"
    assert result.suffix == ".ogg" and result.read_bytes() == b"OggSopus"
