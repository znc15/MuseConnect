from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from muse_connect.config import Settings
from muse_connect.media import audio, stt, tts


def _settings(tmp_path: Path, **values) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "MUSE_CONNECT_DATA_DIR": tmp_path,
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "MUSE_PROXY": "",
            "STT_API_BASE_URL": "https://speech.example/v1///",
            "STT_API_KEY": "test-key",
            "STT_MODEL": "test-whisper",
            "STT_LANGUAGE": "zh",
            "TTS_VOICE": "zh-CN-XiaoxiaoNeural",
            "TTS_RATE": "+15%",
            **values,
        },
    )


def _mock_http(monkeypatch, handler):
    real_client = httpx.AsyncClient
    factory = Mock(
        side_effect=lambda **kwargs: real_client(
            transport=httpx.MockTransport(handler),
            trust_env=False,
            timeout=kwargs["timeout"],
        )
    )
    monkeypatch.setattr(stt.httpx, "AsyncClient", factory)
    return factory


async def _multipart(request: httpx.Request) -> dict:
    body = await request.aread()
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + body
    )
    return {
        part.get_param("name", header="content-disposition"): part for part in message.iter_parts()
    }


@pytest.mark.parametrize(
    ("ext", "codec_args"),
    [
        ("ogg", ("-c:a", "libopus", "-b:a", "32k")),
        ("wav", ("-ar", "16000", "-ac", "1")),
        ("mp3", ("-c:a", "libmp3lame", "-q:a", "4")),
    ],
)
async def test_convert_audio_uses_platform_codec(tmp_path, monkeypatch, ext, codec_args):
    which = Mock(return_value=r"C:\bin\ffmpeg.exe")
    monkeypatch.setattr(audio.shutil, "which", which)
    process = Mock(returncode=0, communicate=AsyncMock(return_value=(None, b"")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)

    src = tmp_path / "voice.amr"
    directory = tmp_path / "converted"
    result = await audio.convert_audio(src, ext, output_dir=directory)

    assert result == directory / f"voice.{ext}"
    assert directory.is_dir()
    which.assert_called_once_with("ffmpeg")
    spawn.assert_awaited_once_with(
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-vn",
        *codec_args,
        str(result),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    process.communicate.assert_awaited_once()


async def test_convert_audio_already_in_format_short_circuits(tmp_path, monkeypatch):
    which = Mock(return_value=None)
    monkeypatch.setattr(audio.shutil, "which", which)
    src = tmp_path / "voice.MP3"
    assert await audio.convert_audio(src, ".mp3", output_dir=tmp_path / "elsewhere") == src
    which.assert_not_called()


async def test_convert_audio_reports_missing_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(audio.shutil, "which", lambda _: None)
    assert audio.ffmpeg_available() is False
    with pytest.raises(RuntimeError, match="ffmpeg is required to convert voice.amr to wav"):
        await audio.convert_audio(tmp_path / "voice.amr", "wav")


async def test_convert_audio_surfaces_ffmpeg_stderr(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ffmpeg_available", lambda: True)
    process = Mock(returncode=1, communicate=AsyncMock(return_value=(None, b"Unknown audio codec")))
    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(RuntimeError, match=r"voice\.slk to wav \(exit 1\): Unknown audio codec"):
        await audio.convert_audio(tmp_path / "voice.slk", "wav")


async def test_convert_audio_cancellation_reaps_ffmpeg(tmp_path, monkeypatch):
    entered = asyncio.Event()

    async def communicate():
        if not entered.is_set():
            entered.set()
            await asyncio.Future()
        return None, b""

    process = Mock(communicate=AsyncMock(side_effect=communicate))
    monkeypatch.setattr(audio, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    task = asyncio.create_task(audio.convert_audio(tmp_path / "voice.amr", "wav"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    process.kill.assert_called_once()
    assert process.communicate.await_count == 2


@pytest.mark.parametrize("missing", ["STT_API_BASE_URL", "STT_API_KEY"])
async def test_unconfigured_stt_fails_before_opening_audio_or_http(tmp_path, monkeypatch, missing):
    client_factory = Mock()
    monkeypatch.setattr(stt.httpx, "AsyncClient", client_factory)
    client = stt.STTClient(_settings(tmp_path, **{missing: "  "}))
    assert client.is_configured() is False
    with pytest.raises(RuntimeError, match="STT is not configured"):
        await client.transcribe(tmp_path / "missing.wav")
    client_factory.assert_not_called()


async def test_stt_sends_authenticated_multipart_and_proxy(tmp_path, monkeypatch):
    src = tmp_path / "voice.wav"
    src.write_bytes(b"wave-data")

    async def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://speech.example/v1/audio/transcriptions"
        assert request.headers["authorization"] == "Bearer test-key"
        fields = await _multipart(request)
        assert set(fields) == {"file", "model", "language"}
        assert fields["file"].get_filename() == "voice.wav"
        assert fields["file"].get_payload(decode=True) == b"wave-data"
        assert fields["model"].get_content() == "test-whisper"
        assert fields["language"].get_content() == "zh"
        return httpx.Response(200, json={"text": "  你好，Muse！\n"})

    proxy = "http://proxy.example:8080"
    factory = _mock_http(monkeypatch, respond)
    client = stt.STTClient(_settings(tmp_path, MUSE_PROXY=proxy))
    assert client.is_configured() is True
    assert await client.transcribe(src) == "你好，Muse！"
    factory.assert_called_once_with(proxy=proxy, timeout=60.0, trust_env=False, follow_redirects=False)


async def test_stt_accepts_plain_text_and_omits_blank_language(tmp_path, monkeypatch):
    src = tmp_path / "voice.ogg"
    src.write_bytes(b"ogg-data")

    async def respond(request):
        fields = await _multipart(request)
        assert set(fields) == {"file", "model"}
        return httpx.Response(200, text="\n  plain transcript  \n")

    _mock_http(monkeypatch, respond)
    assert (
        await stt.STTClient(_settings(tmp_path, STT_LANGUAGE="")).transcribe(src)
        == "plain transcript"
    )


@pytest.mark.parametrize("extension", [".amr", ".silk", ".SLK"])
async def test_stt_converts_qq_voice_in_a_temporary_directory(tmp_path, monkeypatch, extension):
    src = tmp_path / f"voice{extension}"
    src.write_bytes(b"qq-audio")
    outputs = []

    async def convert(path, ext, *, output_dir):
        assert path == src and ext == "wav"
        converted = output_dir / "voice.wav"
        outputs.append(converted)
        converted.write_bytes(b"mono-wave")
        return converted

    async def respond(request):
        attachment = (await _multipart(request))["file"]
        assert attachment.get_filename() == "voice.wav"
        assert attachment.get_payload(decode=True) == b"mono-wave"
        return httpx.Response(200, json={"text": "converted"})

    monkeypatch.setattr(stt, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(stt, "convert_audio", convert)
    _mock_http(monkeypatch, respond)
    assert await stt.STTClient(_settings(tmp_path)).transcribe(src) == "converted"
    assert len(outputs) == 1 and not outputs[0].exists()
    assert src.read_bytes() == b"qq-audio"


@pytest.mark.parametrize("has_ffmpeg", [True, False])
async def test_stt_tries_the_original_if_conversion_is_unavailable(
    tmp_path, monkeypatch, has_ffmpeg
):
    src = tmp_path / "voice.silk"
    src.write_bytes(b"silk-data")
    convert = AsyncMock(side_effect=RuntimeError("SILK decoder unavailable"))
    monkeypatch.setattr(stt, "ffmpeg_available", lambda: has_ffmpeg)
    monkeypatch.setattr(stt, "convert_audio", convert)

    async def respond(request):
        attachment = (await _multipart(request))["file"]
        assert attachment.get_filename() == "voice.silk"
        assert attachment.get_payload(decode=True) == b"silk-data"
        return httpx.Response(200, json={"text": "silk transcript"})

    _mock_http(monkeypatch, respond)
    assert await stt.STTClient(_settings(tmp_path)).transcribe(src) == "silk transcript"
    assert convert.await_count == int(has_ffmpeg)


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(401, json={"error": "Unauthorized"}), httpx.HTTPStatusError),
        (httpx.Response(200, json={"error": "No transcript"}), RuntimeError),
    ],
)
async def test_stt_surfaces_provider_errors(tmp_path, monkeypatch, response, error):
    src = tmp_path / "voice.wav"
    src.write_bytes(b"wave-data")
    _mock_http(monkeypatch, lambda _: response)
    with pytest.raises(error):
        await stt.STTClient(_settings(tmp_path)).transcribe(src)


@pytest.fixture
def edge_communicate(monkeypatch):
    async def save(path):
        Path(path).write_bytes(b"edge-mp3")

    communicate = Mock(return_value=Mock(save=AsyncMock(side_effect=save)))
    monkeypatch.setattr(tts.edge_tts, "Communicate", communicate)
    return communicate


async def test_tts_reads_clean_text_and_uses_voice_rate_and_proxy(tmp_path, edge_communicate):
    text = (
        "# Summary\n**Hello**, [guide](https://docs.example/a_(b)).\n"
        "- Use `muse_connect`.\n> Keep snake_case.\n"
        "```python\nprint(123)\n```\nhttps://example.org/page"
    )
    out_dir = tmp_path / "speech"
    proxy = "http://proxy.example:8080"
    result = await tts.TTSClient(_settings(tmp_path, MUSE_PROXY=proxy)).synthesize(
        text,
        out_dir,
        voice="en-US-JennyNeural",
    )
    edge_communicate.assert_called_once_with(
        "Summary Hello, guide. Use muse_connect. Keep snake_case.",
        voice="en-US-JennyNeural",
        rate="+15%",
        proxy=proxy,
    )
    edge_communicate.return_value.save.assert_awaited_once_with(str(result))
    assert result.parent == out_dir and result.suffix == ".mp3"
    assert result.read_bytes() == b"edge-mp3"


@pytest.mark.parametrize("has_ffmpeg", [True, False])
async def test_tts_ogg_conversion_or_mp3_fallback(
    tmp_path, monkeypatch, edge_communicate, has_ffmpeg
):
    async def convert(path, ext):
        assert path.read_bytes() == b"edge-mp3" and ext == "ogg"
        output = path.with_suffix(".ogg")
        output.write_bytes(b"ogg-opus")
        return output

    conversion = AsyncMock(side_effect=convert)
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: has_ffmpeg)
    monkeypatch.setattr(tts, "convert_audio", conversion)
    result = await tts.TTSClient(_settings(tmp_path)).synthesize("语音测试", tmp_path, fmt="ogg")
    edge_communicate.assert_called_once_with(
        "语音测试", voice="zh-CN-XiaoxiaoNeural", rate="+15%", proxy=""
    )

    if has_ffmpeg:
        assert result.suffix == ".ogg" and result.read_bytes() == b"ogg-opus"
        conversion.assert_awaited_once_with(result.with_suffix(".mp3"), "ogg")
        assert not result.with_suffix(".mp3").exists()
    else:
        assert result.suffix == ".mp3" and result.read_bytes() == b"edge-mp3"
        conversion.assert_not_awaited()


async def test_tts_truncates_long_speech_and_announces_it(tmp_path, edge_communicate):
    await tts.TTSClient(_settings(tmp_path)).synthesize("这是一段很长的回复。" * 250, tmp_path)
    (spoken,), _ = edge_communicate.call_args
    assert 1100 < len(spoken) <= 1200
    assert spoken.endswith("…（后续内容已省略）")


async def test_tts_rejects_empty_speech_before_contacting_provider(tmp_path, edge_communicate):
    with pytest.raises(ValueError, match="No speakable text"):
        await tts.TTSClient(_settings(tmp_path)).synthesize("<https://example.org/>", tmp_path)
    edge_communicate.assert_not_called()
