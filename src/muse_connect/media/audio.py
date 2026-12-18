"""FFmpeg conversions for speech providers and chat voice notes."""

from __future__ import annotations

import asyncio
import io
import shutil
from contextlib import suppress
from pathlib import Path

import miniaudio
import pysilk

_AUDIO_ARGS = {
    "ogg": ("-c:a", "libopus", "-b:a", "32k"),
    "wav": ("-ar", "16000", "-ac", "1"),
    "mp3": ("-c:a", "libmp3lame", "-q:a", "4"),
    "amr": ("-ar", "8000", "-ac", "1", "-c:a", "libopencore_amrnb", "-b:a", "12.2k"),
}
_CONVERT_TIMEOUT_SEC = 30.0
_SILK_SAMPLE_RATE = 24000
_SILK_BIT_RATE = 24000
_SILK_SUFFIXES = (".silk", ".slk")


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def _decode_pcm_with_miniaudio(src: Path) -> bytes | None:
    try:
        decoded = miniaudio.decode_file(
            str(src),
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=_SILK_SAMPLE_RATE,
        )
    except (miniaudio.DecodeError, OSError, ValueError):
        return None
    samples = decoded.samples
    return samples.tobytes() if samples else b""


def _encode_silk_pcm(pcm: bytes) -> bytes:
    output = io.BytesIO()
    try:
        pysilk.encode(
            io.BytesIO(pcm),
            output,
            _SILK_SAMPLE_RATE,
            _SILK_BIT_RATE,
        )
    except Exception as exc:
        raise RuntimeError("SILK 编码失败") from exc
    return output.getvalue()


async def _decode_pcm_with_ffmpeg(src: Path) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(src),
            "-vn",
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            str(_SILK_SAMPLE_RATE),
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise RuntimeError("无法启动 FFmpeg 解码音频") from exc
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=_CONVERT_TIMEOUT_SEC)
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
        raise RuntimeError("FFmpeg 解码音频超时") from exc
    if process.returncode != 0 or not stdout:
        raise RuntimeError("无法解码音频文件")
    return stdout


async def _convert_to_silk(src: Path, output_dir: Path | None) -> Path:
    if not src.is_file():
        raise RuntimeError("音频文件不存在")
    directory = output_dir if output_dir is not None else src.parent
    directory.mkdir(parents=True, exist_ok=True)
    dst = directory / f"{src.stem}.silk"
    pcm = await asyncio.to_thread(_decode_pcm_with_miniaudio, src)
    if pcm is None and ffmpeg_available():
        pcm = await _decode_pcm_with_ffmpeg(src)
    if not pcm:
        raise RuntimeError("无法解码音频文件")
    silk = await asyncio.to_thread(_encode_silk_pcm, pcm)
    if not silk:
        raise RuntimeError("SILK 编码失败")
    await asyncio.to_thread(dst.write_bytes, silk)
    return dst


async def convert_audio(src: Path, dst_ext: str, *, output_dir: Path | None = None) -> Path:
    extension = dst_ext.lower().lstrip(".")
    if src.suffix.lower() == f".{extension}" or (
        extension == "silk" and src.suffix.lower() in _SILK_SUFFIXES
    ):
        return src
    if extension == "silk":
        return await _convert_to_silk(src, output_dir)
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
