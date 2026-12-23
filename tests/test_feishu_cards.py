"""Feishu interactive cards: approvals, option widgets, clicks and fallbacks."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from muse_connect.channels.base import ChannelRegistry
from muse_connect.channels.feishu import (
    FeishuAdapter,
    FeishuFrame,
    decode_feishu_frame,
    encode_feishu_frame,
)
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    ApprovalChoice,
    ApprovalRequest,
    ChannelType,
    ChatScope,
    InboundMessage,
    MuseChoiceGroup,
    MuseMessage,
    MuseReply,
    OutboundMessage,
)
from muse_connect.muse.approvals import ApprovalChoiceError
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.store import StateStore
from tests.test_qqbot_feishu import (
    _FEISHU_MESSAGES,
    _VERIFICATION,
    _feishu_auth,
    _json,
    _MockHTTP,
    _ok,
    _settings,
)


class _Feishu:
    """Records what reaches the Feishu API, and can refuse cards or updates."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.posts: list[tuple[str, dict[str, Any], str]] = []
        self.patches: list[tuple[str, dict[str, Any]]] = []
        self.reject_cards = self.reject_patches = False
        _MockHTTP(monkeypatch, self._respond)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith(_FEISHU_MESSAGES):
            return _feishu_auth(request)
        body = json.loads(request.content)
        if request.method == "PATCH":
            if self.reject_patches:
                return _ok({"code": 230031})
            self.patches.append((path.rsplit("/", 1)[1], json.loads(body["content"])))
            return _ok({"code": 0, "data": {}})
        if self.reject_cards and body["msg_type"] == "interactive":
            return _ok({"code": 230099})
        self.posts.append((body["msg_type"], json.loads(body["content"]), path))
        return _ok({"code": 0, "data": {"message_id": f"om_{len(self.posts)}"}})


def _buttons(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in card["body"]["elements"] if e["tag"] == "button"]


def _click(
    button: dict[str, Any], message_id: str, *, user: str = "ou_admin", event_id: str = "e1"
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_type": "card.action.trigger",
            "event_id": event_id,
            "token": _VERIFICATION,
        },
        "event": {
            "operator": {"open_id": user},
            "action": {"tag": "button", "value": button["behaviors"][0]["value"]},
            "context": {"open_message_id": message_id, "open_chat_id": "oc_private"},
        },
    }


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    api = _Feishu(monkeypatch)
    settings = _settings(
        tmp_path,
        QQ_BOT_ENABLED=False,
        FEISHU_ADMIN_USERS="ou_admin",
        FEISHU_ALLOWED_USERS="ou_admin,ou_guest",
        FEISHU_ALLOWED_GROUPS="oc_group",
    )
    adapter = FeishuAdapter(settings)
    registry = ChannelRegistry()
    registry.register(adapter)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    router = MessageRouter(settings, muse, store, registry)
    adapter.set_inbound_handler(router.handle_inbound)
    await adapter.start()

    async def click(payload: dict[str, Any]) -> dict[str, Any]:
        status, response = await adapter.handle_webhook(_json(payload), {})
        assert status == 200
        for task in tuple(adapter._inbound_tasks):
            await task
        return response

    yield api, adapter, router, muse, click
    await adapter.stop()
    await store.close()


def _approval(muse: MockMuseGateway) -> ApprovalRequest:
    approval = muse.enqueue_approval(
        "读取知识库？", "Muse 想查看 <at id=all></at>\nHost：example-host"
    )
    choices = [
        ApprovalChoice(id="allow_once", label="Allow for this task", style="primary"),
        ApprovalChoice(id="allow_always:site", label="Always allow this site", style="primary"),
        ApprovalChoice(id="deny", label="Deny", style="danger"),
    ]
    muse._approvals[approval.approval_id].choices = choices
    return approval.model_copy(update={"choices": choices})


