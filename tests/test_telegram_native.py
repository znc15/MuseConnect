from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from muse_connect.channels.base import ChannelRegistry
from muse_connect.channels.telegram import TelegramAdapter
from muse_connect.config import Settings
from muse_connect.core import router as router_module
from muse_connect.core.formatter import markdown_to_telegram_html, split_telegram_html
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    MuseReply,
    MuseSession,
    OutboundMessage,
    VoiceMode,
)
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.proxy import ProxyRequiredError
from muse_connect.store import StateStore


def _ok(result: Any = True) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def _error(description: str, status: int = 400) -> httpx.Response:
    return httpx.Response(status, json={"ok": False, "description": description})


class BotAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, tuple[str, str, bytes]] = {}
        self.next_id = 1000
        self.responses: dict[str, deque[httpx.Response | Exception]] = {}
        self.polling = asyncio.Event()

    def payloads(self, method: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == method]

    async def respond(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            path = request.url.path.split("/file/bot0000:test-token/", 1)[1]
            _, mime, content = next(value for value in self.files.values() if value[0] == path)
            return httpx.Response(200, content=content, headers={"content-type": mime})

        method = request.url.path.rsplit("/", 1)[1]
        body = await request.aread()
        content_type = request.headers["content-type"]
        if content_type.startswith("multipart/form-data"):
            parts = BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {content_type}\r\n\r\n".encode() + body
            )
            payload = {}
            for part in parts.iter_parts():
                name = part.get_param("name", header="content-disposition")
                content = part.get_payload(decode=True)
                payload[name] = content if part.get_filename() else content.decode()
        else:
            payload = json.loads(body)
        self.calls.append((method, payload))
        if queued := self.responses.get(method):
            response = queued.popleft()
            if isinstance(response, Exception):
                raise response
            return response
        if method == "getMe":
            return _ok({"id": 90, "username": "NativeMuse"})
        if method == "getUpdates":
            self.polling.set()
            await asyncio.Future()
        if method == "getFile":
            return _ok({"file_path": self.files[payload["file_id"]][0]})
        if method.startswith("send") and method != "sendChatAction":
            self.next_id += 1
            return _ok({"message_id": self.next_id})
        return _ok()


@pytest.fixture
def bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TelegramAdapter, BotAPI, Settings]:
    settings = Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        PROXY_ENABLED=False,
        PROXY_ONLY=False,
        TELEGRAM_ENABLED=True,
        TELEGRAM_BOT_TOKEN="0000:test-token",
        TELEGRAM_ADMIN_USERS="20",
        TELEGRAM_ALLOWED_USERS="21",
        TELEGRAM_ALLOWED_GROUPS="-100",
        TELEGRAM_SYNC_COMMANDS=False,
        TELEGRAM_REACTIONS_ENABLED=True,
        TELEGRAM_REACTION_APPROVALS=True,
        TELEGRAM_PARSE_MODE="HTML",
        TTS_DEFAULT_MODE="auto",
    )
    api = BotAPI()
    adapter = TelegramAdapter(settings)
    monkeypatch.setattr(
        adapter,
        "_new_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(api.respond), trust_env=False),
    )
    return adapter, api, settings


def _message(
    text: str | None = None,
    *,
    message_id: int = 42,
    chat_id: int = 20,
    user_id: int = 20,
    thread: int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "message": {
            "message_id": message_id,
            "chat": {"id": chat_id, "type": "supergroup" if chat_id < 0 else "private"},
            "from": {"id": user_id, "username": "sender"},
            **({"message_thread_id": thread} if thread is not None else {}),
            **({"text": text} if text is not None else {}),
            **fields,
        }
    }


def _callback(
    data: str,
    *,
    message_id: int = 42,
    chat_id: int = 20,
    user_id: int = 20,
    thread: int | None = None,
) -> dict[str, Any]:
    return {
        "callback_query": {
            "id": f"tap-{data}",
            "from": {"id": user_id, "first_name": "Sky", "last_name": "Blue"},
            "message": _message(message_id=message_id, chat_id=chat_id, thread=thread)["message"],
            "data": data,
        }
    }


def _reaction(
    emojis: list[str],
    *,
    old: Sequence[str] = (),
    message_id: int = 42,
    user_id: int = 20,
    chat_id: int = 20,
) -> dict[str, Any]:
    return {
        "message_reaction": {
            "chat": {"id": chat_id, "type": "supergroup" if chat_id < 0 else "private"},
            "message_id": message_id,
            "user": {"id": user_id, "first_name": "Sky", "last_name": "Blue"},
            "old_reaction": [{"type": "emoji", "emoji": emoji} for emoji in old],
            "new_reaction": [{"type": "emoji", "emoji": emoji} for emoji in emojis],
        }
    }


