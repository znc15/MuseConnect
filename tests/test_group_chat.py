"""Service-store group chat, account isolation, orchestration and IM integration."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from muse_connect.core.group_chat import BUSY, GroupChatManager
from muse_connect.core.push import normalize_push_route
from muse_connect.models import (
    Attachment,
    ChannelType,
    ChatScope,
    MuseReply,
    SessionBinding,
    utc_now,
)
from muse_connect.proxy import ProxyManager
from muse_connect.store import StateStore
from muse_connect.web import group_chat as web
from muse_connect.web.accounts import AccountManager
from muse_connect.web.app import AppContext
from tests.test_router import FakeMuse, inbound
from tests.test_router import harness as harness


async def test_store_pragmas_pruning_and_read_only(tmp_path):
    store = StateStore(tmp_path / "state.db")
    memory = StateStore(Path(":memory:"))
    reader = StateStore(store.db_path)

    async def pragma(db, key):
        return (await db.conn.execute_fetchall(f"PRAGMA {key}"))[0][0]

    try:
        await store.initialize()
        await memory.initialize()
        await reader.initialize(read_only=True)
        assert await pragma(store, "journal_mode") == "wal"
        assert await pragma(store, "synchronous") == 1
        assert await pragma(store, "busy_timeout") == await pragma(reader, "busy_timeout") == 5000
        assert await pragma(store, "foreign_keys") == await pragma(memory, "foreign_keys") == 1
        assert await pragma(memory, "journal_mode") == "memory"
        await store.conn.execute(
            "INSERT INTO handled_events(event_key,created_at) VALUES (?,?)",
            ("old", (utc_now() - timedelta(days=31)).isoformat()),
        )
        await store.conn.commit()
        assert await store.mark_event_handled("a")
        assert not await reader.is_event_handled("old")
        assert not await store.mark_event_handled("a")
        for key in ("b", "c", "d"):
            assert await store.mark_event_handled(key)
        await store.prune_handled_events(max_rows=2)
        assert not await reader.is_event_handled("a")
        assert not await reader.is_event_handled("b")
        assert await reader.is_event_handled("c")
        assert await reader.is_event_handled("d")
    finally:
        await reader.close()
        await memory.close()
        await store.close()


def admin(request: Request):
    if not request.headers.get("X-Admin"):
        raise HTTPException(401)


def stream_admin(request: Request):
    if request.query_params.get("stream") != "yes":
        raise HTTPException(403)


@pytest.fixture
async def room(harness):
    service = AppContext(
        harness.settings, harness.store, harness.muse, harness.router.channels, harness.router, None
    )
    accounts = AccountManager(service, ProxyManager(harness.settings), None)
    await accounts.initialize()
    manager = GroupChatManager(accounts, service)
    await manager.initialize()
    app = FastAPI()
    app.include_router(
        web.create_group_chat_router(manager, accounts, harness.settings, admin, stream_admin)
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-Admin": "1"}
        ) as client:
            response = await client.post("/api/groups", json={"name": "研究组"})
            assert response.status_code == 200, response.text
            gid = response.json()["group"]["group_id"]
            yield SimpleNamespace(
                manager=manager,
                client=client,
                gid=gid,
                url=f"/api/groups/{gid}",
                accounts=accounts,
                a=harness.muse,
                h=harness,
                queue=manager.subscribe(gid),
            )
    finally:
        await manager.close()
        await accounts.close()


async def add(room, name="甲", account="default", **kwargs):
    r = await room.client.post(
        room.url + "/members", json=dict(account_id=account, display_name=name, **kwargs)
    )
    assert r.status_code == 200, r.text
    return r.json()["member"]["member_id"]


async def pair(room):
    key = await room.accounts.save({"cookie": "demo-user-b"})
    async with room.accounts.use(key) as ctx:
        room.b = ctx.muse = ctx.router.muse = FakeMuse()
    room.a.reply_text = "甲的观点"
    room.b.reply_text = "乙的观点"
    room.bid = await add(room, "乙", key, sort_order=2)
    room.aid = await add(room, sort_order=1, role_prompt="负责分析")
    return key


async def bind(room, chat_id="100", **kwargs):
    data = {"channel": "qq", "scope": "group", "chat_id": chat_id, **kwargs}
    r = await room.client.post(room.url + "/outputs", json=data)
    assert r.status_code == 200, r.text
    return r.json()["output"]["binding_id"]


async def finish(room):
    events = []
    async with asyncio.timeout(3):
        while True:
            event = await room.queue.get()
            events.append(event)
            if event["type"] == "round_finished":
                return events


async def send(room, text="问题", **kwargs):
    result = await room.client.post(room.url + "/messages", json=dict(text=text, **kwargs))
    assert result.status_code == 200, result.text
    events = await finish(room)
    assert not [e for e in events if e["type"] == "member_error"]
    return result.json()


async def history(room):
    return (await room.client.get(room.url + "/messages")).json()["messages"]


async def test_crud_auth_archive_account_guard_and_cascades(room):
    c, url = room.client, room.url
    assert (await c.get("/api/groups", headers={"X-Admin": ""})).status_code == 401
    assert (await c.get(url + "/events")).status_code == 403
    assert (
        await c.get("/api/groups/missing/events?stream=yes", headers={"X-Admin": ""})
    ).status_code == 404
    group = (await c.get(url)).json()["group"]
    assert group["orchestration_mode"] == "mention_or_all"
    assert group["reply_strategy"] == "sequential" and group["max_auto_rounds"] == 1
    key = await pair(room)
    with pytest.raises(HTTPException, match="该账号仍在网页群聊中") as exc:
        await room.accounts.remove(key)
    assert exc.value.status_code == 409
    duplicate = await c.post(url + "/members", json={"display_name": "重复", "account_id": key})
    assert duplicate.status_code == 409
    member = url + "/members/" + room.bid
    r = await c.patch(member, json={"display_name": "编辑", "auto_reply": False})
    assert r.json()["member"]["display_name"] == "编辑"
    assert (await c.patch(member, json={"account_id": "default"})).status_code == 422
    assert (await c.patch(url, json={"name": "改名", "moderator_member_id": room.bid})).json()[
        "group"
    ]["name"] == "改名"
    assert (await c.delete(member)).json()["group"]["moderator_member_id"] is None
    await room.accounts.remove(key)
    await bind(room)
    await send(room)
    assert (await c.patch(url, json={"archived": True})).status_code == 200
    assert (await c.get("/api/groups")).json() == {"groups": []}
    assert len((await c.get("/api/groups?include_archived=true")).json()["groups"]) == 1
    assert (await c.post(url + "/messages", json={"text": "x"})).status_code == 409
    assert not await room.manager.handle_inbound(
        inbound("x", scope="group", chat_id="100", mentioned_bot=True)
    )
    assert (await c.delete(url)).json() == {"ok": True, "group_id": room.gid}
    assert (await c.get(url)).status_code == 404
    for table in ("group_members", "group_messages", "group_output_bindings"):
        assert not await room.h.store.conn.execute_fetchall(f"SELECT 1 FROM {table}")


async def test_sequential_delta_mentions_and_pagination(room):
    await pair(room)
    first = await send(room, "第一题")
    assert first["triggered_member_ids"] == [room.aid, room.bid]
    assert room.a.new_titles == room.b.new_titles == ["群聊: 研究组"]
    assert "[用户] 第一题" in room.a.sends[0][0] and "负责分析" in room.a.sends[0][0]
    assert "[甲] 甲的观点" in room.b.sends[0][0]
    assert room.a.sends[0][1] and room.b.sends[0][1]
    assert (await send(room, "@甲 第二题"))["triggered_member_ids"] == [room.aid]
    prompt = room.a.sends[1][0]
    assert "[乙] 乙的观点" in prompt and "第一题" not in prompt and "[甲]" not in prompt
    assert room.a.sends[1][1] == room.a.sends[0][1]
    assert len(room.a.new_titles) == len(room.b.sends) == 1
    await room.client.patch(room.url + "/members/" + room.bid, json={"auto_reply": False})
    assert (await send(room))["triggered_member_ids"] == [room.aid]
    assert (await send(room, mentioned_member_ids=[room.bid]))["triggered_member_ids"] == [room.bid]
    group = await room.manager.get_group(room.gid)
    rows = await history(room)
    assert group.members[1].last_synced_msg_id == rows[-1]["id"]
    assert group.members[1].muse_session_id == room.b.sends[-1][1]
    last = (await room.client.get(room.url + "/messages?limit=2")).json()
    assert last["messages"] == rows[-2:] and last["has_more"]
    earlier = (await room.client.get(room.url + f"/messages?before_id={rows[-2]['id']}")).json()
    assert earlier["messages"] == rows[:-2] and not earlier["has_more"]


async def test_parallel_barrier_and_moderator_summary(room):
    await pair(room)
    await room.client.patch(room.url, json={"reply_strategy": "parallel"})
    barrier = asyncio.Barrier(2)

    async def both(*args, **kwargs):
        await barrier.wait()
        return MuseReply(text="并行回复")

    room.a.send_message = AsyncMock(side_effect=both)
    room.b.send_message = AsyncMock(side_effect=both)
    await send(room)
    for bot in (room.a, room.b):
        assert "并行回复" not in bot.send_message.call_args.args[0]
    await room.client.patch(
        room.url, json={"orchestration_mode": "moderator", "moderator_member_id": room.aid}
    )
    room.a.send_message = AsyncMock(return_value=MuseReply(text="总结结果"))
    room.b.send_message = AsyncMock(return_value=MuseReply(text="讨论内容"))
    await bind(room, sync_mode="final_summary_only")
    assert (await send(room))["triggered_member_ids"] == [room.bid, room.aid]
    assert "[乙] 讨论内容" in room.a.send_message.call_args.args[0]
    assert "总结讨论" in room.a.send_message.call_args.args[0]
    rows = await history(room)
    assert rows[-1]["is_summary"] and not rows[-2]["is_summary"]
    assert [m.text for m in room.h.qq.sent] == ["[甲]\n总结结果"]


async def test_parallel_rounds_exchange_peer_context_without_own_echo(room):
    await pair(room)
    await room.client.patch(room.url, json={"reply_strategy": "parallel"})
    await send(room, "第一轮")
    assert "第一轮" in room.a.sends[0][0] and "第一轮" in room.b.sends[0][0]
    await send(room, "第二轮")
    prompt_a = room.a.sends[1][0]
    prompt_b = room.b.sends[1][0]
    assert "[乙] 乙的观点" in prompt_a and "第二轮" in prompt_a
    assert "[甲] 甲的观点" not in prompt_a and "第一轮" not in prompt_a
    assert "[甲] 甲的观点" in prompt_b and "第二轮" in prompt_b
    assert "[乙] 乙的观点" not in prompt_b and "第一轮" not in prompt_b


async def test_round_robin_and_summary_do_not_resend_attachments(room):
    await pair(room)
    await room.client.patch(
        room.url,
        json={
            "orchestration_mode": "round_robin",
            "max_auto_rounds": 2,
            "reply_strategy": "parallel",
        },
    )
    await room.client.post(
        room.url + "/messages",
        data={"text": "带附件", "mentioned_member_ids": json.dumps([room.aid, room.bid])},
        files={"files": ("once.txt", b"data", "text/plain")},
    )
    await finish(room)
    for sender in (room.a, room.b):
        assert sender.sends[0][2] and len(sender.sends) >= 2
        # Every member receives the trigger attachment on its first turn only.
        assert all(not entry[2] for entry in sender.sends[1:])


async def test_same_message_id_in_different_chats_is_not_deduplicated(room):
    await add(room)
    room.h.settings.qq_allowed_groups = "200,201"
    await bind(room, chat_id="200", inbound_trigger="always")
    await bind(room, chat_id="201", inbound_trigger="always")
    base = inbound(
        "跨群消息",
        chat_id="200",
        scope=ChatScope.GROUP,
        user_id="guest",
        user_name="小王",
        message_id="same-message-id",
    )
    assert await room.manager.handle_inbound(base)
    await finish(room)
    assert await room.manager.handle_inbound(base.model_copy(update={"chat_id": "201"}))
    await finish(room)
    rows = await history(room)
    assert [row["text"] for row in rows if row["sender_type"] == "im_user"] == [
        "跨群消息",
        "跨群消息",
    ]


async def test_round_robin_limit_and_first_round_mentions(room):
    await pair(room)
    for n in (0, 6):
        assert (await room.client.patch(room.url, json={"max_auto_rounds": n})).status_code == 422
    settings = {
        "orchestration_mode": "round_robin",
        "max_auto_rounds": 5,
        "reply_strategy": "parallel",
    }
    await room.client.patch(room.url, json=settings)
    await send(room, "@乙 轮流说")
    rows = await history(room)
    assert [r["sender_name"] for r in rows] == ["用户", "乙"] + ["甲", "乙"] * 4
    assert "[乙] 乙的观点" in room.a.sends[0][0]
    assert "[甲] 甲的观点" in room.b.sends[1][0]
    assert "轮流说" not in room.b.sends[1][0]


async def test_stop_busy_im_dedup_and_error_recovery(room):
    await pair(room)
    await bind(room, scope="private", chat_id="10")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    room.a.send_message = slow
    await room.client.post(room.url + "/messages", json={"text": "等"})
    await asyncio.wait_for(started.wait(), 2)
    assert (await room.manager.get_group(room.gid)).thinking_member_ids == [room.aid]
    r = await room.client.post(room.url + "/messages", json={"text": "重复"})
    assert r.status_code == 409 and r.json()["detail"] == BUSY
    for _ in range(2):
        assert await room.manager.handle_inbound(inbound("再问"))
    assert [m.text for m in room.h.qq.sent] == ["网页群聊正在讨论中，请稍后再发。"]
    assert (await room.client.post(room.url + "/stop")).json()["stopped"]
    assert cancelled.is_set() and not room.b.sends
    assert not (await room.manager.get_group(room.gid)).thinking_member_ids
    assert (await finish(room))[-1]["stopped"]
    assert not (await room.client.post(room.url + "/stop")).json()["stopped"]
    room.a.send_message = AsyncMock(side_effect=RuntimeError("offline"))
    await room.client.post(room.url + "/messages", json={"text": "重试"})
    events = await finish(room)
    assert any(e["type"] == "member_error" and e["member_id"] == room.aid for e in events)
    assert room.b.sends and len(await history(room)) == 3


async def test_outputs_uploads_manual_delivery_and_failures(room, monkeypatch):
    await pair(room)
    all_id = await bind(room, include_user_messages=True)
    await bind(room, "101", sync_mode="final_summary_only", include_attachments=False)
    manual = await bind(room, "102", sync_mode="manual_push", include_user_messages=True)
    failed = await bind(room, "103", channel="discord")
    room.a.reply_attachments = [
        Attachment(kind="image", filename="answer.png", local_path="answer.png")
    ]
    room.b.reply_attachments = [
        room.a.reply_attachments[0].model_copy(update={"url": "/api/media/answer.png"})
    ]
    url = room.url + "/messages"
    r = await room.client.post(
        url,
        data={"text": "读文件", "mentioned_member_ids": json.dumps([room.bid, room.aid])},
        files={"files": ("../readme.txt", b"content", "text/plain")},
    )
    assert r.status_code == 200, r.text
    events = await finish(room)
    assert sum(e["type"] == "delivery" for e in events) == 6
    file = r.json()["message"]["attachments"][0]
    assert file["filename"] == "readme.txt" and "local_path" not in file
    assert (room.h.settings.media_dir / file["url"].split("/")[-1]).read_bytes() == b"content"
    assert room.a.sends[0][2][0].filename == room.b.sends[0][2][0].filename == "readme.txt"
    sent = room.h.qq.sent
    assert [m.chat_id for m in sent] == ["100", "100", "100", "101"]
    assert sent[0].text == "[用户]\n读文件" and sent[0].attachments
    assert sent[1].text == "[甲]\n甲的观点" and sent[1].attachments
    assert sent[-1].text == "[乙]\n乙的观点" and not sent[-1].attachments
    rows = await history(room)
    assert (
        rows[2]["attachments"][0]["url"] == f"/api/media/answer.png?account={rows[2]['account_id']}"
    )
    assert rows[1]["deliveries"][0]["binding_id"] == all_id
    error = rows[1]["deliveries"][1]
    assert error["binding_id"] == failed and not error["ok"] and error["error"]
    r = await room.client.post(url + f"/{rows[1]['id']}/deliver", json={"binding_ids": [manual]})
    assert r.json()["ok"] and sent[-1].chat_id == "102" and sent[-1].attachments
    assert len((await history(room))[1]["deliveries"]) == 3
    outputs = room.url + "/outputs/"
    assert (await room.client.post(outputs + manual + "/test")).json() == {
        "ok": True,
        "error": None,
    }
    assert (await room.client.post(outputs + failed + "/test")).json()["error"]
    assert (await room.client.delete(outputs + failed)).json()["ok"]
    assert (await room.client.post(outputs + failed + "/test")).status_code == 404
    assert (
        await room.client.post(url, json={"attachments": [{"local_path": "forbidden"}]})
    ).status_code == 400
    assert (await room.client.post(url, files=[("files", ("a", b"x"))] * 11)).status_code == 400
    assert web._MAX_BYTES == 50 * 1024 * 1024
    monkeypatch.setattr(web, "_MAX_BYTES", 2)
    assert (await room.client.post(url, files={"files": ("a", b"xxx")})).status_code == 413
    invalid = await room.client.post(
        url, data={"mentioned_member_ids": "missing"}, files={"files": ("a", b"xx")}
    )
    assert invalid.status_code == 422
    assert len(list(room.h.settings.media_dir.iterdir())) == 1


async def test_inbound_group_prefix_mention_echo_guard_and_passthrough(room):
    await add(room)
    origin = await bind(room, include_user_messages=True, inbound_prefix="群聊:")
    await bind(room, chat_id="101", inbound_enabled=False, include_user_messages=True)
    group = inbound("日常", chat_id="100", scope=ChatScope.GROUP, user_id="guest", user_name="小王")
    assert not await room.manager.handle_inbound(group)
    assert not await room.manager.handle_inbound(
        group.model_copy(update={"chat_id": "101", "mentioned_bot": True})
    )
    room.h.settings.qq_allowed_groups = ""
    assert not await room.manager.handle_inbound(group.model_copy(update={"mentioned_bot": True}))
    room.h.settings.qq_allowed_groups = "100"
    prefixed = group.model_copy(update={"text": "群聊: 请分析"})
    await room.h.router.handle_inbound(prefixed)
    await finish(room)
    await room.h.router.handle_inbound(prefixed)
    rows = await history(room)
    assert len(rows) == 2
    assert rows[0]["source_binding_id"] == origin and rows[0]["source_channel"] == "qq"
    assert rows[0]["sender_type"] == "im_user" and rows[0]["sender_name"] == "小王"
    assert rows[0]["text"] == "请分析" and "[小王] 请分析" in room.a.sends[0][0]
    sent = room.h.qq.sent
    assert [(m.chat_id, m.text) for m in sent] == [
        ("101", "[小王]\n请分析"),
        ("100", f"[甲]\n{room.a.reply_text}"),
        ("101", f"[甲]\n{room.a.reply_text}"),
    ]
    manual = await room.manager.deliver_message(room.gid, rows[0]["id"], [origin])
    assert not manual["deliveries"] and len(sent) == 3
    await room.h.router.handle_inbound(
        group.model_copy(update={"message_id": "2", "mentioned_bot": True})
    )
    await finish(room)
    assert len(room.a.sends) == 2
    for cmd in ("/push", "/status", "/yolo", "/approve", "/proxy", "/sync", "/info", "/new"):
        assert not await room.manager.handle_inbound(
            group.model_copy(update={"text": cmd, "mentioned_bot": True})
        )
    hook = AsyncMock(wraps=room.manager.handle_inbound)
    room.h.router.group_inbound = room.accounts.group_inbound = hook
    await room.h.router.handle_inbound(group.model_copy(update={"text": "/help@bot"}))
    hook.assert_awaited_once()
    assert "当前会话" in sent[-1].text and len(await history(room)) == 4
    await room.client.patch(room.url + "/outputs/" + origin, json={"inbound_trigger": "always"})
    await room.h.router.handle_inbound(group.model_copy(update={"message_id": "3"}))
    await finish(room)
    assert len(room.a.sends) == 3


async def test_private_direct_and_thread_scoping(room):
    await add(room)
    await bind(room, chat_id="10", scope="private", inbound_prefix="!")
    assert not await room.manager.handle_inbound(inbound("x", user_id="999"))
    assert not await room.manager.handle_inbound(inbound("x", chat_id="11"))
    assert await room.accounts.dispatch(inbound("直接发", thread_id="ignored"))
    await finish(room)
    assert (await history(room))[0]["text"] == "直接发"
    await bind(
        room,
        chat_id="-100",
        scope="group",
        channel="telegram",
        thread_id="007",
        inbound_trigger="always",
    )
    message = inbound(
        "",
        channel="telegram",
        scope="group",
        chat_id="-100",
        thread_id="9",
        message_id="file",
        attachments=[Attachment(kind="file", filename="a.txt")],
    )
    assert not await room.manager.handle_inbound(message)
    await room.h.router.handle_inbound(message.model_copy(update={"thread_id": "7"}))
    await finish(room)
    assert room.a.sends[-1][2][0].filename == "a.txt"
    assert room.h.telegram.sent[-1].thread_id == "7"


async def test_binding_uniqueness_route_normalization_and_candidates(room):
    c = room.client
    url = room.url + "/outputs"
    other = (await c.post("/api/groups", json={"name": "其他"})).json()["group"]["group_id"]
    target = f"/api/groups/{other}/outputs"
    data = dict(channel="telegram", scope="group", chat_id="-100", thread_id="007")
    binding = await bind(room, **data)
    data["thread_id"] = "7"
    assert (await c.post(url, json=data)).status_code == 409
    assert (await c.post(target, json=data)).status_code == 409
    assert (await c.post(target, json=data | {"thread_id": "0"})).status_code == 422
    outbound = (await c.post(target, json=data | {"inbound_enabled": False})).json()["output"]
    path = target + "/" + outbound["binding_id"]
    assert (await c.patch(path, json={"inbound_enabled": True})).status_code == 409
    assert (await c.patch(url + "/" + binding, json={"enabled": False})).status_code == 200
    assert (await c.patch(path, json={"inbound_enabled": True})).status_code == 200
    assert (await c.patch(url + "/" + binding, json={"enabled": True})).status_code == 409
    assert (await c.delete(url + "/" + outbound["binding_id"])).status_code == 404
    route = normalize_push_route(data | {"label": "主题"})
    room.h.router.push_manager.config.routes.append(route)
    for item in (route, normalize_push_route({"channel": "qq", "chat_id": "10"})):
        await room.h.store.upsert_binding(
            SessionBinding(
                channel=ChannelType(item.channel),
                scope=item.scope,
                conversation_key=item.route_id,
                chat_id=item.chat_id,
            )
        )
    candidates = (await c.get(url + "/candidates")).json()["candidates"]
    assert [r["route_id"] for r in candidates] == ["telegram:group:-100:topic:7", "qq:private:10"]
    assert candidates[0]["label"] == "主题"
    created = await c.post(url, json=candidates[1])
    assert created.json()["output"]["route_id"] == "qq:private:10"


async def test_sse_ping_event_and_unsubscribe(room, monkeypatch):
    monkeypatch.setattr(web, "_HEARTBEAT_SECONDS", 0.02)
    stream = web._stream(room.manager, room.gid)
    assert await asyncio.wait_for(anext(stream), 1) == "event: ping\ndata: {}\n\n"
    await add(room)
    line = await asyncio.wait_for(anext(stream), 1)
    assert line.startswith("event: group_event\n")
    assert json.loads(line.split("data: ")[1]) == {"type": "group_updated", "group_id": room.gid}
    await stream.aclose()
    assert room.manager._subscribers[room.gid] == {room.queue}


async def test_simultaneous_sends_and_immediate_stop(room):
    await add(room)

    async def pending(*args, **kwargs):
        await asyncio.Future()

    room.a.send_message = pending
    requests = [room.client.post(room.url + "/messages", json={"text": str(n)}) for n in range(2)]
    results = await asyncio.gather(*requests)
    assert sorted(response.status_code for response in results) == [200, 409]
    assert await room.manager.stop_round(room.gid)
    await finish(room)
    assert len(await history(room)) == 1
    result = await room.manager.send_message(room.gid, "马上停止")
    assert await room.manager.stop_round(room.gid)
    events = await finish(room)
    assert events[-1]["round_id"] == result["round_id"]
    assert not (await room.manager.get_group(room.gid)).active_round_id


async def test_disabled_member_and_moderator_fallback(room):
    await pair(room)
    await room.client.patch(room.url + "/members/" + room.bid, json={"enabled": False})
    assert not (await send(room, "@乙"))["triggered_member_ids"]
    assert not room.a.sends and not room.b.sends
    await room.client.patch(room.url, json={"orchestration_mode": "moderator"})
    assert (await send(room))["triggered_member_ids"] == [room.aid]
    assert (await history(room))[-1]["is_summary"]
