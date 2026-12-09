import re

import pytest

from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.formatter import (
    format_for_channel,
    markdown_to_plain_text,
    split_message,
    strip_muse_placeholders,
)
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    ApprovalChoice,
    ApprovalRequest,
    ChannelStatus,
    ChannelType,
    ChatScope,
    MuseMessage,
    OutboundMessage,
)
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.store import StateStore


def test_empty_and_short_messages() -> None:
    assert split_message("", 20) == []
    text = "说明\n```sh\necho ok\n```\n下一步"
    assert split_message(text, len(text)) == [text]


@pytest.mark.parametrize(
    ("text", "limit", "first"),
    [
        ("甲乙\n\n丙丁\n戊己庚辛壬癸", 9, "甲乙\n\n"),
        ("第一行。\n第二行内容较长。", 9, "第一行。\n"),
        ("第一句。第二句话较长！", 7, "第一句。"),
        ("Hello world. Next sentence.", 15, "Hello world."),
        ("ab cd efghijklmn", 8, "ab cd "),
        ("abcdefghij", 4, "abcd"),
    ],
)
def test_split_prefers_natural_boundaries(text: str, limit: int, first: str) -> None:
    chunks = split_message(text, limit)
    assert chunks[0] == first
    assert all(0 < len(chunk) <= limit for chunk in chunks)
    assert "".join(chunks) == text


def test_long_fence_keeps_language_and_complete_code_lines() -> None:
    lines = [f"print({n:02d})\n" for n in range(20)]
    text = "示例：\n```python\n" + "".join(lines) + "```\n结束。"
    chunks = split_message(text, 65)
    assert chunks[0] == "示例：\n"
    assert chunks[-1] == "结束。"
    assert len(chunks) > 4
    for chunk in chunks[1:-1]:
        assert chunk.startswith("```python\n")
        assert chunk.endswith("\n```")
        assert len(chunk) <= 65
    assert "".join(
        chunk.removeprefix("```python\n").removesuffix("```") for chunk in chunks[1:-1]
    ) == "".join(lines)


def test_split_long_code_line_with_literal_backticks() -> None:
    body = "x" * 45 + "`````" + "y" * 45
    chunks = split_message("```js\n" + body + "\n```", 27)
    contents = []
    for chunk in chunks:
        match = re.fullmatch(r"(`{3,}|~{3,})js\n(.*)\n\1", chunk, re.DOTALL)
        assert match is not None
        assert len(chunk) <= 27
        contents.append(match[2])
    assert "".join(contents) == body


def test_longer_closer_crlf_and_indented_tilde_fence() -> None:
    first = "  ~~~python\r\nprint(1)\r\n  ~~~~\r\n"
    second = "```js\nx = 1\n```"
    assert split_message(first + second, 40) == [first, second]


def test_unclosed_fence_is_closed_and_inline_backticks_remain_text() -> None:
    assert split_message("```json\n{}", 30) == ["```json\n{}\n```"]
    assert split_message("这里是 `x` 和 ```inline```。", 40) == ["这里是 `x` 和 ```inline```。"]


