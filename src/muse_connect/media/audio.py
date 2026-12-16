"""FFmpeg conversions for speech providers and chat voice notes."""

from __future__ import annotations

import asyncio
import shutil
from contextlib import suppress
from pathlib import Path

_AUDIO_ARGS = {
    "ogg": ("-c:a", "libopus", "-b:a", "32k"),
    "wav": ("-ar", "16000", "-ac", "1"),
    "mp3": ("-c:a", "libmp3lame", "-q:a", "4"),
    "amr": ("-ar", "8000", "-ac", "1", "-c:a", "libopencore_amrnb", "-b:a", "12.2k"),
}
_CONVERT_TIMEOUT_SEC = 30.0


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


async def convert_audio(src: Path, dst_ext: str, *, output_dir: Path | None = None) -> Path:
    extension = dst_ext.lower().lstrip(".")
    if src.suffix.lower() == f".{extension}":
        return src
    if extension not in _AUDIO_ARGS:
        raise ValueError(f"Unsupported audio format: {dst_ext}")
    if not ffmpeg_available():
        raise RuntimeError(f"ffmpeg is required to convert {src.name} to {extension}")

    directory = output_dir if output_dir is not None else src.parent
    directory.mkdir(parents=True, exist_ok=True)
    dst = directory / f"{src.stem}.{extension}"
    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-vn",
            *_AUDIO_ARGS[extension],
            str(dst),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise RuntimeError(f"Could not start ffmpeg: {exc}") from exc

    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=_CONVERT_TIMEOUT_SEC)
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise
    except TimeoutError as exc:
        with suppress(ProcessLookupError):
            process.kill()
        with suppress(Exception):
            await process.communicate()
        raise RuntimeError(
            f"ffmpeg timed out converting {src.name} to {extension}."
        ) from exc
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()[-1000:]
        raise RuntimeError(
            f"ffmpeg failed converting {src.name} to {extension} (exit {process.returncode}): "
            f"{detail or 'no diagnostic output'}"
        )
    return dst
