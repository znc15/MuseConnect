"""Turn assistant text into platform-ready speech with edge-tts."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from uuid import uuid4

import edge_tts

from muse_connect.config import Settings
from muse_connect.media.audio import convert_audio, ffmpeg_available
from muse_connect.proxy import ProxyManager

_MAX_SPEECH_LENGTH = 1200
_URL = re.compile(r"(?:https?://|www\.)[^\s<>()\[\]（）。，；：！？、]+", re.IGNORECASE)


def _speech_text(text: str) -> str:
    text = re.sub(r"(?ms)^[ \t]*(```|~~~)[^\n]*\n.*?^[ \t]*\1[^\n]*", " ", text)
    text = re.sub(r"!?\[([^\]\n]+)\]\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)", r"\1", text)
    text = re.sub(r"<https?://[^>\s]+>", "", text, flags=re.IGNORECASE)
    text = _URL.sub(lambda match: match[0][len(match[0].rstrip(".,!?;:")) :], text)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|>+[ \t]*|[-+*][ \t]+|\d+[.)][ \t]+)", "", text)
    text = re.sub(r"(\*\*|__|~~|\*|`+)(?=\S)(.+?)(?<=\S)\1", r"\2", text)
    text = re.sub(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)", r"\1", text)
    text = " ".join(text.split())

    if len(text) <= _MAX_SPEECH_LENGTH:
        return text
    note = "…（后续内容已省略）" if re.search(r"[\u4e00-\u9fff]", text) else "… Rest omitted."
    shortened = text[: _MAX_SPEECH_LENGTH - len(note)]
    boundary = max(shortened.rfind(char) for char in " .!?。！？；")
    if boundary >= len(shortened) * 0.85:
        shortened = shortened[: boundary + 1]
    return shortened.rstrip() + note


class TTSClient:
    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)

    async def synthesize(
        self, text: str, output_dir: Path, *, voice: str | None = None, fmt: str = "mp3"
    ) -> Path:
        clean_text = _speech_text(text)
        if not clean_text:
            raise ValueError("No speakable text remains for TTS")

        proxy = self._proxy_manager.resolve("tts", target_url="https://speech.platform.bing.com")
        output_dir.mkdir(parents=True, exist_ok=True)
        mp3 = output_dir / f"tts-{uuid4().hex}.mp3"
        communicator = edge_tts.Communicate(
            clean_text,
            voice=voice or self._settings.tts_voice,
            rate=self._settings.tts_rate,
            # edge-tts uses trust_env=True. aiohttp's empty proxy skips environment
            # discovery (unlike None) and opens the WebSocket directly.
            proxy=proxy or "",
        )
        try:
            await communicator.save(str(mp3))
        except (Exception, asyncio.CancelledError):
            mp3.unlink(missing_ok=True)
            raise

        if fmt.lower() == "ogg" and ffmpeg_available():
            ogg = await convert_audio(mp3, "ogg")
            mp3.unlink(missing_ok=True)
            return ogg
        return mp3
