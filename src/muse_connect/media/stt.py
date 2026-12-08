"""OpenAI-compatible speech transcription."""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from muse_connect.config import Settings
from muse_connect.media.audio import convert_audio, ffmpeg_available
from muse_connect.proxy import ProxyManager

logger = logging.getLogger(__name__)

_QQ_VOICE_EXTENSIONS = {".amr", ".silk", ".slk"}


class STTClient:
    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)

    def is_configured(self) -> bool:
        return bool(self._settings.stt_api_base_url.strip() and self._settings.stt_api_key.strip())

    async def transcribe(self, audio_path: Path) -> str:
        if not self.is_configured():
            raise RuntimeError("STT is not configured; set STT_API_BASE_URL and STT_API_KEY")

        if audio_path.suffix.lower() in _QQ_VOICE_EXTENSIONS and ffmpeg_available():
            with TemporaryDirectory(prefix="muse-stt-") as directory:
                try:
                    audio_path = await convert_audio(audio_path, "wav", output_dir=Path(directory))
                except RuntimeError:
                    # Stock FFmpeg builds may lack a SILK decoder. The provider may accept it.
                    logger.warning(
                        "FFmpeg could not decode %s audio; submitting the original",
                        audio_path.suffix,
                    )
                return await self._post_transcription(audio_path)

        return await self._post_transcription(audio_path)

    async def _post_transcription(self, audio_path: Path) -> str:
        settings = self._settings
        endpoint = f"{settings.stt_api_base_url.strip().rstrip('/')}/audio/transcriptions"
        data = {"model": settings.stt_model}
        if settings.stt_language.strip():
            data["language"] = settings.stt_language.strip()
        mime_type = mimetypes.guess_type(audio_path.name)[0] or "application/octet-stream"

        kwargs = self._proxy_manager.httpx_client_kwargs("stt", target_url=endpoint, timeout=60.0)
        async with httpx.AsyncClient(**kwargs) as client:
            with audio_path.open("rb") as audio:
                response = await client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {settings.stt_api_key.strip()}"},
                    data=data,
                    files={"file": (audio_path.name, audio, mime_type)},
                )
            response.raise_for_status()

        try:
            payload = response.json()
        except ValueError:
            return response.text.strip()
        transcript = payload.get("text") if isinstance(payload, dict) else payload
        if not isinstance(transcript, str):
            raise RuntimeError("STT returned a JSON response without a text transcript")
        return transcript.strip()
