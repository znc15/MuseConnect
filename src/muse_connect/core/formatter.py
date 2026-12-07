"""Split channel messages without leaving Markdown fences open."""

from __future__ import annotations

import re
from collections.abc import Iterator

from muse_connect.models import ChannelType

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


def _pieces(text: str, limit: int) -> Iterator[tuple[str, bool]]:
    start = 0
    opening: re.Match[str] | None = None
    for match in _FENCE_LINE.finditer(text):
        _, marker, info = match.groups()
        if opening is None:
            if marker[0] == "`" and "`" in info:
                continue
            yield from _prose_pieces(text[start : match.start()], limit)
            opening = match
        elif marker.startswith(opening[2]) and not info.strip():
            yield from _split_fence(opening, text[opening.end() : match.start()], match[0], limit)
            start = match.end()
            opening = None
    if opening is not None:
        yield from _split_fence(opening, text[opening.end() :], None, limit)
    else:
        yield from _prose_pieces(text[start:], limit)


def split_message(text: str, max_len: int) -> list[str]:
    """Prefer paragraph, line and sentence breaks; reopen split code blocks with their info."""
    if max_len < 1:
        raise ValueError("max_len must be positive")

    chunks: list[str] = []
    pending = ""
    for piece, standalone in _pieces(text, max_len):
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
    return split_message(text, _LIMITS[channel])
