"""Proxy policy, client wiring and the administrative contract, without live accounts."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from http import HTTPStatus
from unittest.mock import AsyncMock, Mock

import aiohttp
import httpx
import pytest
from curl_cffi import CurlError
from fastapi.testclient import TestClient
from websockets.asyncio.server import serve

from muse_connect import main
from muse_connect.channels import onebot_v11, telegram
from muse_connect.channels.base import ChannelRegistry
from muse_connect.core.router import MessageRouter
from muse_connect.media.stt import STTClient
from muse_connect.media.tts import TTSClient
from muse_connect.models import Attachment, AttachmentKind, ChannelType, ChatScope
from muse_connect.muse import gateway as muse_gateway
from muse_connect.muse.base import MuseGatewayError
from muse_connect.muse.sdk_proxy import routed_proxy, sdk_route
from muse_connect.proxy import (
    ALL_PROXY_SCOPES,
    PROXY_KV_KEY,
    ProxyConfig,
    ProxyManager,
    ProxyRequiredError,
    ProxyServiceRule,
    ProxyUpdateRequest,
    ProxyValidationError,
    mask_proxy_url,
    resolve_proxy_for_config,
    validate_proxy_url,
)
from muse_connect.store import StateStore
from tests.test_muse import Wire, chat_event
from tests.test_router import FakeChannel, FakeMuse, inbound, isolated_settings

_GLOBAL = "http://user:global-secret@proxy.example:8080"
_GLOBAL_MASKED = "http://user:***@proxy.example:8080"
_CUSTOM = "socks5h://user:custom-secret@custom.example:1080"
_CUSTOM_MASKED = "socks5h://user:***@custom.example:1080"
_PROXY_ENV_NAMES = tuple(
    key
    for name in ("http", "https", "wss", "all")
    for key in (f"{name}_proxy", f"{name.upper()}_PROXY")
)
_AUTH = {"Authorization": "Bearer test-proxy-token"}


@asynccontextmanager
async def _open_store(settings):
    store = StateStore(settings.db_path)
    await store.initialize()
    try:
        yield store
    finally:
        await store.close()


def _capture_http(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        proxy = kwargs.pop("proxy")

        async def respond(request):
            return await handler(request, proxy)

        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    client_factory = Mock(side_effect=factory)
    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return client_factory


@pytest.mark.parametrize(
    ("url", "masked"),
    [
        ("", ""),
        ("https://[::1]:443", "https://[::1]:443"),
        (_GLOBAL, _GLOBAL_MASKED),
        (_CUSTOM, _CUSTOM_MASKED),
        ("http://user:p%40ss@[::1]:3128", "http://user:***@[::1]:3128"),
    ],
)
def test_proxy_url_validation_and_masking(url, masked):
    assert validate_proxy_url(f" {url} ") == url
    assert mask_proxy_url(url) == masked


@pytest.mark.parametrize(
    "url",
    [
        "ftp://user:secret@proxy.example",
        "user:secret@proxy.example",
        "http://",
        "http://proxy.example:0",
        "http://user:secret@proxy.example:bad",
        "http://proxy bad:3128",
    ],
)
def test_invalid_proxy_urls_do_not_expose_credentials(url):
    with pytest.raises(ProxyValidationError) as error:
        validate_proxy_url(url)
    assert "secret" not in str(error.value)
    assert mask_proxy_url(url) == "<invalid-proxy>"


def test_httpx_kwargs_and_env_priority(tmp_path):
    settings = isolated_settings(
        tmp_path,
        PROXY_ENABLED="",
        HTTPS_PROXY=_GLOBAL,
        HTTP_PROXY="http://fallback:80",
        MUSE_PROXY=_CUSTOM,
        TELEGRAM_PROXY="http://telegram:80",
        NO_PROXY="speech.example",
    )
    manager = ProxyManager(settings)
    assert manager.is_configured and manager.resolve("muse") == _CUSTOM
    assert manager.resolve("tts") == _GLOBAL
    assert manager.httpx_client_kwargs("telegram") == {
        "proxy": "http://telegram:80",
        "timeout": 45.0,
        "trust_env": False,
        "follow_redirects": False,
    }
    assert manager.httpx_client_kwargs(
        "stt", target_url="https://speech.example/v1", timeout=60
    ) == {
        "proxy": None,
        "timeout": 60,
        "trust_env": False,
        "follow_redirects": False,
    }
    off = ProxyManager(settings.model_copy(update={"proxy_enabled": False}))
    assert not off.is_configured and off.httpx_client_kwargs("muse")["proxy"] is None
    assert off.httpx_client_kwargs("muse")["trust_env"] is False


def test_service_resolution_and_strict_no_proxy_exemptions():
    config = ProxyConfig(
        enabled=True,
        default_proxy=_GLOBAL,
        no_proxy="192.168.1.0/24,fd00::7,[fd00::8]:80,napcat,example.com",
    )
    config.services["stt"] = ProxyServiceRule(mode="direct")
    config.services["tts"] = ProxyServiceRule(mode="custom", url=_CUSTOM)
    assert resolve_proxy_for_config(config, "muse") == _GLOBAL
    assert resolve_proxy_for_config(config, "stt") is None
    assert resolve_proxy_for_config(config, "tts") == _CUSTOM
    assert resolve_proxy_for_config(config, "onebot_media") is None
    assert resolve_proxy_for_config(config, "muse", target_url="https://cdn.example.com") is None
    config.proxy_only = True
    assert (
        resolve_proxy_for_config(config, "stt", target_url="https://speech.example.com") == _GLOBAL
    )
    assert resolve_proxy_for_config(config, "tts") == _CUSTOM
    assert (
        resolve_proxy_for_config(config, "onebot_media", target_url="https://qq.example.com")
        == _GLOBAL
    )
    assert resolve_proxy_for_config(config, "onebot_media", target_url="http://napcat:3001") is None
    assert (
        resolve_proxy_for_config(config, "onebot_media", target_url="http://192.168.1.9:80") is None
    )
    assert (
        resolve_proxy_for_config(config, "onebot_media", target_url="http://[fd00::7]:80") is None
    )
    assert (
        resolve_proxy_for_config(config, "onebot_media", target_url="http://[fd00::8]:80") is None
    )
    assert (
        resolve_proxy_for_config(config, "onebot_media", target_url="http://192.168.2.9:80")
        == _GLOBAL
    )
    config.no_proxy = "*"
    assert resolve_proxy_for_config(config, "muse", target_url="https://muse.ai/") == _GLOBAL
    config.enabled = False
    assert resolve_proxy_for_config(config, "onebot_media", target_url="http://[::1]:3001") is None
    with pytest.raises(ProxyRequiredError, match="总开关未启用"):
        resolve_proxy_for_config(config, "tts", target_url="https://speech.platform.bing.com")


@pytest.mark.parametrize("scope", ALL_PROXY_SCOPES)
@pytest.mark.parametrize(
    ("address", "message"), [("", "有效代理地址"), ("http://bad:0", "代理配置无效")]
)
def test_proxy_only_blocks_when_no_valid_proxy(scope, address, message):
    config = ProxyConfig(enabled=True, proxy_only=True, default_proxy=address, no_proxy="*")
    with pytest.raises(ProxyRequiredError, match=message):
        resolve_proxy_for_config(config, scope, target_url="https://muse.ai/")


async def test_runtime_proxy_persistence_listeners_and_masked_resubmission(tmp_path):
    settings = isolated_settings(tmp_path, HTTP_PROXY="http://env-proxy:8080")
    manager = ProxyManager(settings)
    changed = AsyncMock()
    manager.add_change_listener(changed)
    async with _open_store(settings) as store:
        await manager.load_from_store(store)
        changed.assert_not_called()
        first = await manager.update(
            store,
            ProxyUpdateRequest(
                enabled=True,
                proxy_only=True,
                default_proxy=_GLOBAL,
                services={"tts": {"mode": "custom", "url": _CUSTOM}},
            ),
        )
        assert first.source == "runtime" and first.default_has_auth
        assert first.default_proxy_masked == _GLOBAL_MASKED
        assert first.services["tts"].url_masked == _CUSTOM_MASKED
        second = await manager.update(
            store,
            ProxyUpdateRequest(
                enabled=True,
                proxy_only=True,
                default_proxy=first.default_proxy_masked,
                services={"tts": {"mode": "custom", "url": first.services["tts"].url_masked}},
            ),
        )
        assert second == first
        assert changed.await_count == 2 and changed.call_args.args[0].proxy_only
    async with _open_store(settings) as store:
        restarted = ProxyManager(settings)
        await restarted.load_from_store(store)
        assert restarted.to_view() == second
        assert restarted.resolve("muse") == _GLOBAL and restarted.resolve("tts") == _CUSTOM
        restarted.add_change_listener(changed)
        reset = await restarted.reset_to_env(store)
        assert reset.source == "env" and reset.default_proxy_masked == "http://env-proxy:8080"
        assert not reset.proxy_only and changed.await_count == 3
        assert await store.get_kv(PROXY_KV_KEY) == ""


async def test_unreadable_saved_config_blocks_external_connections_until_reset(tmp_path):
    settings = isolated_settings(tmp_path)
    manager = ProxyManager(settings)
    async with _open_store(settings) as store:
        await store.set_kv(PROXY_KV_KEY, '{"proxy_only":true,')
        await manager.load_from_store(store)
        assert manager.source == "runtime" and manager.proxy_only
        with pytest.raises(ProxyRequiredError):
            manager.resolve("muse")
        await manager.reset_to_env(store)
        assert manager.resolve("muse") is None


@pytest.mark.parametrize("enabled,proxy", [(True, ""), (False, _GLOBAL), (True, "http://bad:0")])
async def test_muse_proxy_only_blocks_before_sdk_and_reports_reason(
    tmp_path, monkeypatch, enabled, proxy
):
    settings = isolated_settings(
        tmp_path,
        MUSE_COOKIE="test-session",
        PROXY_ENABLED=enabled,
        PROXY_ONLY=True,
        HTTPS_PROXY=proxy,
    )
    sdk_factory = Mock()
    monkeypatch.setattr(muse_gateway.sdk, "Gateway", sdk_factory)
    gateway = muse_gateway.MuseGateway(settings)
    status = await gateway.connect()
    assert status.cookie_present and not status.connected and "仅走代理" in status.last_error
    with pytest.raises(MuseGatewayError, match="仅走代理"):
        await gateway.send_message("stays local")
    with pytest.raises(MuseGatewayError, match="仅走代理"):
        await gateway.update_cookie("new-session")
    sdk_factory.assert_not_called()
    assert not settings.cookies_file.exists()


@pytest.mark.parametrize("proxy", [None, _GLOBAL])
def test_sdk_route_never_touches_the_environment_and_ends_on_failure(monkeypatch, proxy):
    monkeypatch.setenv("HTTPS_PROXY", "http://host-proxy:3128")
    monkeypatch.setenv("wss_proxy", "http://host-ws:3128")
    monkeypatch.setenv("NO_PROXY", "*")
    names = (*_PROXY_ENV_NAMES, "no_proxy", "NO_PROXY")
    before = {key: os.environ.get(key) for key in names}
    with pytest.raises(RuntimeError, match="upstream"):
        with sdk_route(proxy):
            assert routed_proxy() == proxy
            assert {key: os.environ.get(key) for key in names} == before
            raise RuntimeError("upstream")
    assert {key: os.environ.get(key) for key in names} == before
    # Outside a route muse-cli may not open anything, with or without a host proxy.
    with pytest.raises(RuntimeError, match="outside sdk_route"):
        muse_gateway.sdk.rq.get("http://127.0.0.1:9/", timeout=1)
    with pytest.raises(RuntimeError, match="outside sdk_route"):
        muse_gateway.sdk.WebSocket().connect("ws://127.0.0.1:9/", timeout=1)
    assert not hasattr(muse_gateway.sdk.rq, "Session")  # a session would connect unpinned


async def test_curl_routes_through_proxy_despite_host_no_proxy_and_honors_direct(monkeypatch):
    hits = []

    async def serve_http(reader, writer, *, name):
        request = await reader.readuntil(b"\r\n\r\n")
        first_line = request.split(b"\r\n", 1)[0]
        hits.append((name, first_line))
        if first_line.startswith(b"CONNECT "):
            writer.write(
                b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    origin = await asyncio.start_server(
        lambda r, w: serve_http(r, w, name="origin"), "127.0.0.1", 0
    )
    proxy_server = await asyncio.start_server(
        lambda r, w: serve_http(r, w, name="proxy"), "127.0.0.1", 0
    )
    async with origin, proxy_server:
        target = f"127.0.0.1:{origin.sockets[0].getsockname()[1]}"
        url = f"http://{target}/probe"
        proxy = f"http://127.0.0.1:{proxy_server.sockets[0].getsockname()[1]}"
        for name in _PROXY_ENV_NAMES:
            monkeypatch.setenv(name, proxy)

        def get(route):
            with sdk_route(route):
                return muse_gateway.sdk.rq.get(url, timeout=3).text

        def open_wss():
            with sdk_route(proxy):
                muse_gateway.sdk.WebSocket().connect(
                    f"wss://{target}/probe", timeout=3, verify=True
                )

        monkeypatch.setenv("NO_PROXY", "*")
        monkeypatch.setenv("no_proxy", "*")
        assert await asyncio.to_thread(get, proxy) == "OK"
        with pytest.raises(CurlError):
            await asyncio.to_thread(open_wss)
        # A direct route stays direct although the host environment names a proxy.
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        assert await asyncio.to_thread(get, None) == "OK"
    assert hits == [
        ("proxy", f"GET {url} HTTP/1.1".encode()),
        ("proxy", f"CONNECT {target} HTTP/1.1".encode()),
        ("origin", b"GET /probe HTTP/1.1"),
    ]


async def test_muse_reload_switches_wire_and_gates_media_on_current_policy(tmp_path, monkeypatch):
    settings = isolated_settings(tmp_path, MUSE_COOKIE="test-session", HTTPS_PROXY=_GLOBAL)
    manager = ProxyManager(settings)
    first, second = Wire(), Wire()
    new_proxy = "http://new-proxy:8080"
    wires = iter((first, second))
    handshakes = []

    def sdk_open(*args, **kwargs):
        handshakes.append(routed_proxy())
        return next(wires)

    def download(ref):
        assert routed_proxy() == new_proxy
        return ref.encode()

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(muse_gateway.sdk, "Gateway", Mock(side_effect=sdk_open))
    second.download_file.side_effect = download
    gateway = muse_gateway.MuseGateway(settings, proxy_manager=manager)
    async with _open_store(settings) as store:
        manager.add_change_listener(gateway.reload_proxy)
        assert (await gateway.connect()).authenticated
        await manager.update(
            store, ProxyUpdateRequest(enabled=True, proxy_only=True, default_proxy=new_proxy)
        )
        first.close.assert_called_once()
        assert handshakes == [_GLOBAL, new_proxy]
        event = chat_event(10, resources=[{"path": "sandbox://workspace/test.png"}])
        attachments = await gateway._attachments(event, None)
        assert len(attachments) == 1 and attachments[0].filename.endswith(".png")
        # This represents the interval after publishing an unusable policy and before a listener.
        await store.set_kv(
            PROXY_KV_KEY, ProxyConfig(enabled=True, proxy_only=True).model_dump_json()
        )
        await manager.load_from_store(store)
        with pytest.raises(MuseGatewayError, match="仅走代理"):
            await gateway._attachments(event, None)
        second.close.assert_called_once()
        second.download_file.assert_called_once_with("/media/raw/workspace/test.png")
        await gateway.reload_proxy()
        assert "仅走代理" in (await gateway.get_status()).last_error
    assert handshakes == [_GLOBAL, new_proxy]


async def test_http_and_tts_clients_fail_closed_before_opening_any_transport(tmp_path, monkeypatch):
    settings = isolated_settings(
        tmp_path,
        PROXY_ONLY=True,
        TELEGRAM_ENABLED=True,
        TELEGRAM_BOT_TOKEN="test-bot",
        STT_API_BASE_URL="https://speech.example/v1",
        STT_API_KEY="test-key",
    )
    factory = Mock()
    edge = Mock()
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr("edge_tts.Communicate", edge)
    adapter = telegram.TelegramAdapter(settings)
    await adapter.start()
    try:
        with pytest.raises(telegram._TelegramAPIError, match="仅走代理"):
            await adapter._download_attachment(AttachmentKind.VOICE, {"file_id": "file-1"})
        assert "telegram" in adapter.status().extra["last_error"]
        with pytest.raises(ProxyRequiredError, match="stt"):
            await STTClient(settings).transcribe(tmp_path / "no-file.wav")
        with pytest.raises(ProxyRequiredError, match="tts"):
            await TTSClient(settings).synthesize("语音", tmp_path / "no-output")
        with pytest.raises(ProxyRequiredError, match="onebot_media"):
            await onebot_v11.OneBotV11Adapter(settings)._download_url(
                "https://qq.example/image.jpg"
            )
    finally:
        await adapter.stop()
    factory.assert_not_called()
    edge.assert_not_called()
    assert not (tmp_path / "no-output").exists()


@pytest.mark.parametrize("proxy", [None, _GLOBAL])
async def test_edge_tts_does_not_consult_system_proxy_in_either_mode(tmp_path, monkeypatch, proxy):
    settings = isolated_settings(
        tmp_path, PROXY_ENABLED=bool(proxy), PROXY_ONLY=bool(proxy), TTS_PROXY=proxy or ""
    )
    monkeypatch.setenv("WSS_PROXY", "http://ambient-proxy:8080")
    monkeypatch.setenv("NO_PROXY", "*")
    env_proxy = Mock(side_effect=AssertionError("Unexpected environment proxy lookup"))
    monkeypatch.setattr(aiohttp.client, "get_env_proxy_for_url", env_proxy)
    attempted = []

    class StopBeforeSocket(RuntimeError):
        pass

    async def direct(self, request, *args, **kwargs):
        attempted.append(("direct", request.url.host))
        raise StopBeforeSocket

    async def proxied(self, request, *args, **kwargs):
        attempted.append(("proxy", str(request.proxy)))
        raise StopBeforeSocket

    monkeypatch.setattr(aiohttp.TCPConnector, "_create_direct_connection", direct)
    monkeypatch.setattr(aiohttp.TCPConnector, "_create_proxy_connection", proxied)
    with pytest.raises(StopBeforeSocket):
        await TTSClient(settings).synthesize("语音测试", tmp_path)
    env_proxy.assert_not_called()
    assert attempted == ([("proxy", proxy)] if proxy else [("direct", "speech.platform.bing.com")])


@pytest.mark.parametrize("global_proxy", ["", _GLOBAL])
async def test_onebot_media_rechecks_proxy_policy_after_a_local_redirect(
    tmp_path, monkeypatch, global_proxy
):
    settings = isolated_settings(
        tmp_path, PROXY_ONLY=True, HTTPS_PROXY=global_proxy, NO_PROXY="napcat,qq.example"
    )
    hits = []

    async def reply(request, proxy):
        hits.append((str(request.url), proxy))
        if request.url.host == "napcat":
            return httpx.Response(302, headers={"location": "https://qq.example/image.png"})
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    factory = _capture_http(monkeypatch, reply)
    adapter = onebot_v11.OneBotV11Adapter(settings)
    if global_proxy:
        data = await adapter._read_attachment_source("http://napcat:3000/cache.png", False)
        assert data == (b"png", "cache.png", "image/png")
        assert hits == [
            ("http://napcat:3000/cache.png", None),
            ("https://qq.example/image.png", _GLOBAL),
        ]
    else:
        with pytest.raises(ProxyRequiredError, match="onebot_media"):
            await adapter._download_url("http://napcat:3000/cache.png")
        assert hits == [("http://napcat:3000/cache.png", None)]
    assert all(
        not call.kwargs["trust_env"] and call.kwargs["follow_redirects"]
        for call in factory.call_args_list
    )


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("127.0.0.1", True),
        ("napcat", True),
        ("relay.example", False),
        ("0x08080808", False),
    ],
)
async def test_onebot_forward_only_exempts_local_relays_in_strict_mode(
    tmp_path, monkeypatch, host, local
):
    settings = isolated_settings(
        tmp_path,
        PROXY_ONLY=True,
        ONEBOT_ENABLED=True,
        ONEBOT_MODE="forward",
        ONEBOT_FORWARD_WS_URL=f"ws://{host}:3001",
    )
    monkeypatch.setenv("WS_PROXY", "http://ambient-proxy:8080")
    entered = asyncio.Event()

    @asynccontextmanager
    async def connect(url, **kwargs):
        assert url == f"ws://{host}:3001"
        assert kwargs["proxy"] is None and kwargs["host"] == host
        entered.set()
        yield Mock(recv=AsyncMock(side_effect=asyncio.CancelledError))

    open_ws = Mock(side_effect=connect)
    monkeypatch.setattr(onebot_v11.websockets, "connect", open_ws)
    adapter = onebot_v11.OneBotV11Adapter(settings)
    await adapter.start()
    try:
        if not local:
            await asyncio.sleep(0)
            open_ws.assert_not_called()
            assert "仅走代理" in adapter.status().detail
        else:
            await asyncio.wait_for(entered.wait(), 2)
            open_ws.assert_called_once()
    finally:
        await adapter.stop()


async def test_direct_onebot_forward_does_not_follow_cross_origin_redirect(tmp_path, monkeypatch):
    redirect_hit, target_hit, attempt_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handle(_connection):
        pass

    def target_request(connection, _request):
        target_hit.set()
        return connection.respond(HTTPStatus.BAD_GATEWAY, "unexpected connection")

    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    async with serve(handle, "127.0.0.1", 0, process_request=target_request) as target:
        target_address = f"127.0.0.1:{target.sockets[0].getsockname()[1]}"
        monkeypatch.setenv("WS_PROXY", f"http://{target_address}")

        def redirect(connection, _request):
            redirect_hit.set()
            response = connection.respond(HTTPStatus.FOUND, "redirect")
            response.headers["Location"] = f"ws://{target_address}/"
            return response

        async with serve(handle, "127.0.0.1", 0, process_request=redirect) as relay:
            settings = isolated_settings(
                tmp_path,
                PROXY_ONLY=True,
                ONEBOT_ENABLED=True,
                ONEBOT_MODE="forward",
                ONEBOT_FORWARD_WS_URL=f"ws://127.0.0.1:{relay.sockets[0].getsockname()[1]}",
            )
            connect = onebot_v11.websockets.connect

            @asynccontextmanager
            async def observe(*args, **kwargs):
                try:
                    async with connect(*args, **kwargs) as ws:
                        yield ws
                finally:
                    attempt_finished.set()

            monkeypatch.setattr(onebot_v11.websockets, "connect", observe)
            adapter = onebot_v11.OneBotV11Adapter(settings)
            await adapter.start()
            try:
                await asyncio.wait_for(attempt_finished.wait(), 2)
                assert redirect_hit.is_set() and not target_hit.is_set()
                assert not adapter.status().connected
            finally:
                await adapter.stop()


@pytest.mark.parametrize("had_proxy", [True, False])
async def test_telegram_reload_replaces_active_client_or_recovers_blocked_start(
    tmp_path, monkeypatch, had_proxy
):
    initial_proxy = _GLOBAL if had_proxy else ""
    settings = isolated_settings(
        tmp_path,
        PROXY_ONLY=True,
        HTTPS_PROXY=initial_proxy,
        TELEGRAM_ENABLED=True,
        TELEGRAM_BOT_TOKEN="test-bot",
    )
    manager = ProxyManager(settings)
    adapter = telegram.TelegramAdapter(settings, proxy_manager=manager)
    polled = asyncio.Event()
    requests = []

    async def reply(request, proxy):
        method = request.url.path.rsplit("/", 1)[-1]
        requests.append((method, proxy))
        if method == "getUpdates":
            polled.set()
            await asyncio.Future()
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/clip.ogg"}})
        if method == "clip.ogg":
            return httpx.Response(200, content=b"voice", headers={"content-type": "audio/ogg"})
        return httpx.Response(200, json={"ok": True, "result": {"id": 123}})

    monkeypatch.setattr(telegram, "_INITIAL_BACKOFF", 0.01)
    factory = _capture_http(monkeypatch, reply)
    new_proxy = "http://changed-proxy:8181"
    async with _open_store(settings) as store:
        # Verify requests issued before the hot-reload callback also bypass the stale client.
        async def before_reload(_config):
            await adapter._api("getMe")

        manager.add_change_listener(before_reload)
        manager.add_change_listener(adapter.reload_proxy)
        await adapter.start()
        if had_proxy:
            await asyncio.wait_for(polled.wait(), 2)
        old = adapter._client
        try:
            await manager.update(
                store, ProxyUpdateRequest(enabled=True, proxy_only=True, default_proxy=new_proxy)
            )
            assert old.is_closed if had_proxy else old is None
            assert adapter._client is not None and adapter._client is not old
            result = await adapter._download_attachment(AttachmentKind.VOICE, {"file_id": "file-1"})
            assert result.size_bytes == 5
            assert ("getMe", new_proxy) in requests
            assert ("getFile", new_proxy) in requests and ("clip.ogg", new_proxy) in requests
            if not had_proxy:
                await asyncio.wait_for(polled.wait(), 2)
                assert ("getUpdates", new_proxy) in requests
        finally:
            await adapter.stop()
    assert all(call.kwargs["trust_env"] is False for call in factory.call_args_list)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/proxy"),
        ("PUT", "/api/proxy"),
        ("POST", "/api/proxy/reset"),
        ("POST", "/api/proxy/test"),
    ],
)
def test_proxy_api_requires_bearer_admin_auth(tmp_path, method, path):
    with TestClient(
        main.build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="test-proxy-token"))
    ) as client:
        assert client.request(method, path, params={"token": "test-proxy-token"}).status_code == 401


def test_proxy_api_state_masking_validation_and_connectivity(tmp_path, monkeypatch):
    settings = isolated_settings(
        tmp_path, ADMIN_TOKEN="test-proxy-token", HTTPS_PROXY="http://env:3128"
    )
    app = main.build_runtime(settings)
    probe_hits = []

    async def probe(request, proxy):
        probe_hits.append((request.url.host, proxy))
        return (
            httpx.Response(200, json={"ip": "192.0.2.8"})
            if "ipify" in request.url.host
            else httpx.Response(401)
        )

    factory = _capture_http(monkeypatch, probe)
    with TestClient(app, headers=_AUTH) as client:
        assert client.get("/api/proxy").json()["source"] == "env"
        payload = {
            "enabled": True,
            "proxy_only": True,
            "default_proxy": _GLOBAL,
            "services": {"onebot_media": {"mode": "custom", "url": _CUSTOM}},
        }
        updated = client.put("/api/proxy", json=payload)
        assert updated.status_code == 200
        assert (
            updated.json()["ok"]
            and updated.json()["proxy"]["default_proxy_masked"] == _GLOBAL_MASKED
        )
        assert updated.json()["proxy"]["services"]["onebot_media"]["url_masked"] == _CUSTOM_MASKED
        assert client.get("/api/proxy").json() == updated.json()["proxy"]
        status = client.get("/api/status").json()
        assert status["proxy_configured"] is True and status["proxy"] == {
            "enabled": True,
            "proxy_only": True,
            "default_proxy_masked": _GLOBAL_MASKED,
            "source": "runtime",
        }
        for body in ({}, None):
            report = client.post("/api/proxy/test", json=body).json()
            assert report["ok"] and report["exit_ip"] == "192.0.2.8"
            assert all(
                r["via_proxy"] and r["proxy_masked"] == _GLOBAL_MASKED for r in report["results"]
            )
        assert (
            client.post(
                "/api/proxy/test",
                content="null",
                headers={"Content-Type": "application/json"},
            ).json()["ok"]
        )
        assert len(probe_hits) == 9 and all(proxy == _GLOBAL for _, proxy in probe_hits)
        assert all(call.kwargs["trust_env"] is False for call in factory.call_args_list)
        direct_candidate = client.post("/api/proxy/test", json={"enabled": False})
        assert direct_candidate.status_code == 200 and direct_candidate.json()["ok"] is True
        assert all(not r["via_proxy"] for r in direct_candidate.json()["results"])
        assert len(probe_hits) == 12

        other = client.post("/api/proxy/test", json={"enabled": True, "default_proxy": _CUSTOM})
        assert other.json()["ok"] and other.json()["results"][0]["proxy_masked"] == _CUSTOM_MASKED
        assert client.get("/api/proxy").json() == updated.json()["proxy"]
        bad_url = {"enabled": True, "default_proxy": "ftp://user:bad-secret@proxy"}
        validation = [
            client.put("/api/proxy", json=bad_url),
            client.post("/api/proxy/test", json=bad_url),
            client.put("/api/proxy", json={"default_proxy": _GLOBAL}),
            client.post(
                "/api/proxy/test",
                content='{"unparseable":',
                headers={"Content-Type": "application/json"},
            ),
        ]
        assert all(
            response.status_code == 400 and "detail" in response.json() for response in validation
        )
        assert "协议" in validation[0].json()["detail"]
        reset = client.post("/api/proxy/reset")
        assert reset.json()["ok"] and reset.json()["proxy"]["source"] == "env"
        assert reset.json()["proxy"]["default_proxy_masked"] == "http://env:3128"
        activities = client.get("/api/activities").json()["activities"]
        network = [event for event in activities if event["kind"] == "network"]
        assert [e["title"] for e in network] == ["已更新网络代理配置", "已恢复环境变量代理默认配置"]
        assert _GLOBAL_MASKED in network[0]["detail"] and "仅走代理：开启" in network[0]["detail"]
        assert _CUSTOM_MASKED in network[0]["detail"]
        for data in [
            updated.text,
            status,
            reset.text,
            activities,
            other.text,
            *[r.text for r in validation],
        ]:
            assert all(
                secret not in str(data)
                for secret in ("global-secret", "custom-secret", "bad-secret")
            )


def test_runtime_loads_saved_proxy_before_startup_and_hot_reloads_both_clients(
    tmp_path, monkeypatch
):
    settings = isolated_settings(
        tmp_path,
        MUSE_CONNECT_MOCK=False,
        ADMIN_TOKEN="test-proxy-token",
        MUSE_COOKIE="test-session",
        TELEGRAM_ENABLED=True,
        TELEGRAM_BOT_TOKEN="test-bot",
    )

    async def seed():
        async with _open_store(settings) as store:
            await ProxyManager(settings).update(
                store,
                ProxyUpdateRequest(
                    enabled=True,
                    proxy_only=True,
                    default_proxy=_GLOBAL,
                    services={"telegram": {"mode": "custom", "url": _CUSTOM}},
                ),
            )

    asyncio.run(seed())
    wire, next_wire = Wire(), Wire()
    for candidate in (wire, next_wire):
        candidate.responses["egress.approvals"] = {}
    sockets = iter((wire, next_wire))
    handshakes = []

    def sdk_open(*args, **kwargs):
        handshakes.append(routed_proxy())
        return next(sockets)

    async def reply(request, proxy):
        if request.url.path.endswith("/getUpdates"):
            await asyncio.Future()
        return httpx.Response(200, json={"ok": True, "result": {"id": 123}})

    monkeypatch.setattr(muse_gateway.sdk, "Gateway", sdk_open)
    factory = _capture_http(monkeypatch, reply)
    app = main.build_runtime(settings)
    new_telegram = "http://telegram-new:8080"
    new_default = "http://muse-new:8080"
    with TestClient(app, headers=_AUTH) as client:
        assert handshakes == [_GLOBAL] and factory.call_args.kwargs["proxy"] == _CUSTOM
        adapter = app.state.context.channels.get(ChannelType.TELEGRAM)
        old = adapter._client
        response = client.put(
            "/api/proxy",
            json={
                "enabled": True,
                "proxy_only": True,
                "default_proxy": new_default,
                "services": {
                    "telegram": {"mode": "custom", "url": new_telegram},
                },
            },
        )
        assert response.status_code == 200
        wire.close.assert_called_once()
        assert handshakes == [_GLOBAL, new_default] and old.is_closed
        assert factory.call_args.kwargs["proxy"] == new_telegram
    next_wire.close.assert_called_once()


async def test_router_admin_proxy_commands_work_without_a_muse_session(tmp_path):
    settings = isolated_settings(tmp_path, HTTPS_PROXY=_GLOBAL)
    manager = ProxyManager(settings)
    muse, qq = FakeMuse(), FakeChannel(ChannelType.QQ)
    channels = ChannelRegistry()
    channels.register(qq)
    async with _open_store(settings) as store:
        router = MessageRouter(settings, muse, store, channels, proxy_manager=manager)
        await router.handle_inbound(inbound("/proxy only on", user_id="12", chat_id="12"))
        assert "仅供管理员" in qq.sent.pop().text and not manager.proxy_only
        await router.handle_inbound(inbound("/proxy"))
        reply = qq.sent.pop().text
        assert all(
            label in reply
            for label in (*ALL_PROXY_SCOPES, _GLOBAL_MASKED, "环境变量", "仅走代理：关闭")
        )
        assert "global-secret" not in reply
        await router.handle_inbound(inbound("/proxy only on", chat_id="100", scope=ChatScope.GROUP))
        assert "仅走代理：开启" in qq.sent.pop().text and manager.proxy_only
        assert not muse.new_titles and not await store.list_bindings()
        await router.handle_inbound(inbound("/status"))
        assert "代理：仅走代理" in qq.sent.pop().text
        await router.handle_inbound(inbound("/proxy only off"))
        assert "仅走代理：关闭" in qq.sent.pop().text and not manager.proxy_only
        await router.handle_inbound(inbound("/help"))
        assert "/proxy" in qq.sent.pop().text
        await manager.update(store, ProxyUpdateRequest(enabled=False))
        await router.handle_inbound(inbound("/proxy only on"))
        assert "先配置全局代理地址" in qq.sent.pop().text and not manager.proxy_only
        assert len([a for a in await store.list_activities() if a.kind == "network"]) == 2


@pytest.mark.parametrize("service", ["muse", "stt", "tts"])
async def test_router_reports_proxy_blocks_and_keeps_text_if_tts_is_blocked(tmp_path, service):
    settings = isolated_settings(
        tmp_path,
        MUSE_COOKIE="test-session",
        PROXY_ONLY=True,
        STT_API_BASE_URL="https://speech.example/v1",
        STT_API_KEY="test-key",
        TTS_DEFAULT_MODE="on",
    )
    manager = ProxyManager(settings)
    muse = (
        muse_gateway.MuseGateway(settings, proxy_manager=manager)
        if service == "muse"
        else FakeMuse()
    )
    qq = FakeChannel(ChannelType.QQ)
    qq.edit_success = False
    channels = ChannelRegistry()
    channels.register(qq)
    async with _open_store(settings) as store:
        router = MessageRouter(
            settings,
            muse,
            store,
            channels,
            proxy_manager=manager,
            stt=STTClient(settings, proxy_manager=manager),
            tts=TTSClient(settings, proxy_manager=manager),
        )
        message = inbound("Hello")
        if service == "stt":
            message = message.model_copy(
                update={
                    "is_voice_input": True,
                    "attachments": [
                        Attachment(
                            kind=AttachmentKind.VOICE, local_path=str(tmp_path / "missing.wav")
                        ),
                    ],
                }
            )
        await router.handle_inbound(message)
        assert "仅走代理" in qq.sent[-1].text and "已拦截" in qq.sent[-1].text
        assert service in qq.sent[-1].text
        if service == "tts":
            assert muse.reply_text in qq.sent[-1].text
        if service == "muse":
            assert qq.deleted == [("10", "progress")]
        assert any(entry.kind == "network" for entry in await store.list_activities())


def test_cli_inspects_persisted_proxy_and_fails_closed_using_it(tmp_path, monkeypatch, capsys):
    settings = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, MUSE_COOKIE="test-session", HTTPS_PROXY=_GLOBAL
    )

    async def seed():
        cfg = ProxyConfig(enabled=False, proxy_only=True, default_proxy=_GLOBAL)
        cfg.services["tts"] = ProxyServiceRule(mode="custom", url=_CUSTOM)
        cfg.services["stt"] = ProxyServiceRule(
            mode="custom", url="http://user:stt-secret@proxy:bad"
        )
        async with _open_store(settings) as store:
            await store.set_kv(PROXY_KV_KEY, cfg.model_dump_json())

    asyncio.run(seed())
    assert main._doctor(settings) == 1
    printed = capsys.readouterr().out
    assert all(
        value in printed
        for value in (
            "代理策略",
            "仅走代理",
            "运行时",
            _GLOBAL_MASKED,
            _CUSTOM_MASKED,
            "FAIL stt 自定义代理",
        )
    )
    assert not any(secret in printed for secret in ("global-secret", "custom-secret", "stt-secret"))
    factory = Mock()
    monkeypatch.setattr(muse_gateway.sdk, "Gateway", factory)
    status = asyncio.run(main._check_gateway(settings))
    factory.assert_not_called()
    assert not status.connected and "总开关未启用" in status.last_error
