"""Tests for Muse [[hatch_widget:...]] stripping and interactive option widgets."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.channels.telegram import _callback_command
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    MuseChoiceGroup,
    MuseMessage,
    MuseReply,
    OutboundMessage,
)
from muse_connect.muse.gateway import _event_text, _extract_choices
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.store import StateStore


class _RecordingAdapter(ChannelAdapter):
    def __init__(self, channel_type: ChannelType) -> None:
        super().__init__()
        self.channel_type = channel_type
        self.sent: list[OutboundMessage] = []
        self.edited: list[tuple[str, str, str, list[list[dict[str, str]]] | None]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, message: OutboundMessage) -> str | None:
        self.sent.append(message)
        return f"msg-{len(self.sent)}"

    async def edit_progress(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        buttons: list[list[dict[str, str]]] | None = None,
    ) -> bool:
        self.edited.append((chat_id, message_id, text, buttons))
        return True

    def status(self) -> ChannelStatus:
        return ChannelStatus(channel=self.channel_type, enabled=True, connected=True, detail="ok")


def test_gateway_strips_hatch_widget_placeholder_and_extracts_choices() -> None:
    event: dict[str, Any] = {
        "event_name": "message.assistant",
        "seq": 42,
        "payload": {
            "status": "completed",
            "message_id": "m-42",
            "display_text": (
                "我这边查不到 Codex 授权后有没有实际下单或动过持仓，邮件里也没写，得你自己在 OKX App 里核对一下。\n\n"
                "[[hatch_widget:widget-e5f321bf-42ca-47a7-a5fa-0b6a2959f7f7]]"
            ),
            "widgets": [
                {
                    "widget_id": "widget-e5f321bf-42ca-47a7-a5fa-0b6a2959f7f7",
                    "kind": "option",
                    "data": {"options": ["是我本人操作的", "不是我操作的"]},
                    "state": {"data": {}},
                }
            ],
        },
    }
    text = _event_text(event)
    assert "hatch_widget" not in text
    assert text.endswith("核对一下。")

    choices = _extract_choices(event)
    assert len(choices) == 1
    assert choices[0].widget_id == "widget-e5f321bf-42ca-47a7-a5fa-0b6a2959f7f7"
    assert choices[0].options == ["是我本人操作的", "不是我操作的"]
    assert choices[0].selected is None


def test_gateway_strips_placeholder_even_without_widgets_and_preserves_selected() -> None:
    streaming_event = {
        "event_name": "message.assistant",
        "payload": {
            "display_text": "先确认一下：\n\n[hatch_widget:widget-123]\n\n补充说明",
        },
    }
    assert _event_text(streaming_event) == "先确认一下：\n\n补充说明"

    picked_event = {
        "event_name": "message.assistant",
        "payload": {
            "widgets": [
                {
                    "widget_id": "w-2",
                    "kind": "option",
                    "data": {"options": ["同意", "拒绝"]},
                    "state": {"data": {"selectedText": "同意"}},
                }
            ]
        },
    }
    choices = _extract_choices(picked_event)
    assert len(choices) == 1 and choices[0].selected == "同意"


def test_telegram_callback_command_maps_pick_tokens() -> None:
    assert _callback_command("pick:b1_1") == "/pick b1_1"
    assert _callback_command("pick:") is None


async def test_telegram_choice_buttons_and_click_roundtrip(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        MUSE_CONNECT_MOCK=True,
        TELEGRAM_ENABLED=True,
        TELEGRAM_ADMIN_USERS="20",
    )
    store = StateStore(Path(":memory:"))
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    tg = _RecordingAdapter(ChannelType.TELEGRAM)
    channels.register(tg)
    router = MessageRouter(settings, muse, store, channels)

    try:
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.TELEGRAM,
                chat_id="20",
                user_id="20",
                scope=ChatScope.PRIVATE,
                message_id="100",
                text="请帮我核对一下",
                mentioned_bot=True,
            )
        )
        assert len(tg.sent) == 1
        outbound = tg.sent[0]
        assert "hatch_widget" not in outbound.text
        assert outbound.buttons is not None
        assert len(outbound.buttons) == 2
        assert [row[0]["text"] for row in outbound.buttons] == ["是我本人操作的", "不是我操作的"]
        cb_data = outbound.buttons[0][0]["callback_data"]
        assert cb_data.startswith("pick:") and len(cb_data.encode("utf-8")) <= 64

        # Simulate clicking the first button on Telegram
        cmd = _callback_command(cb_data)
        assert cmd is not None
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.TELEGRAM,
                chat_id="20",
                user_id="20",
                scope=ChatScope.PRIVATE,
                message_id="msg-1",
                text=cmd,
                mentioned_bot=True,
                raw={"callback_query": {"id": "cb-1", "data": cb_data}},
            )
        )
        # Original card edited to clear buttons and mark selection
        assert len(tg.edited) == 1
        assert tg.edited[0][3] == []
        assert "✓ 已选择：是我本人操作的" in tg.edited[0][2]
        # Follow-up reply from Muse received the chosen option text
        assert len(tg.sent) == 2
        assert "是我本人操作的" in tg.sent[1].text

        # Second click on sibling button is cleanly rejected without re-sending to Muse
        sibling_cmd = _callback_command(outbound.buttons[1][0]["callback_data"])
        assert sibling_cmd is not None
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.TELEGRAM,
                chat_id="20",
                user_id="20",
                scope=ChatScope.PRIVATE,
                message_id="msg-1",
                text=sibling_cmd,
                mentioned_bot=True,
                raw={"callback_query": {"id": "cb-2"}},
            )
        )
        assert "已失效" in tg.sent[-1].text
    finally:
        await store.close()


async def test_non_telegram_im_formats_numbered_options_and_supports_pick_command(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        MUSE_CONNECT_MOCK=True,
        FEISHU_ENABLED=True,
        FEISHU_ADMIN_USERS="ou_admin",
    )
    store = StateStore(Path(":memory:"))
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    feishu = _RecordingAdapter(ChannelType.FEISHU)
    channels.register(feishu)
    router = MessageRouter(settings, muse, store, channels)

    try:
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.FEISHU,
                chat_id="oc_chat_1",
                user_id="ou_admin",
                scope=ChatScope.PRIVATE,
                message_id="om_1",
                text="核对一下授权",
                mentioned_bot=True,
            )
        )
        assert len(feishu.sent) == 1
        assert not feishu.sent[0].buttons
        assert "1. 是我本人操作的" in feishu.sent[0].text
        assert "2. 不是我操作的" in feishu.sent[0].text
        assert "/pick" in feishu.sent[0].text

        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.FEISHU,
                chat_id="oc_chat_1",
                user_id="ou_admin",
                scope=ChatScope.PRIVATE,
                message_id="om_2",
                text="/pick 2",
                mentioned_bot=True,
            )
        )
        assert len(feishu.sent) == 2
        assert "不是我操作的" in feishu.sent[1].text
    finally:
        await store.close()


async def test_proactive_push_delivers_telegram_choice_buttons_and_qq_numbered_text(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        MUSE_CONNECT_MOCK=True,
        PROACTIVE_PUSH_TARGETS="qq,telegram",
        QQ_ADMIN_USERS="10001",
        TELEGRAM_ADMIN_USERS="20002",
    )
    store = StateStore(Path(":memory:"))
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    qq = _RecordingAdapter(ChannelType.QQ)
    tg = _RecordingAdapter(ChannelType.TELEGRAM)
    channels.register(qq)
    channels.register(tg)
    router = MessageRouter(settings, muse, store, channels)

    try:
        proactive = MuseMessage(
            seq=99,
            message_id="m-99",
            role="assistant",
            text="检测到异常登录，请确认是否为本人操作。",
            choices=[
                MuseChoiceGroup(
                    widget_id="widget-abc",
                    options=["是我本人操作的", "不是我操作的"],
                )
            ],
        )
        await router.handle_proactive_message(proactive)
        assert len(tg.sent) == 1
        assert tg.sent[0].buttons is not None
        assert [r[0]["text"] for r in tg.sent[0].buttons] == ["是我本人操作的", "不是我操作的"]
        assert len(qq.sent) == 1
        assert "1. 是我本人操作的" in qq.sent[0].text
        assert "2. 不是我操作的" in qq.sent[0].text
    finally:
        await store.close()


def test_muse_reply_model_preserves_choices() -> None:
    reply = MuseReply(
        text="请选择",
        choices=[MuseChoiceGroup(widget_id="w1", options=["A", "B"])],
    )
    dumped = reply.model_dump(mode="json")
    assert dumped["choices"] == [{"widget_id": "w1", "options": ["A", "B"], "selected": None}]