async def test_approval_card_click_settles_once(rig: Any) -> None:
    api, _, router, muse, click = rig
    approval = _approval(muse)
    await router.handle_approval_event(approval)
    [(kind, card, _)] = api.posts
    assert kind == "interactive" and card["config"]["update_multi"] is True
    assert card["header"]["title"]["content"] == "读取知识库？"
    body = card["body"]["elements"][0]["text"]
    assert body == {"tag": "plain_text", "content": approval.description}  # Shown literally.
    allow, always, deny = _buttons(card)
    assert [b["text"]["content"] for b in (allow, always, deny)] == [
        "本次任务允许",
        "始终允许此站点",
        "拒绝",
    ]
    assert "confirm" in always and "confirm" not in allow and deny["type"] == "danger"
    notation = card["body"]["elements"][-1]
    assert notation["tag"] == "markdown" and notation["text_size"] == "notation"
    assert f"/approve {approval.approval_id}" in notation["content"]

    assert (await click(_click(deny, "om_1")))["toast"]["type"] == "info"
    assert muse._approvals[approval.approval_id].status == "denied"
    [(message_id, settled)] = api.patches  # One card, although addressed by two chat IDs.
    assert message_id == "om_1" and not _buttons(settled)
    detail, status = settled["body"]["elements"]
    assert detail["text"]["content"] == approval.description
    assert status["content"] == "**已拒绝**"

    await click(_click(allow, "om_1", event_id="e2"))
    assert muse._approvals[approval.approval_id].status == "denied"
    assert len(api.patches) == 1 and len(api.posts) == 1


async def test_only_admin_can_click_an_approval(rig: Any) -> None:
    api, _, router, muse, click = rig
    approval = _approval(muse)
    await router.handle_approval_event(approval)
    allow = _buttons(api.posts[0][1])[0]
    await click(_click(allow, "om_1", user="ou_guest"))
    assert muse._approvals[approval.approval_id].status == "pending" and not api.patches
    await click(_click(allow, "om_1", user="ou_stranger", event_id="e2"))
    assert muse._approvals[approval.approval_id].status == "pending"


async def test_a_closed_approval_says_so(rig: Any, monkeypatch: Any) -> None:
    api, _, router, muse, click = rig
    approval = _approval(muse)
    await router.handle_approval_event(approval)

    async def closed(*_: Any, **__: Any) -> None:
        raise ApprovalChoiceError("该审批已结束或不存在。")

    monkeypatch.setattr(muse, "decide_approval", closed)
    await click(_click(_buttons(api.posts[0][1])[0], "om_1"))
    assert "已结束" in api.posts[-1][1]["text"]


async def test_failures_fall_back_to_text(rig: Any) -> None:
    api, adapter, router, muse, click = rig
    approval = _approval(muse)
    api.reject_cards = True
    await router.handle_approval_event(approval)
    [(kind, content, _)] = api.posts
    assert kind == "text" and f"/approve {approval.approval_id}" in content["text"]

    option = [[{"text": "选项甲", "callback_data": "pick:x_1"}]]
    await adapter.send(
        OutboundMessage(
            channel=ChannelType.FEISHU, chat_id="ou_admin", text="选一个", buttons=option
        )
    )
    assert "1. 选项甲" in api.posts[1][1]["text"]

    api.reject_cards, api.reject_patches = False, True
    second = _approval(muse)
    await router.handle_approval_event(second)
    await click(_click(_buttons(api.posts[2][1])[0], "om_3"))
    assert muse._approvals[second.approval_id].status == "approved"
    assert "已同意" in api.posts[3][1]["text"]  # The user still sees the result.


