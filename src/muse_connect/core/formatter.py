"""Split channel messages and render safe Telegram HTML."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html import escape

from muse_connect.models import ApprovalRequest, ChannelType

_LIMITS = {ChannelType.TELEGRAM: 3800, ChannelType.QQ: 2800, ChannelType.WEB: 8000}
_FENCE_LINE = re.compile(r"(?m)^( {0,3})(`{3,}|~{3,})([^\r\n]*)(?:\r?\n|$)")
_PROSE_BREAKS = tuple(
    re.compile(pattern)
    for pattern in (r"\n(?:[ \t\r]*\n)+", r"\n", r"[。！？；]|[.!?](?=\s)", r"[ \t]+")
)


def _split_prose(text: str, limit: int) -> Iterator[str]:
    start = 0
    while start + limit < len(text):
        end = start + limit
        for pattern in _PROSE_BREAKS:
            candidate = max((m.end() for m in pattern.finditer(text, start, end)), default=start)
            if text[start:candidate].strip():
                end = candidate
                break
        yield text[start:end]
        start = end
    if start < len(text):
        yield text[start:]


def _prose_pieces(text: str, limit: int) -> Iterator[tuple[str, bool]]:
    used = 0
    for chunk in _split_prose(text, limit):
        used += len(chunk)
        yield chunk, used < len(text)


def _split_fence(
    opening: re.Match[str], body: str, closing: str | None, limit: int
) -> Iterator[tuple[str, bool]]:
    indent, marker, info = opening.groups()
    opener = opening[0]
    if not opener.endswith("\n"):
        opener += "\n"
    whole = opener + body
    if closing is None:
        whole += ("\n" if body and not body.endswith("\n") else "") + marker
    else:
        whole += closing
    if len(whole) <= limit:
        yield whole, False
        return

    # Hard cuts can move an inline run of backticks to the start of a line.
    # Use a longer fence (or the other marker) so such runs stay literal.
    other = "~" if marker[0] == "`" else "`"
    markers = [marker[0]] if other == "`" and "`" in info else [marker[0], other]
    safe_markers = [
        char
        * max(
            len(marker) if char == marker[0] else 3,
            max((len(run) + 1 for run in re.findall(f"{char}+", body)), default=3),
        )
        for char in markers
    ]
    fence = safe_markers[0]
    if len(indent) + len(info) + 2 * len(fence) + 3 > limit:
        fence = min(safe_markers, key=len)
    opener = f"{indent}{fence}{info}\n"
    room = limit - len(opener) - len(fence)
    if room < 0 or (body and room < 2):
        raise ValueError("max_len is too small to split this fenced code block")
    if not body:
        yield opener + fence, True

    start = 0
    while start < len(body):
        end = min(start + room, len(body))
        if body[end - 1] != "\n" and (end < len(body) or end - start == room):
            newline = body.rfind("\n", start, end)
            end = newline + 1 if newline >= start else min(end, start + room - 1)
        part = body[start:end]
        yield opener + part + ("" if part.endswith("\n") else "\n") + fence, True
        start = end


def _blocks(text: str) -> Iterator[tuple[re.Match[str] | None, str, str | None]]:
    start = 0
    opening: re.Match[str] | None = None
    for match in _FENCE_LINE.finditer(text):
        _, marker, info = match.groups()
        if opening is None:
            if marker[0] == "`" and "`" in info:
                continue
            yield None, text[start : match.start()], None
            opening = match
        elif marker.startswith(opening[2]) and not info.strip():
            yield opening, text[opening.end() : match.start()], match[0]
            start = match.end()
            opening = None
    if opening is not None:
        yield opening, text[opening.end() :], None
    else:
        yield None, text[start:], None


def split_message(text: str, max_len: int) -> list[str]:
    """Prefer paragraph, line and sentence breaks; reopen split code blocks with their info."""
    if max_len < 1:
        raise ValueError("max_len must be positive")

    chunks: list[str] = []
    pending = ""
    for opening, body, closing in _blocks(text):
        pieces = (
            _prose_pieces(body, max_len)
            if opening is None
            else _split_fence(opening, body, closing, max_len)
        )
        for piece, standalone in pieces:
            if pending and (standalone or len(pending) + len(piece) > max_len):
                chunks.append(pending)
                pending = ""
            if standalone:
                chunks.append(piece)
            else:
                pending += piece
    if pending:
        chunks.append(pending)
    return chunks


def format_for_channel(text: str, channel: ChannelType) -> list[str]:
    if channel == ChannelType.TELEGRAM:
        return split_telegram_markdown(text, limit=_LIMITS[channel])
    return split_message(text, _LIMITS[channel])


_LANGUAGE = re.compile(r"[A-Za-z0-9_+-]+")
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+)")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?")
_URL_CHAR = r"[^()<>\s\x00-\x1f\x7f]"
_INLINE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<code>[^\r\n]+?)(?<!`)(?P=ticks)(?!`)"
    r"|\\(?P<escaped>[\\`*_\[\]~])"
    rf"|\[(?P<label>[^\]\r\n]+)\]\((?P<href>(?i:https?://|tg://)"
    rf"(?:{_URL_CHAR}|\({_URL_CHAR}*\))+)\)"
    r"|(?P<mark>\*+|_+|~+)"
)
_STYLE_TAGS = {"*": ("i",), "_": ("i",), "**": ("b",), "***": ("b", "i"), "~~": ("s",)}
_HTML_CODE = re.compile(r"(<code>[^<]*</code>)")


def _styled(body: str, tags: tuple[str, ...]) -> str:
    # Telegram does not allow emphasis to overlap a code entity.
    start = "".join(f"<{tag}>" for tag in tags)
    end = "".join(f"</{tag}>" for tag in reversed(tags))
    return "".join(
        part if index % 2 else f"{start}{part}{end}"
        for index, part in enumerate(_HTML_CODE.split(body))
        if part
    )


def _telegram_inline(text: str) -> str:
    frames: list[tuple[str, list[str]]] = [("", [])]
    start = 0
    for match in _INLINE.finditer(text):
        parts = frames[-1][1]
        parts.append(escape(text[start : match.start()], quote=False))
        start = match.end()
        if (code := match["code"]) is not None:
            parts.append(f"<code>{escape(code, quote=False)}</code>")
        elif (href := match["href"]) is not None:
            label = escape(match["label"], quote=False)
            parts.append(f'<a href="{escape(href)}">{label}</a>')
        elif (literal := match["escaped"]) is not None:
            parts.append(escape(literal, quote=False))
        elif (mark := match["mark"]) in _STYLE_TAGS:
            before = text[match.start() - 1] if match.start() else ""
            after = text[start : start + 1]
            needs_boundary = mark in ("_", "*")
            opens = after and not after.isspace() and (not needs_boundary or not before.isalnum())
            closes = before and not before.isspace() and (not needs_boundary or not after.isalnum())
            if closes and frames[-1][0] == mark:
                frames.pop()
                frames[-1][1].append(_styled("".join(parts), _STYLE_TAGS[mark]))
            elif opens and all(opener != mark for opener, _ in frames):
                frames.append((mark, []))
            else:
                parts.append(mark)
        else:
            parts.append(match[0])
    frames[-1][1].append(escape(text[start:], quote=False))
    while len(frames) > 1:
        mark, parts = frames.pop()
        frames[-1][1].extend((mark, *parts))
    return "".join(frames[0][1])


def _telegram_prose(text: str) -> str:
    rendered: list[str] = []
    quotes: list[str] = []

    def flush_quote() -> None:
        if quotes:
            quote = "".join(quotes)
            content = quote.rstrip("\r\n")
            rendered.append(f"<blockquote>{content}</blockquote>{quote[len(content) :]}")
            quotes.clear()

    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ending = line[len(content) :]
        if prefix := _QUOTE.match(content):
            quotes.append(_telegram_inline(content[prefix.end() :]) + ending)
            continue
        flush_quote()
        if heading := _HEADING.match(content):
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip()
            rendered.append(_styled(_telegram_inline(title), ("b",)) + ending)
        else:
            rendered.append(_telegram_inline(content) + ending)
    flush_quote()
    return "".join(rendered)


def markdown_to_telegram_html(text: str) -> str:
    """Render a Markdown subset using only Telegram's supported HTML tags."""
    rendered = []
    for opening, body, closing in _blocks(text):
        if opening is None:
            rendered.append(_telegram_prose(body))
            continue
        lang = opening[3].strip()
        language = f' class="language-{lang}"' if _LANGUAGE.fullmatch(lang) else ""
        ending = closing[len(closing.rstrip("\r\n")) :] if closing else ""
        rendered.append(f"<pre><code{language}>{escape(body, quote=False)}</code></pre>{ending}")
    return "".join(rendered)


def split_telegram_markdown(text: str, *, limit: int = 3900) -> list[str]:
    """Limit the Markdown source so each chunk can also be sent verbatim on an HTML retry."""
    if limit < 1:
        raise ValueError("limit must be positive")
    try:
        return split_message(text, limit)
    except ValueError:
        # An overlong fence marker/info line can take up the entire budget by itself.
        return list(_split_prose(text, limit))


def split_telegram_html(text: str, *, limit: int = 3900) -> list[str]:
    """Render each Markdown chunk independently to keep tags and entities intact."""
    return [
        markdown_to_telegram_html(chunk) for chunk in split_telegram_markdown(text, limit=limit)
    ]


def telegram_approval_text(approval: ApprovalRequest) -> str:
    title = " ".join(approval.title.splitlines()).strip() or "Muse 人工审批"
    return "\n\n".join(filter(None, (f"### {title}", approval.description)))