@pytest.mark.parametrize("limit", [0, -1])
def test_requires_positive_limit(limit: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        split_message("x", limit)


def test_small_limit_that_cannot_fit_a_fence_has_a_clear_error() -> None:
    with pytest.raises(ValueError, match="too small"):
        split_message("```python\nhello\n```", 6)


@pytest.mark.parametrize(
    ("channel", "limit"),
    [(ChannelType.TELEGRAM, 3800), (ChannelType.QQ, 2800), (ChannelType.WEB, 8000)],
)
def test_channel_limits(channel: ChannelType, limit: int) -> None:
    chunks = format_for_channel("文" * (limit + 1), channel)
    assert [len(chunk) for chunk in chunks] == [limit, 1]


def test_qq_formats_proactive_markdown_and_strips_hatch_widget() -> None:
    raw = (
        "[Muse 主动消息]\n"
        "**📅 提示 1：安排一个任务，我会持续跟进**\n\n"
        "这周我会分享几个小提示，告诉你我还能怎么帮你。先说第一个：定时任务。\n\n"
        "我可以按计划帮你处理重复的任务，比如在你开始交易练习前准备一份晨间简报、"
        "留意 Marketplace 的降价，或者每月帮你补购日常用品。\n\n"
        "想从晨间简报开始吗？我可以明天就帮你准备好喵。\n\n"
        "[[hatch_widget:widget-a08d056c-4f72-4e3b-8f4e-cf46d4d15510]]"
    )
    chunks = format_for_channel(raw, ChannelType.QQ)
    assert chunks == [
        "[Muse 主动消息]\n"
        "📅 提示 1：安排一个任务，我会持续跟进\n\n"
        "这周我会分享几个小提示，告诉你我还能怎么帮你。先说第一个：定时任务。\n\n"
        "我可以按计划帮你处理重复的任务，比如在你开始交易练习前准备一份晨间简报、"
        "留意 Marketplace 的降价，或者每月帮你补购日常用品。\n\n"
        "想从晨间简报开始吗？我可以明天就帮你准备好喵。"
    ]


def test_markdown_to_plain_text_inline_and_safety() -> None:
    sample = (
        "### **今日概览** ###\n"
        "## 【已有标题】\n"
        "#tag 不是标题\n"
        "这是**重点**、__加粗__、*斜体*、_英文斜体_、***粗斜体***、**复合*斜体*** 和 ~~删除线~~。\n"
        "标识符 muse_connect_mock 和 ADMIN_TOKEN 保持原样，算式 2 * 3 * 4 与 2*3*4 及 a ** b 不改。\n"
        "行内代码 `**not_bold**` 与 `` `tick` `` 去掉反引号但保留字面内容。\n"
        "转义字符 \\*星号\\* 与 \\_下划线\\_ 原样显示，未闭合 **保留。\n"
        "裸链接 https://example.com/_test_/a_b 与 **https://example.com/foo_bar**正常。\n"
        "带标题链接 [**MuseConnect**](https://github.com/znc15/MuseConnect) 与 "
        "[https://example.com](https://example.com)。\n"
        "图片 ![演示图](https://example.com/a.png) ![](https://example.com/b.png) "
        "![内部图](sandbox:///tmp/c.png)。"
    )
    rendered = markdown_to_plain_text(sample)
    lines = rendered.splitlines()
    assert lines[0] == "【今日概览】"
    assert lines[1] == "【已有标题】"
    assert lines[2] == "#tag 不是标题"
    assert lines[3] == "这是重点、加粗、斜体、英文斜体、粗斜体、复合斜体 和 删除线。"
    assert (
        lines[4]
        == "标识符 muse_connect_mock 和 ADMIN_TOKEN 保持原样，算式 2 * 3 * 4 与 2*3*4 及 a ** b 不改。"
    )
    assert lines[5] == "行内代码 **not_bold** 与 `tick` 去掉反引号但保留字面内容。"
    assert lines[6] == "转义字符 *星号* 与 _下划线_ 原样显示，未闭合 **保留。"
    assert lines[7] == "裸链接 https://example.com/_test_/a_b 与 https://example.com/foo_bar正常。"
    assert (
        lines[8]
        == "带标题链接 MuseConnect (https://github.com/znc15/MuseConnect) 与 https://example.com。"
    )
    assert (
        lines[9]
        == "图片 [图片：演示图] (https://example.com/a.png) [图片] https://example.com/b.png [图片：内部图]。"
    )


def test_markdown_to_plain_text_blocks_lists_quotes_tables_and_code() -> None:
    sample = (
        "> **引用标题**\n"
        "> > 二级引用\n"
        "\n"
        "- [ ] 未完成任务\n"
        "- [x] **已完成**任务\n"
        "- 第一项\n"
        "  * 嵌套子项\n"
        "1. **步骤一**：更新代码\n"
        "\n"
        "---\n"
        "\n"
        "| 平台 | 模式 | 状态 |\n"
        "| --- | --- | --- |\n"
        "| **QQ OneBot** | 反向 WS | 已连接<br>正常 |\n"
        "| Telegram | 长轮询 | 已连接 |\n"
        "\n"
        "```python\n"
        "def run(**kwargs):\n"
        "    # keep _snake_ and - bullet\n"
        "    return kwargs\n"
        "```\n"
        "完成。"
    )
    expected = (
        "▎ 引用标题\n"
        "▎ ▎ 二级引用\n"
        "\n"
        "☐ 未完成任务\n"
        "☑ 已完成任务\n"
        "• 第一项\n"
        "  • 嵌套子项\n"
        "1. 步骤一：更新代码\n"
        "\n"
        "────────\n"
        "\n"
        "• 平台：QQ OneBot · 模式：反向 WS · 状态：已连接 / 正常\n"
        "• 平台：Telegram · 模式：长轮询 · 状态：已连接\n"
        "\n"
        "[python]\n"
        "def run(**kwargs):\n"
        "    # keep _snake_ and - bullet\n"
        "    return kwargs\n"
        "完成。"
    )
    assert markdown_to_plain_text(sample) == expected


def test_format_for_channel_plain_vs_rich_channels() -> None:
    text = "**重点** 说明\n\n[[hatch_widget:widget-999]]"
    for plain_channel in (ChannelType.QQ, ChannelType.QQ_BOT, ChannelType.FEISHU):
        assert format_for_channel(text, plain_channel) == ["重点 说明"]
    for rich_channel in (
        ChannelType.TELEGRAM,
        ChannelType.DINGTALK,
        ChannelType.DISCORD,
        ChannelType.WEB,
    ):
        assert format_for_channel(text, rich_channel) == ["**重点** 说明"]
    assert format_for_channel("[[hatch_widget:widget-only]]", ChannelType.QQ) == []
    assert strip_muse_placeholders("普通文本\n") == "普通文本\n"


class _DummyPlainAdapter(ChannelAdapter):
    channel_type = ChannelType.QQ

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[OutboundMessage] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, message: OutboundMessage) -> str | None:
        self.sent.append(message)
        return "msg-1"

    def status(self) -> ChannelStatus:
        return ChannelStatus(channel=self.channel_type, enabled=True, connected=True)