class _TelegramHTML(HTMLParser):
    """Check every generated tag and recover the text Telegram counts for length limits."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        assert tag in {"pre", "code", "b", "i", "s", "a", "blockquote"}
        if tag == "a":
            assert len(attrs) == 1 and attrs[0][0] == "href"
            assert re.match(r"(?i)(https?|tg)://", attrs[0][1] or "")
        elif tag == "code" and attrs:
            assert self.tags[-1:] == ["pre"]
            assert len(attrs) == 1 and attrs[0][0] == "class"
            assert re.fullmatch(r"language-[A-Za-z0-9_+-]+", attrs[0][1] or "")
        else:
            assert not attrs
        self.tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self.tags.pop() == tag

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def _visible(html: str) -> str:
    parser = _TelegramHTML()
    parser.feed(html)
    parser.close()
    assert not parser.tags
    return "".join(parser.text)


@pytest.mark.parametrize(
    ("source", "rendered"),
    [
        (
            "### Heading\n**bold** *italic* _also_ ~~strike~~\nmuse_connect_mock",
            "<b>Heading</b>\n<b>bold</b> <i>italic</i> <i>also</i> <s>strike</s>\nmuse_connect_mock",
        ),
        (
            "**bold _and italic_** — 2*3*4 — \\*literal\\*",
            "<b>bold <i>and italic</i></b> — 2*3*4 — *literal*",
        ),
        (
            "`**literal** & <tag>` and **before `x` after**",
            "<code>**literal** &amp; &lt;tag&gt;</code> and <b>before </b><code>x</code><b> after</b>",
        ),
        (
            "```c++\nif (x < y && z > 0) {}\n```\nDone",
            '<pre><code class="language-c++">if (x &lt; y &amp;&amp; z &gt; 0) {}\n</code></pre>\nDone',
        ),
        ('```py" onload="bad\n<img src=x>\n```', "<pre><code>&lt;img src=x&gt;\n</code></pre>"),
        ("```\n**source**", "<pre><code>**source**</code></pre>"),
        (
            "> First & <tag>\n> **Second**\n\nAfter",
            "<blockquote>First &amp; &lt;tag&gt;\n<b>Second</b></blockquote>\n\nAfter",
        ),
        (
            '[A & B](https://example.test/"url"?a=1&b=2) [user](tg://user?id=7)',
            '<a href="https://example.test/&quot;url&quot;?a=1&amp;b=2">A &amp; B</a> '
            '<a href="tg://user?id=7">user</a>',
        ),
        (
            "[name](http://example.test/page_(name))",
            '<a href="http://example.test/page_(name)">name</a>',
        ),
        (
            '<script>alert("x")</script> &lt; [bad](javascript:alert(1)) [bad](data:text/html,raw)',
            '&lt;script&gt;alert("x")&lt;/script&gt; &amp;lt; '
            "[bad](javascript:alert(1)) [bad](data:text/html,raw)",
        ),
        ("**incomplete <tag> _word_", "**incomplete &lt;tag&gt; <i>word</i>"),
    ],
)
def test_formats_telegram_html(source: str, rendered: str) -> None:
    result = markdown_to_telegram_html(source)
    assert result == rendered
    assert _visible(result)


def test_long_telegram_html_chunks_keep_code_and_escape_boundaries() -> None:
    code_lines = ['a < b && "`````";\n'] * 24
    prose = "**Long** & <tag>\n" * 12
    chunks = split_telegram_html(prose + "```js\n" + "".join(code_lines) + "```", limit=74)
    decoded = [_visible(chunk) for chunk in chunks]
    code = [part for chunk, part in zip(chunks, decoded, strict=True) if chunk.startswith("<pre>")]
    assert len(code) > 3
    assert all('class="language-js"' in chunk for chunk in chunks if chunk.startswith("<pre>"))
    assert "".join(decoded) == prose.replace("**", "") + "".join(code_lines)
    assert all(0 < len(part) <= 74 for part in decoded)


async def test_manual_sync_sets_default_group_admin_and_menu_button(bot) -> None:
    adapter, api, settings = bot
    settings.telegram_admin_users = "20,7,not-an-id"
    assert await adapter.sync_commands() == {
        "ok": False,
        "synced": False,
        "detail": "Telegram 渠道未连接或未配置。",
        "scopes": [],
    }
    assert not api.calls
    await adapter.start()
    try:
        assert not api.payloads("setMyCommands")
        result = await adapter.sync_commands()
        assert result["ok"] and result["synced"]
        assert result["scopes"] == ["default", "group", "admin:7", "admin:20"]
    finally:
        await adapter.stop()

    default, group, *admins = api.payloads("setMyCommands")
    user_commands = ["start", "help", "new", "chats", "use", "main", "voice", "status", "info"]
    assert default["scope"] == {"type": "default"}
    assert [row["command"] for row in default["commands"]] == user_commands
    assert group["scope"] == {"type": "all_group_chats"}
    assert [row["command"] for row in group["commands"]] == user_commands[1:-1]
    assert [menu["scope"] for menu in admins] == [
        {"type": "chat", "chat_id": 7},
        {"type": "chat", "chat_id": 20},
    ]
    for menu in admins:
        assert [row["command"] for row in menu["commands"]] == user_commands + [
            "approve",
            "proxy",
            "sync",
            "push",
        ]
        assert all(
            re.fullmatch(r"[a-z0-9_]{1,32}", row["command"])
            and re.search(r"[\u4e00-\u9fff]", row["description"])
            for row in menu["commands"]
        )
    assert api.payloads("setChatMenuButton") == [{"menu_button": {"type": "commands"}}]


async def test_startup_sync_failure_still_starts_polling(bot, caplog) -> None:
    adapter, api, settings = bot
    settings.telegram_sync_commands = True
    api.responses["setMyCommands"] = deque([_error("can't set scope")])
    await adapter.start()
    try:
        await asyncio.wait_for(api.polling.wait(), 2)
        assert adapter.status().connected
        assert len(api.payloads("setMyCommands")) == 3
        assert api.payloads("setChatMenuButton")
        assert "can't set scope" in caplog.text
        assert api.payloads("getUpdates")[0]["allowed_updates"] == [
            "message",
            "callback_query",
            "message_reaction",
        ]
    finally:
        await adapter.stop()


async def test_set_reaction_clear_disable_and_api_failure(bot) -> None:
    adapter, api, settings = bot
    assert await adapter.set_reaction("-100", "42", "👀", scope=ChatScope.GROUP)
    assert await adapter.set_reaction("-100", "42", None, scope=ChatScope.GROUP)
    api.responses["setMessageReaction"] = deque(
        [_error("REACTION_INVALID"), httpx.ConnectError("network down")]
    )
    assert not await adapter.set_reaction("-100", "42", "👍")
    assert not await adapter.set_reaction("-100", "42", "👍")
    settings.telegram_reactions_enabled = False
    assert not await adapter.set_reaction("-100", "42", "😢")
    params = api.payloads("setMessageReaction")
    assert len(params) == 4
    assert params[:2] == [
        {"chat_id": -100, "message_id": 42, "reaction": [{"type": "emoji", "emoji": "👀"}]},
        {"chat_id": -100, "message_id": 42, "reaction": []},
    ]


async def test_reaction_update_diffs_emoji_and_supports_actor_chat(bot) -> None:
    adapter, _, _ = bot
    adapter.bot_id = 90
    receive = AsyncMock()
    adapter.set_reaction_handler(receive)
    await adapter._handle_update(_reaction([], user_id=20))
    await adapter._handle_update(_reaction(["👍"], old=["👍"]))
    await adapter._handle_update(_reaction(["👍"], user_id=90))
    receive.assert_not_awaited()

    update = _reaction(["👍", "👍", "🔥"], old=["🔥", "👎"], chat_id=-100)
    update["message_reaction"]["new_reaction"].append(
        {"type": "custom_emoji", "custom_emoji_id": "1"}
    )
    await adapter._handle_update(update)
    event = receive.await_args.args[0]
    assert (event.chat_id, event.message_id, event.user_id, event.scope) == (
        "-100",
        "42",
        "20",
        ChatScope.GROUP,
    )
    assert event.added_emojis == ["👍"] and event.removed_emojis == ["👎"]
    assert event.raw["user_name"] == "Sky Blue"

    actor = _reaction([], old=["🔥"], chat_id=-100)
    del actor["message_reaction"]["user"]
    actor["message_reaction"]["actor_chat"] = {"id": -99, "title": "Anonymous admin"}
    await adapter._handle_update(actor)
    event = receive.await_args.args[0]
    assert event.user_id == "-99" and event.raw["user_name"] == "Anonymous admin"
    assert event.added_emojis == [] and event.removed_emojis == ["🔥"]


@pytest.mark.parametrize(
    ("fields", "filename", "mime", "kind", "hint"),
    [
        (
            {"sticker": {"file_id": "file", "emoji": "🐱"}},
            "sticker.webp",
            "image/webp",
            AttachmentKind.IMAGE,
            "[贴纸 🐱]",
        ),
        (
            {
                "sticker": {
                    "file_id": "animated",
                    "emoji": "👋",
                    "is_animated": True,
                    "thumbnail": {"file_id": "file"},
                }
            },
            "thumb.jpeg",
            "image/jpeg",
            AttachmentKind.IMAGE,
            "[贴纸 👋]",
        ),
        (
            {"sticker": {"file_id": "video-sticker", "emoji": "🐾", "is_video": True}},
            None,
            None,
            None,
            "[贴纸 🐾]",
        ),
        ({"video": {"file_id": "file"}}, "clip.mp4", "video/mp4", AttachmentKind.FILE, ""),
        ({"video_note": {"file_id": "file"}}, "note.mp4", "video/mp4", AttachmentKind.FILE, ""),
        (
            {
                "animation": {"file_id": "file", "mime_type": "image/gif"},
                "document": {"file_id": "duplicate"},
            },
            "loop.gif",
            "image/gif",
            AttachmentKind.FILE,
            "",
        ),
    ],
)
async def test_native_media_download_with_topic_and_quote(
    bot, fields, filename, mime, kind, hint
) -> None:
    adapter, api, settings = bot
    adapter.bot_id = 90
    if filename:
        api.files["file"] = (f"files/{filename}", "application/octet-stream", b"downloaded-media")
    receive = AsyncMock()
    adapter.set_inbound_handler(receive)
    await adapter._handle_update(
        _message(
            chat_id=-100,
            thread=17,
            **fields,
            reply_to_message={
                "message_id": 7,
                "caption": "  original caption  ",
                "from": {"id": 90, "first_name": "Muse", "last_name": "Bot"},
            },
        )
    )
    message = receive.await_args.args[0]
    assert message.thread_id == "17" and message.mentioned_bot
    assert (message.reply_to_message_id, message.reply_to_text, message.reply_to_sender) == (
        "7",
        "original caption",
        "Muse Bot",
    )
    assert message.text == hint
    if filename:
        (attachment,) = message.attachments
        assert (attachment.kind, attachment.mime_type, attachment.filename) == (
            kind,
            mime,
            filename,
        )
        assert Path(attachment.local_path).parent == settings.media_dir
        assert Path(attachment.local_path).read_bytes() == b"downloaded-media"
        assert api.payloads("getFile") == [{"file_id": "file"}]
    else:
        assert not message.attachments and not api.payloads("getFile")


def _outbound(**overrides: Any) -> OutboundMessage:
    return OutboundMessage(
        **(
            {"channel": ChannelType.TELEGRAM, "chat_id": "-100", "scope": ChatScope.GROUP}
            | overrides
        )
    )


async def test_html_send_retries_only_rejected_chunk_preserving_forum_reply_and_keyboard(
    bot,
) -> None:
    adapter, api, _ = bot
    first = "**Heading**".ljust(3900, "x")
    api.responses["sendMessage"] = deque(
        [
            _ok({"message_id": 101}),
            _error("Bad Request: can't parse entities"),
            _ok({"message_id": 102}),
        ]
    )
    buttons = [[{"text": "状态", "callback_data": "cmd:status"}]]
    assert (
        await adapter.send(
            _outbound(
                text=first + "<next>&", thread_id="17", reply_to_message_id="42", buttons=buttons
            )
        )
        == "102"
    )
    before, rejected, retry = api.payloads("sendMessage")
    assert before["text"].startswith("<b>Heading</b>") and "reply_markup" not in before
    assert rejected["text"] == "&lt;next&gt;&amp;" and rejected["parse_mode"] == "HTML"
    assert retry == {
        "chat_id": -100,
        "message_thread_id": 17,
        "text": "<next>&",
        "reply_parameters": {"message_id": 42, "allow_sending_without_reply": True},
        "reply_markup": {"inline_keyboard": buttons},
    }
    assert rejected["reply_parameters"] == before["reply_parameters"] == retry["reply_parameters"]


async def test_plain_mode_and_non_formatting_api_error(bot) -> None:
    adapter, api, settings = bot
    settings.telegram_parse_mode = "Markdown"
    await adapter.send(_outbound(text="**raw** <tag>", thread_id="invalid"))
    assert api.payloads("sendMessage") == [{"chat_id": -100, "text": "**raw** <tag>"}]
    settings.telegram_parse_mode = "html"
    api.responses["sendMessage"] = deque([_error("Too Many Requests", status=429)])
    with pytest.raises(RuntimeError, match="Too Many Requests"):
        await adapter.send(_outbound(text="**bold**"))
    assert len(api.payloads("sendMessage")) == 2


async def test_topic_progress_and_edit_format_retry_and_unchanged_result(bot) -> None:
    adapter, api, _ = bot
    await adapter.send_typing("-100", ChatScope.GROUP, thread_id="17")
    assert api.payloads("sendChatAction") == [
        {"chat_id": -100, "message_thread_id": 17, "action": "typing"}
    ]
    sent = await adapter.send_progress(
        "-100", "**Working**", scope=ChatScope.GROUP, thread_id="17", reply_to_message_id="42"
    )
    assert api.payloads("sendMessage")[0]["text"] == "<b>Working</b>"
    assert api.payloads("sendMessage")[0]["message_thread_id"] == 17
    api.responses["editMessageText"] = deque(
        [
            httpx.Response(400, text="Bad Request"),
            _ok(),
            _error("Bad Request: message is not modified"),
        ]
    )
    assert await adapter.edit_progress("-100", sent, "**Done**", buttons=[])
    assert await adapter.edit_progress("-100", sent, "**Done**")
    formatted, retry, unchanged = api.payloads("editMessageText")
    assert formatted["parse_mode"] == "HTML" and formatted["text"] == "<b>Done</b>"
    assert retry == {
        "chat_id": -100,
        "message_id": int(sent),
        "text": "**Done**",
        "reply_markup": {"inline_keyboard": []},
    }
    assert "reply_markup" not in unchanged and unchanged["parse_mode"] == "HTML"


async def test_media_upload_actions_and_multipart_caption_retry_keep_file_bytes(
    bot, tmp_path
) -> None:
    adapter, api, _ = bot
    doc = tmp_path / "file.pdf"
    doc.write_bytes(b"PDF payload")
    api.responses["sendChatAction"] = deque([_error("action unavailable")])
    api.responses["sendDocument"] = deque([_error("can't parse entities")])
    buttons = [[{"text": "帮助", "callback_data": "cmd:help"}]]
    await adapter.send(
        _outbound(
            attachments=[
                Attachment(kind=AttachmentKind.IMAGE, url="https://cdn.test/image.png"),
                Attachment(kind=AttachmentKind.VOICE, url="https://cdn.test/voice.ogg"),
            ],
            thread_id="19",
        )
    )
    await adapter.send(
        _outbound(
            attachments=[Attachment(kind=AttachmentKind.FILE, local_path=str(doc))],
            thread_id="19",
            buttons=buttons,
            metadata={"caption": "**PDF** <&>"},
        )
    )
    assert api.payloads("sendChatAction") == [
        {"chat_id": -100, "message_thread_id": 19, "action": action}
        for action in ("upload_photo", "upload_voice", "upload_document")
    ]
    formatted, retry = api.payloads("sendDocument")
    assert formatted["caption"] == "<b>PDF</b> &lt;&amp;&gt;" and formatted["parse_mode"] == "HTML"
    assert retry["caption"] == "**PDF** <&>" and "parse_mode" not in retry
    for call in (formatted, retry):
        assert call["document"] == b"PDF payload" and call["message_thread_id"] == "19"
        assert json.loads(call["reply_markup"]) == {"inline_keyboard": buttons}


@pytest.mark.parametrize(
    ("data", "command"),
    [
        ("approve:approval-1:allow_once:tool@7", "/approve approval-1 allow_once:tool@7"),
        ("thread:main", "/main"),
        ("thread:side-1", "/use side-1"),
        ("info:overview", "/info"),
        ("info:approvals", "/info approvals"),
        *((f"voice:{mode}", f"/voice {mode}") for mode in ("auto", "on", "off")),
        *((f"cmd:{cmd}", f"/{cmd}") for cmd in ("sync", "status", "chats", "new", "help")),
        ("cmd:proxy", None),
        ("voice:maybe", None),
        ("approve:missing-choice", None),
    ],
)
async def test_callback_commands_are_acknowledged_and_keep_forum_topic(bot, data, command) -> None:
    adapter, api, _ = bot
    receive = AsyncMock()
    adapter.set_inbound_handler(receive)
    await adapter._handle_update(_callback(data, chat_id=-100, thread=17))
    assert api.payloads("answerCallbackQuery") == [{"callback_query_id": f"tap-{data}"}]
    if command is None:
        receive.assert_not_awaited()
    else:
        message = receive.await_args.args[0]
        assert message.text == command and message.mentioned_bot
        assert (message.chat_id, message.thread_id, message.user_name) == ("-100", "17", "Sky Blue")


@dataclass
class Harness:
    adapter: TelegramAdapter
    api: BotAPI
    muse: MockMuseGateway
    router: MessageRouter


@pytest.fixture
async def native(bot) -> AsyncIterator[Harness]:
    adapter, api, settings = bot
    await adapter._identify()
    muse = MockMuseGateway(settings)
    registry = ChannelRegistry()
    registry.register(adapter)
    store = StateStore(Path(":memory:"))
    await store.initialize()
    router = MessageRouter(settings, muse, store, registry)
    adapter.set_inbound_handler(router.handle_inbound)
    adapter.set_reaction_handler(router.handle_reaction)
    try:
        yield Harness(adapter, api, muse, router)
    finally:
        await adapter.stop()
        await store.close()


async def test_topic_isolation_quote_context_and_threaded_delivery(
    native: Harness, monkeypatch
) -> None:
    send = AsyncMock(
        return_value=MuseReply(
            text="**Answer**",
            attachments=[Attachment(kind=AttachmentKind.IMAGE, url="https://cdn.test/image.png")],
        )
    )
    monkeypatch.setattr(native.muse, "send_message", send)
    for message in [
        _message(
            "@NativeMuse, follow up",
            chat_id=-100,
            thread=17,
            reply_to_message={"message_id": 5, "text": "z" * 520, "from": {"username": "Alice"}},
        ),
        _message(
            "@NativeMuse",
            chat_id=-100,
            thread=19,
            message_id=43,
            reply_to_message={"message_id": 6, "text": "quoted only"},
        ),
        _message("@NativeMuse again", chat_id=-100, thread=17, message_id=44),
        _message(
            "/voice",
            chat_id=-100,
            thread=19,
            message_id=45,
            reply_to_message={"message_id": 6, "text": "do not relay slash commands"},
        ),
    ]:
        await native.adapter._handle_update(message)
    first, second, third = send.await_args_list
    assert first.args == (f"[引用 Alice]: {'z' * 500}\n\nfollow up",)
    assert second.args == ("[引用 原消息]: quoted only\n\n",)
    assert third.args == ("again",)
    assert first.kwargs["session_id"] == third.kwargs["session_id"] != second.kwargs["session_id"]
    bindings = {binding.conversation_key for binding in await native.router.store.list_bindings()}
    assert bindings == {"telegram:group:-100:topic:17", "telegram:group:-100:topic:19"}
    outbound = native.api.payloads("sendMessage")
    assert [item["message_thread_id"] for item in outbound] == [17, 17, 19, 19, 17, 17, 19]
    assert [item["message_thread_id"] for item in native.api.payloads("sendPhoto")] == [17, 19, 17]
    assert outbound[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "voice:auto"
    reactions = native.api.payloads("setMessageReaction")
    assert [item["reaction"][0]["emoji"] for item in reactions] == ["👀", "👍"] * 4


@pytest.mark.parametrize(
    ("error", "reply_text"),
    [
        (MuseAuthError("expired"), "Cookie"),
        (MuseGatewayError("upstream error"), "Muse 请求失败"),
        (ProxyRequiredError("已拦截直连请求"), "已拦截直连请求"),
    ],
)
async def test_muse_failure_marks_sad_and_removes_progress(
    native: Harness, monkeypatch, error, reply_text
) -> None:
    monkeypatch.setattr(native.muse, "send_message", AsyncMock(side_effect=error))
    await native.adapter._handle_update(_message("@NativeMuse hello", chat_id=-100, thread=17))
    assert [item["reaction"][0]["emoji"] for item in native.api.payloads("setMessageReaction")] == [
        "👀",
        "😢",
    ]
    assert native.api.payloads("deleteMessage") == [{"chat_id": -100, "message_id": 1001}]
    last = native.api.payloads("sendMessage")[-1]
    assert reply_text in last["text"] and last["message_thread_id"] == 17


async def test_reaction_exceptions_do_not_interrupt_delivery(native: Harness, monkeypatch) -> None:
    reaction = AsyncMock(side_effect=OSError("reaction blocked"))
    monkeypatch.setattr(native.adapter, "set_reaction", reaction)
    await native.adapter._handle_update(_message("hello"))
    assert [call.args[2] for call in reaction.await_args_list] == ["👀", "👍"]
    assert "hello" in native.api.payloads("editMessageText")[-1]["text"]


@pytest.mark.parametrize(("emoji", "status"), [("👍", "已同意"), ("👎", "已拒绝")])
async def test_approval_reaction_requires_admin_and_clears_keyboard_once(
    native: Harness, emoji, status
) -> None:
    approval = native.muse.enqueue_approval("Review & confirm", "**The draft** is ready")
    await native.router.handle_approval_event(approval)
    card_id = native.api.next_id
    for update in (
        _reaction([emoji], message_id=card_id, user_id=21),
        _reaction([emoji], message_id=card_id + 1),
        _reaction([], old=[emoji], message_id=card_id),
        _reaction(["👍", "👎"], message_id=card_id),
    ):
        await native.adapter._handle_update(update)
    native.router.settings.telegram_reaction_approvals = False
    await native.adapter._handle_update(_reaction([emoji], message_id=card_id))
    assert await native.muse.list_pending_approvals() == [approval]
    assert not native.api.payloads("editMessageText")

    native.router.settings.telegram_reaction_approvals = True
    await native.adapter._handle_update(_reaction([emoji], message_id=card_id))
    await native.adapter._handle_update(_reaction([emoji], message_id=card_id))
    assert not await native.muse.list_pending_approvals()
    (edit,) = native.api.payloads("editMessageText")
    assert edit["message_id"] == card_id and edit["reply_markup"] == {"inline_keyboard": []}
    assert (
        edit["text"]
        == f"<b>Review &amp; confirm</b>\n\n<b>The draft</b> is ready\n\n<b>{status}</b>"
    )
    assert not native.router._approval_messages


async def test_approval_callback_edits_only_after_real_decision_and_ignores_concurrent_tap(
    native: Harness, monkeypatch
) -> None:
    approval = native.muse.enqueue_approval("Execute now?", "Read the details first.")
    card_id = await native.adapter.send_approval(
        "-100", approval, scope=ChatScope.GROUP, thread_id="17"
    )
    assert native.api.payloads("sendMessage")[-1]["message_thread_id"] == 17
    click = _callback(
        f"approve:{approval.approval_id}:approve", message_id=int(card_id), chat_id=-100, thread=17
    )
    unauthorized = _callback(
        f"approve:{approval.approval_id}:deny",
        message_id=int(card_id),
        chat_id=-100,
        thread=17,
        user_id=21,
    )
    await native.adapter._handle_update(unauthorized)
    assert "管理员" in native.api.payloads("sendMessage")[-1]["text"]
    assert not native.api.payloads("editMessageText")
    decide = native.muse.decide_approval
    entered, finish = asyncio.Event(), asyncio.Event()

    async def wait_for_decision(*args):
        entered.set()
        await finish.wait()
        return await decide(*args)

    submit = AsyncMock(side_effect=wait_for_decision)
    monkeypatch.setattr(native.muse, "decide_approval", submit)
    clicked = asyncio.create_task(native.adapter._handle_update(click))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (
            native.api.payloads("answerCallbackQuery")[-1]["callback_query_id"]
            == click["callback_query"]["id"]
        )
        assert not native.api.payloads("editMessageText")
        await asyncio.wait_for(native.adapter._handle_update(click), 2)
        submit.assert_awaited_once_with(approval.approval_id, "approve")
    finally:
        finish.set()
        await clicked
    await native.adapter._handle_update(click)
    submit.assert_awaited_once_with(approval.approval_id, "approve")
    (edit,) = native.api.payloads("editMessageText")
    assert (edit["chat_id"], edit["message_id"]) == (-100, int(card_id))
    assert edit["reply_markup"] == {"inline_keyboard": []}
    assert edit["text"].endswith("<b>已同意</b>") and "Read the details first." in edit["text"]
    assert not native.api.payloads("setMessageReaction")


async def test_failed_approval_keeps_card_available_for_retry(native: Harness, monkeypatch) -> None:
    approval = native.muse.enqueue_approval("Try once", "Details")
    await native.router.handle_approval_event(approval)
    card_id = native.api.next_id
    with monkeypatch.context() as patch:
        patch.setattr(
            native.muse, "decide_approval", AsyncMock(side_effect=MuseGatewayError("try again"))
        )
        await native.adapter._handle_update(
            _callback(f"approve:{approval.approval_id}:approve", message_id=card_id)
        )
    assert not native.api.payloads("editMessageText")
    assert (
        native.router._approval_messages[(ChannelType.TELEGRAM, "20", str(card_id))]
        == approval.approval_id
    )
    await native.adapter._handle_update(_reaction(["👍"], message_id=card_id))
    assert native.api.payloads("editMessageText")[0]["text"].endswith("<b>已同意</b>")


async def test_long_approval_tracks_last_chunk_with_buttons(native: Harness) -> None:
    approval = native.muse.enqueue_approval("Long decision", "x" * 4200)
    await native.router.handle_approval_event(approval)
    messages = native.api.payloads("sendMessage")
    assert len(messages) > 1 and all("reply_markup" not in sent for sent in messages[:-1])
    assert messages[-1]["reply_markup"]["inline_keyboard"]
    card_id = native.api.next_id
    assert native.router._approval_messages == {
        (ChannelType.TELEGRAM, "20", str(card_id)): approval.approval_id
    }
    await native.adapter._handle_update(_reaction(["👎"], message_id=card_id))
    (edit,) = native.api.payloads("editMessageText")
    assert edit["message_id"] == card_id
    assert edit["text"].removesuffix("\n\n<b>已拒绝</b>") == messages[-1]["text"]


async def test_pending_approval_cards_evict_oldest_message(native: Harness, monkeypatch) -> None:
    monkeypatch.setattr(router_module, "_APPROVAL_CARD_LIMIT", 2)
    approvals = [native.muse.enqueue_approval(f"Decision {index}", "Details") for index in range(3)]
    for approval in approvals:
        await native.router.handle_approval_event(approval)
    assert list(native.router._approval_messages.values()) == [a.approval_id for a in approvals[1:]]
    assert list(native.router._approval_requests) == [a.approval_id for a in approvals[1:]]
    await native.adapter._handle_update(_reaction(["👍"], message_id=native.api.next_id - 2))
    assert await native.muse.list_pending_approvals() == approvals


async def test_sync_rbac_and_help(native: Harness) -> None:
    await native.adapter._handle_update(_message("/sync", user_id=21, chat_id=21))
    await native.adapter._handle_update(_callback("cmd:sync", user_id=21, chat_id=21))
    assert not native.api.payloads("setMyCommands")
    assert all("管理员" in item["text"] for item in native.api.payloads("sendMessage"))
    await native.adapter._handle_update(_message("/help", user_id=21, chat_id=21))
    assert "/sync" not in native.api.payloads("sendMessage")[-1]["text"]
    await native.adapter._handle_update(_message("/help"))
    assert "/sync" in native.api.payloads("sendMessage")[-1]["text"]
    await native.adapter._handle_update(_callback("cmd:sync"))
    assert len(native.api.payloads("setMyCommands")) == 3
    assert "default、group、admin:20" in native.api.payloads("sendMessage")[-1]["text"]


async def test_chats_buttons_use_recent_sessions_and_switch_by_exact_id(
    native: Harness, monkeypatch
) -> None:
    sessions = [MuseSession(is_main=True)] + [
        MuseSession(session_id=str(n), title=f"Project {n}", updated_at_ms=100 - n)
        for n in (8, 7, 6, 5, 4, 3, 2, 1)
    ]
    monkeypatch.setattr(native.muse, "list_sessions", AsyncMock(return_value=sessions))
    await native.adapter._handle_update(_message("/chats"))
    rows = native.api.payloads("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
    assert [len(row) for row in rows] == [2, 2, 2, 1]
    assert [button["callback_data"] for row in rows for button in row] == [
        "thread:main",
        *(f"thread:{n}" for n in range(1, 7)),
    ]
    await native.adapter._handle_update(_callback("thread:2"))
    binding = await native.router.store.get_binding("telegram:private:20")
    assert binding.muse_session_id == "2"
    await native.adapter._handle_update(_callback("thread:main"))
    binding = await native.router.store.get_binding("telegram:private:20")
    assert binding.muse_session_id is None


async def test_info_and_voice_keyboards_are_usable_and_follow_permissions(native: Harness) -> None:
    await native.adapter._handle_update(_message("/info"))
    rows = native.api.payloads("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
    assert [[button["callback_data"] for button in row] for row in rows] == [
        ["info:status", "info:account", "info:tasks", "info:goals"],
        ["info:emails", "info:files", "info:approvals", "info:activity"],
    ]
    for name, expected in (
        ("status", "Muse 网关"),
        ("account", "demo@muse.ai"),
        ("tasks", "任务"),
        ("goals", "目标"),
        ("approvals", "暂无待审批"),
        ("activity", "云端动态"),
    ):
        await native.adapter._handle_update(_callback(f"info:{name}"))
        assert expected in native.api.payloads("sendMessage")[-1]["text"]
    await native.adapter._handle_update(_message("/info", chat_id=21, user_id=21))
    assert "reply_markup" not in native.api.payloads("sendMessage")[-1]
    await native.adapter._handle_update(_callback("info:account", chat_id=-100, thread=17))
    assert "私聊" in native.api.payloads("sendMessage")[-1]["text"]
    await native.adapter._handle_update(_callback("voice:off", chat_id=-100, thread=17))
    outbound = native.api.payloads("sendMessage")[-1]
    assert outbound["message_thread_id"] == 17
    (buttons,) = outbound["reply_markup"]["inline_keyboard"]
    assert [button["callback_data"] for button in buttons] == [
        "voice:auto",
        "voice:on",
        "voice:off",
    ]
    assert [button["callback_data"] for button in buttons if button["text"].startswith("✓")] == [
        "voice:off"
    ]
    binding = await native.router.store.get_binding("telegram:group:-100:topic:17")
    assert binding.voice_mode == VoiceMode.OFF


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_typing_heartbeat_repeats_in_topic_and_is_awaited_on_exit(
    native: Harness, monkeypatch, outcome
) -> None:
    finish = asyncio.Event()
    tick = asyncio.Event()
    sleeps = asyncio.Queue()
    cleaned = asyncio.Event()
    real_sleep = asyncio.sleep

    async def heartbeat_sleep(seconds: float) -> None:
        if seconds != 4.0:
            await real_sleep(seconds)
            return
        await sleeps.put(asyncio.current_task())
        try:
            await tick.wait()
            tick.clear()
        except asyncio.CancelledError:
            cleaned.set()
            raise

    async def muse_turn(*_, **__):
        await finish.wait()
        if outcome == "error":
            raise MuseGatewayError("upstream disconnected")
        return MuseReply(text="done")

    monkeypatch.setattr(router_module.asyncio, "sleep", heartbeat_sleep)
    monkeypatch.setattr(native.muse, "send_message", muse_turn)
    native.api.responses["sendChatAction"] = deque([_error("action unavailable")])
    turn = asyncio.create_task(
        native.adapter._handle_update(_message("@NativeMuse hello", chat_id=-100, thread=19))
    )
    try:
        heartbeat = await asyncio.wait_for(sleeps.get(), 2)
        tick.set()
        assert await asyncio.wait_for(sleeps.get(), 2) is heartbeat
        assert (
            native.api.payloads("sendChatAction")
            == [
                {"chat_id": -100, "action": "typing", "message_thread_id": 19},
            ]
            * 2
        )
    finally:
        if outcome == "cancel":
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
        else:
            finish.set()
            await asyncio.wait_for(turn, 2)
    assert cleaned.is_set() and heartbeat.cancelled()
