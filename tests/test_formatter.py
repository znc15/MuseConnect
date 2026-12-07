import re

import pytest

from muse_connect.core.formatter import format_for_channel, split_message
from muse_connect.models import ChannelType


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