async def test_router_proactive_and_approval_deliver_clean_plain_text_to_qq(tmp_path) -> None:
    settings = Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        MUSE_CONNECT_MOCK=True,
        QQ_ADMIN_USERS="10001",
        QQ_ALLOWED_USERS="10001",
        PROACTIVE_PUSH_TARGETS="qq",
    )
    store = StateStore(settings.db_path)
    await store.initialize()
    try:
        muse = MockMuseGateway(settings)
        qq = _DummyPlainAdapter()
        channels = ChannelRegistry()
        channels.register(qq)
        router = MessageRouter(settings, muse, store, channels)
        await router.push_manager.update(store, {"include_source_prefix": True})

        await router.handle_proactive_message(
            MuseMessage(
                seq=10,
                text="**📅 提示 1：安排一个任务**\n\n- 支持 `定时任务`\n\n[[hatch_widget:widget-1]]",
            )
        )
        assert len(qq.sent) == 1
        assert qq.sent[0].text == "[Muse 主动消息]\n📅 提示 1：安排一个任务\n\n• 支持 定时任务"

        await qq.send_approval(
            "10001",
            ApprovalRequest(
                approval_id="ap-1",
                title="**确认发送**",
                description="执行 `send_email` 操作",
                choices=[ApprovalChoice(id="allow_once", label="本次允许")],
            ),
            scope=ChatScope.PRIVATE,
        )
        assert len(qq.sent) == 2
        approval_text = qq.sent[1].text
        assert "**" not in approval_text
        assert "`" not in approval_text
        assert "标题：确认发送" in approval_text
        assert "执行 send_email 操作" in approval_text
        assert "allow_once (本次允许)" in approval_text
    finally:
        await store.close()