async def test_pushed_options_become_buttons_and_answer_once(rig: Any, monkeypatch: Any) -> None:
    api, _, router, muse, click = rig
    sent: list[str] = []

    async def reply(text: str, **_: Any) -> MuseReply:
        sent.append(text)
        return MuseReply(text="好的", messages=[MuseMessage(text="好的")])

    monkeypatch.setattr(muse, "send_message", reply)
    long = "不是我，帮我看看怎么处理，并且把最近的登录记录都列出来"
    text, buttons = router._format_choices_for_channel(
        ChannelType.FEISHU,
        "feishu:private:ou_admin",  # Proactive pushes address the user by open_id.
        "是你在登录吗？",
        [MuseChoiceGroup(options=["是我", long])],
        session_id=None,
    )
    await router._deliver(
        router.channels.get(ChannelType.FEISHU), "ou_admin", text, buttons=buttons
    )
    card = api.posts[0][1]
    assert f"2. {long}" in card["body"]["elements"][0]["content"]
    first, second = _buttons(card)
    assert first["text"]["content"] == "1. 是我" and second["text"]["content"].endswith("…")

    await click(_click(second, "om_1"))
    again = await click(_click(first, "om_1", event_id="e2"))
    assert sent == [long] and "已提交过" in again["toast"]["content"]
    [(message_id, settled)] = api.patches
    assert message_id == "om_1" and not _buttons(settled)
    assert f"✓ 已选择：{long}" in settled["body"]["elements"][0]["content"]
    assert api.posts[1][:2] == ("text", {"text": "好的"})


async def test_group_click_keeps_thread_and_stale_button_is_refused(rig: Any) -> None:
    _, adapter, _, _, _ = rig
    seen: list[Any] = []

    async def receive(message: Any) -> None:
        seen.append(message)

    adapter.set_inbound_handler(receive)
    value = {"data": "pick:b_1", "scope": "group", "thread_id": "omt_1"}
    payload = _click({"behaviors": [{"value": value}]}, "om_9")
    await adapter.handle_webhook(_json(payload), {})
    for task in tuple(adapter._inbound_tasks):
        await task
    assert seen[0].scope == ChatScope.GROUP and seen[0].thread_id == "omt_1"
    assert seen[0].text == "/pick b_1" and seen[0].mentioned_bot

    payload = _click({"behaviors": [{"value": {"data": "rm:x"}}]}, "om_9", event_id="e3")
    _, response = await adapter.handle_webhook(_json(payload), {})
    assert response["toast"]["type"] == "error"
    bad = _click({"behaviors": [{"value": value}]}, "om_8", event_id="e4")
    bad["header"]["token"] = "forged"
    assert (await adapter.handle_webhook(_json(bad), {}))[0] == 401
    assert len(seen) == 1


async def test_long_connection_ack_carries_the_toast(rig: Any) -> None:
    _, adapter, _, _, _ = rig
    payload = _json(_click({"behaviors": [{"value": {"data": "nope"}}]}, "om_1"))
    frame = FeishuFrame(service=1, method=1, headers=(("type", "event"),), payload=payload)

    class Socket:
        sent: list[bytes] = []

        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield encode_feishu_frame(frame)

        async def send(self, data: bytes) -> None:
            self.sent.append(data)

    await adapter._read_frames(Socket())  # type: ignore[arg-type]
    ack = decode_feishu_frame(Socket.sent[0])
    assert replace(ack, payload=payload) == frame
    body = json.loads(ack.payload)
    assert body["code"] == 200 and "toast" in json.loads(base64.b64decode(body["data"]))


async def test_long_content_is_never_hidden_behind_buttons(rig: Any) -> None:
    api, adapter, router, muse, _ = rig
    lines = "\n".join(f"第 {i} 行" for i in range(1500))
    approval = _approval(muse).model_copy(update={"description": lines})
    await router.handle_approval_event(approval)
    assert {kind for kind, _, _ in api.posts} == {"text"}
    shown = "\n".join(content["text"] for _, content, _ in api.posts)
    assert all(line in shown for line in ("第 0 行", "第 700 行", "第 1499 行"))

    api.posts.clear()
    await adapter.send(
        OutboundMessage(
            channel=ChannelType.FEISHU,
            chat_id="ou_admin",
            text=lines,
            buttons=[[{"text": "好", "callback_data": "pick:x_1"}]],
        )
    )
    assert [kind for kind, _, _ in api.posts][-1] == "interactive"
    assert "第 0 行" in api.posts[0][1]["text"] and len(api.posts) > 2


@pytest.mark.parametrize("address", ["oc_private", "ou_admin"])
@pytest.mark.parametrize("admin", [True, False])
async def test_options_only_answer_the_session_that_asked(
    rig: Any, monkeypatch: Any, address: str, admin: bool
) -> None:
    api, _, router, muse, click = rig
    sent: list[tuple[str, str | None]] = []

    async def reply(text: str, *, session_id: str | None = None, **_: Any) -> MuseReply:
        sent.append((text, session_id))
        return MuseReply(text="好的", messages=[MuseMessage(text="好的")])

    monkeypatch.setattr(muse, "send_message", reply)
    if not admin:
        monkeypatch.setattr(router, "_is_admin", lambda *_: False)
        monkeypatch.setattr(router, "_allowlists", lambda _: (set(), {"ou_admin"}, set()))

    async def command(text: str, message_id: str) -> str:
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.FEISHU,
                chat_id="oc_private",
                user_id="ou_admin",
                message_id=message_id,
                text=text,
            )
        )
        binding = await router.store.get_binding("feishu:private:oc_private")
        assert binding and binding.muse_session_id
        return binding.muse_session_id

    async def ask(session_id: str | None, option: str) -> tuple[str, dict[str, Any]]:
        text, buttons = router._format_choices_for_channel(
            ChannelType.FEISHU,
            f"feishu:private:{address}",
            "选哪个？",
            [MuseChoiceGroup(options=[option])],
            session_id=session_id,
        )
        adapter = router.channels.get(ChannelType.FEISHU)
        await router._deliver(adapter, address, text, buttons=buttons)
        return f"om_{len(api.posts)}", _buttons(api.posts[-1][1])[0]

    first = await command("/new A", "m1")
    old_id, old = await ask(first, "只给 A")
    second = await command("/new B", "m2")

    await click(_click(old, old_id, event_id="old"))
    settled = json.dumps(api.patches[-1][1], ensure_ascii=False)
    assert api.patches[-1][0] == old_id
    if admin:
        assert sent == [("只给 A", first)] and "✓ 已选择：只给 A" in settled
    else:
        assert not sent and "另一个 Muse 会话" in api.posts[-1][1]["text"]
        assert "已失效" in settled and "已选择" not in settled
    sent.clear()

    new_id, new = await ask(second, "给 B")
    await click(_click(new, new_id, event_id="new"))
    assert sent == [("给 B", second)]
    assert "✓ 已选择：给 B" in json.dumps(api.patches[-1][1], ensure_ascii=False)

    if admin:  # A push from the main chat is answered there, and the chat stays on B.
        main_id, main = await ask(None, "给主对话")
        await click(_click(main, main_id, event_id="main"))
        assert sent[-1] == ("给主对话", None)
        # Without a card, /pick must also use the options shown last, not older ones.
        batches = [("oc_private", "子会话选项", second), ("ou_admin", "主对话选项", None)]
        target = {"channel": ChannelType.FEISHU, "scope": ChatScope.PRIVATE, "thread_id": None}
        target |= {"label": "", "source": "admin"}

        async def push(owner: str, option: str, session_id: str | None) -> int:
            result = await router._deliver_push(
                [target | {"chat_id": owner}],
                "选哪个？",
                choices=[MuseChoiceGroup(options=[option])],
                session_id=session_id,
            )
            return result["sent_count"]

        for order in (batches, batches[::-1]):
            for batch in order:
                assert await push(*batch) == 1
            await command("/pick 1", "m3")
            assert sent[-1] == order[-1][1:]

        # Options that never arrived must not replace the ones the user can see.
        assert await push(*batches[0]) == 1
        with monkeypatch.context() as broken:
            broken.setattr(router, "_deliver", AsyncMock(side_effect=RuntimeError))
            assert await push(*batches[1]) == 0
        await command("/pick 1", "m4")
        assert sent[-1] == batches[0][1:]
        binding = await router.store.get_binding("feishu:private:oc_private")
        assert binding.muse_session_id == second
