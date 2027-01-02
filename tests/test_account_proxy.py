"""Per-account exits: validation, storage, routing, and isolation between accounts."""

from __future__ import annotations

import asyncio
import struct
from collections import Counter
from contextlib import suppress
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from curl_cffi import CurlError, CurlOpt
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from muse_connect import main
from muse_connect.main import build_runtime
from muse_connect.muse import gateway as muse_gateway
from muse_connect.muse import sdk_proxy
from muse_connect.muse.base import MuseGatewayError
from muse_connect.muse.gateway import MuseGateway
from muse_connect.muse.quota import decode_quota
from muse_connect.muse.sdk_proxy import routed_proxy, sdk_route
from muse_connect.proxy import (
    ProxyManager,
    ProxyRequiredError,
    ProxyTestResponse,
    ProxyUpdateRequest,
    ProxyValidationError,
    _probe,
    mask_account_proxy,
    merge_account_proxy,
    validate_account_proxy,
)
from muse_connect.web.accounts import _KEY, apply_service_exit
from tests.test_muse import Wire
from tests.test_proxy import _capture_http, _open_store
from tests.test_router import isolated_settings

HEADERS = {"Authorization": "Bearer local-test"}
MUSE = "https://muse.ai/"
RULE = "http://muse-rule.example:8080"
EXIT_A = "socks5h://exit-a.example:1080"
EXIT_B = "socks5h://user:exit-secret@exit-b.example:1080"
EXIT_B_MASKED = "socks5h://user:***@exit-b.example:1080"
EXIT_C = "socks5h://exit-c.example:1080"
# How an exit is typed and shown: host:port:username:password.
TYPED_B = "exit-b.example:1080:user:exit-secret"
SHOWN_B = "exit-b.example:1080:user:***"


def test_account_proxy_is_typed_and_shown_as_host_port_username_password():
    assert validate_account_proxy(f" {TYPED_B} ") == EXIT_B
    assert validate_account_proxy("exit-a.example:1080") == EXIT_A
    assert mask_account_proxy(EXIT_B) == SHOWN_B
    assert mask_account_proxy(EXIT_A) == "exit-a.example:1080" and mask_account_proxy("") == ""
    # A password may hold colons and URL characters. curl receives it percent-encoded.
    special = validate_account_proxy("203.0.113.7:1080:user-zone_us:p@ss:w/rd#1")
    assert special == "socks5h://user-zone_us:p%40ss%3Aw%2Frd%231@203.0.113.7:1080"
    assert mask_account_proxy(special) == "203.0.113.7:1080:user-zone_us:***"
    literal = validate_account_proxy("[2001:db8::1]:1080:user:pw")
    assert literal == "socks5h://user:pw@[2001:db8::1]:1080"
    assert mask_account_proxy(literal) == "[2001:db8::1]:1080:user:***"
    # The stored URL is accepted as input too, and always resolves names at the exit.
    assert validate_account_proxy("socks5://user:pw@exit.example:1080") == (
        "socks5h://user:pw@exit.example:1080"
    )
    assert validate_account_proxy("  ") == ""
    for bad in (
        "exit.example",
        "exit.example:1080:user",
        "exit.example:port:user:pw",
        "exit.example:99999",
        "exit.example:0",
        "exit.example:1080:us er:pw",
        "http://exit.example:8080",
        "socks4://exit.example:1080",
        "socks5://exit.example",
    ):
        with pytest.raises(ProxyValidationError):
            validate_account_proxy(bad)
    assert merge_account_proxy(SHOWN_B, EXIT_B) == EXIT_B
    assert merge_account_proxy("", EXIT_B) == ""
    assert merge_account_proxy("exit-c.example:1080", EXIT_B) == EXIT_C
    for edited, saved in ((SHOWN_B, ""), ("moved.example:1080:user:***", EXIT_B)):
        with pytest.raises(ProxyValidationError, match="重新填写"):
            merge_account_proxy(edited, saved)


def test_account_exit_wins_over_the_muse_rule_the_main_switch_and_proxy_only(tmp_path):
    off = ProxyManager(isolated_settings(tmp_path, PROXY_ENABLED=False, MUSE_PROXY=RULE))
    assert off.resolve("muse", target_url=MUSE) is None
    assert off.resolve_account(EXIT_A, target_url=MUSE) == EXIT_A
    assert off.resolve_account("", target_url=MUSE) is None
    rule = ProxyManager(isolated_settings(tmp_path, MUSE_PROXY=RULE))
    assert rule.resolve_account(EXIT_A, target_url=MUSE) == EXIT_A
    assert rule.resolve_account(None, target_url=MUSE) == RULE
    strict = ProxyManager(isolated_settings(tmp_path, PROXY_ONLY=True))
    assert strict.resolve_account(EXIT_A, target_url=MUSE) == EXIT_A
    with pytest.raises(ProxyRequiredError):
        strict.resolve_account(None, target_url=MUSE)


async def _socks5(name: str, hits: Counter, auth: tuple[str, str] | None = None):
    """A minimal RFC 1928 relay that counts the connections it carried."""

    async def pipe(reader, writer):
        with suppress(ConnectionError, OSError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()

    async def relay(reader, writer):
        try:
            _, count = struct.unpack("BB", await reader.readexactly(2))
            await reader.readexactly(count)
            if auth:
                writer.write(b"\x05\x02")
                await reader.readexactly(1)
                user = await reader.readexactly((await reader.readexactly(1))[0])
                password = await reader.readexactly((await reader.readexactly(1))[0])
                granted = (user.decode(), password.decode()) == auth
                writer.write(b"\x01" + (b"\x00" if granted else b"\x01"))
                if not granted:
                    return
            else:
                writer.write(b"\x05\x00")
            _, _, _, kind = struct.unpack("BBBB", await reader.readexactly(4))
            if kind == 1:
                host = ".".join(map(str, await reader.readexactly(4)))
            else:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            port = struct.unpack("!H", await reader.readexactly(2))[0]
            upstream_reader, upstream_writer = await asyncio.open_connection(host, port)
            hits[name] += 1
            writer.write(b"\x05\x00\x00\x01" + bytes(6))
            await asyncio.gather(pipe(reader, upstream_writer), pipe(upstream_reader, writer))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(relay, "127.0.0.1", 0)


def _port(server) -> int:
    return server.sockets[0].getsockname()[1]


async def test_two_accounts_keep_separate_exits_and_a_dead_one_holds_nobody_up(monkeypatch):
    hits: Counter = Counter()

    async def origin_reply(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    async def echo(connection):
        with suppress(ConnectionClosed):
            async for message in connection:
                await connection.send(message)

    async def hold(reader, _writer):
        await reader.read()  # accepts, then never answers

    origin = await asyncio.start_server(origin_reply, "127.0.0.1", 0)
    dead = await asyncio.start_server(hold, "127.0.0.1", 0)
    first = await _socks5("a", hits)
    second = await _socks5("b", hits, auth=("user-zone", "p@ss:w/rd"))
    async with origin, dead, first, second, serve(echo, "127.0.0.1", 0) as sockets:
        url = f"http://127.0.0.1:{_port(origin)}/"
        ws_url = f"ws://127.0.0.1:{_port(sockets)}/"
        exit_a = f"socks5h://127.0.0.1:{_port(first)}"
        exit_b = validate_account_proxy(f"127.0.0.1:{_port(second)}:user-zone:p@ss:w/rd")
        exit_dead = f"socks5h://127.0.0.1:{_port(dead)}"
        # Had anything still read the environment, it would hang on the dead exit.
        for name in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "ws_proxy"):
            monkeypatch.setenv(name, exit_dead)

        def sign_in(proxy, timeout=5):
            # The same two steps as muse-cli's Gateway(): HTTP auth, then its WebSocket upgrade.
            with sdk_route(proxy) as route:
                assert sdk.rq.get(url, impersonate="chrome", timeout=timeout).text == "ok"
                sdk._open_websocket(ws_url).close()
            return route

        def stuck():
            with sdk_route(exit_dead):
                sdk.rq.get(url, impersonate="chrome", timeout=3)

        waiting = asyncio.create_task(asyncio.to_thread(stuck))
        await asyncio.sleep(0.2)
        routes = await asyncio.gather(
            *(asyncio.to_thread(sign_in, proxy) for proxy in (exit_a, exit_b, exit_a, exit_b))
        )
        assert not waiting.done()  # nobody queued behind the dead exit
        assert hits == {"a": 4, "b": 4}
        assert all(not route.bypassed for route in routes)
        with pytest.raises(CurlError):
            await waiting
        # A rejected password ends the sign-in. It is never retried directly.
        wrong = validate_account_proxy(f"127.0.0.1:{_port(second)}:user-zone:wrong")
        with pytest.raises(CurlError):
            await asyncio.to_thread(sign_in, wrong)
        assert hits == {"a": 4, "b": 4}
        assert (await asyncio.to_thread(sign_in, None)).proxy is None  # explicit direct
        assert hits == {"a": 4, "b": 4}
        # The console's "test" button reads the same password through its own client.
        assert (await _probe("muse", "origin", url, False, exit_b)).ok and hits["b"] == 5
        assert not (await _probe("muse", "origin", url, False, wrong)).ok and hits["b"] == 5


async def test_gateway_keeps_its_own_exit_and_never_falls_back(tmp_path, monkeypatch):
    settings = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, MUSE_COOKIE="s", MUSE_PROXY=RULE)
    manager = ProxyManager(settings)
    handshakes, wires = [], []

    def sdk_open(*_args, **_kwargs):
        handshakes.append(routed_proxy())
        wires.append(Wire())
        return wires[-1]

    monkeypatch.setattr(sdk, "Gateway", sdk_open)
    gateway = MuseGateway(settings, proxy_manager=manager, account_proxy=EXIT_A)
    async with _open_store(settings) as store:
        manager.add_change_listener(gateway.reload_proxy)
        assert (await gateway.connect()).authenticated and handshakes == [EXIT_A]
        # Another route changes: this login keeps its socket.
        other = "http://other-rule.example:8080"
        await manager.update(store, ProxyUpdateRequest(enabled=True, default_proxy=other))
        assert handshakes == [EXIT_A]
        wires[0].close.assert_not_called()
        gateway.set_account_proxy(EXIT_C)
        await gateway.reload_proxy()
        assert handshakes == [EXIT_A, EXIT_C]
        wires[0].close.assert_called_once()
        gateway.set_account_proxy(None)
        await gateway.reload_proxy()
        assert handshakes == [EXIT_A, EXIT_C, other]
        # A saved exit that cannot be read: offline, not rerouted.
        gateway.set_account_proxy(None, error="无法读取此账号的代理")
        await gateway.reload_proxy()
        status = await gateway.get_status()
        assert not status.connected and "无法读取" in status.last_error
        with pytest.raises(MuseGatewayError, match="无法读取"):
            await gateway.list_sessions()
        assert len(handshakes) == 3
    await gateway.close()


async def test_sdk_handshake_is_pinned_and_one_that_goes_around_is_refused(tmp_path, monkeypatch):
    settings = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, MUSE_COOKIE="s")
    sent = []
    monkeypatch.setattr(
        sdk_proxy.curl_requests, "request", lambda *_a, **kw: sent.append(kw["curl_options"])
    )
    monkeypatch.setattr(
        sdk_proxy.curl_requests.WebSocket,
        "connect",
        lambda _self, _url, **kw: sent.append(kw["curl_options"]),
    )

    class Handshake(Wire):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            sdk.rq.post("https://muse.ai/api/auth/check", headers={}, timeout=1)
            sdk.WebSocket().connect("wss://gw.example/", curl_options={CurlOpt.VERBOSE: 0})

    class Around(Wire):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            Around.made = self

    monkeypatch.setattr(muse_gateway, "_SDK_GATEWAY_CLASS", Handshake)
    monkeypatch.setattr(sdk, "Gateway", Handshake)
    gateway = MuseGateway(settings, account_proxy=EXIT_B)
    assert (await gateway.connect()).connected
    assert sent == [
        {CurlOpt.PROXY: EXIT_B, CurlOpt.NOPROXY: ""},
        {CurlOpt.VERBOSE: 0, CurlOpt.PROXY: EXIT_B, CurlOpt.NOPROXY: ""},
    ]
    await gateway.close()

    monkeypatch.setattr(muse_gateway, "_SDK_GATEWAY_CLASS", Around)
    monkeypatch.setattr(sdk, "Gateway", Around)
    status = await gateway.connect()
    assert not status.connected and "muse-cli" in status.last_error
    Around.made.close.assert_called_once()

    monkeypatch.setattr(sdk_proxy, "_INSTALLED", False)
    monkeypatch.setattr(sdk, "Gateway", factory := Mock())
    assert "muse-cli" in (await gateway.connect()).last_error
    factory.assert_not_called()


async def test_account_probe_follows_that_accounts_route(tmp_path, monkeypatch):
    seen = []

    async def reply(request, proxy):
        seen.append((request.url.host, proxy))
        return httpx.Response(200, json={"ip": "203.0.113.9"})

    _capture_http(monkeypatch, reply)
    manager = ProxyManager(isolated_settings(tmp_path, MUSE_PROXY=RULE))
    result = await manager.test_account(EXIT_B)
    assert result.ok and result.exit_ip == "203.0.113.9"
    assert sorted(seen) == [("api.ipify.org", EXIT_B), ("muse.ai", EXIT_B)]
    assert "exit-secret" not in result.model_dump_json()
    assert all(probe.proxy_masked == EXIT_B_MASKED for probe in result.results)
    seen.clear()
    assert (await manager.test_account("")).ok
    assert {proxy for _, proxy in seen} == {RULE}
    blocked = await ProxyManager(isolated_settings(tmp_path, PROXY_ONLY=True)).test_account("")
    assert not blocked.ok and "仅走代理" in blocked.results[0].detail


def test_console_sets_tests_and_clears_an_exit_without_showing_its_password(tmp_path, monkeypatch):
    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test"))
    typed = TYPED_B
    with TestClient(app) as client:
        assert client.post("/api/accounts/default/proxy", json={"proxy": typed}).status_code == 401
        assert client.post("/api/account-proxy/test", json={"proxy": typed}).status_code == 401
        client.headers.update(HEADERS)
        for bad in ("http://exit.example:8080", "exit.example", 5, None):
            body = {"cookie": "demo-user-b", "proxy": bad}
            assert client.post("/api/accounts", json=body).status_code == 400
            assert client.post("/api/accounts/default/proxy", json={"proxy": bad}).status_code == 400
        assert client.post("/api/accounts/missing/proxy", json={"proxy": typed}).status_code == 404
        added = client.post("/api/accounts", json={"cookie": "demo-user-b", "proxy": typed})
        assert added.status_code == 200 and "exit-secret" not in added.text
        key = added.json()["id"]
        service, row = added.json()["accounts"]
        assert service["proxy"] == "" and not service["proxy_has_auth"]
        assert row["proxy"] == SHOWN_B and row["proxy_has_auth"] and not row["proxy_error"]

        probe = AsyncMock(
            return_value=ProxyTestResponse(ok=True, proxy_only=False, exit_ip="203.0.113.9", results=[])
        )
        monkeypatch.setattr(ProxyManager, "test_account", probe)
        tested = client.post("/api/account-proxy/test", json={"id": key, "proxy": SHOWN_B})
        assert tested.json()["exit_ip"] == "203.0.113.9" and probe.await_args.args == (EXIT_B,)
        client.post("/api/account-proxy/test", json={"id": None, "proxy": "new.example:1080"})
        assert probe.await_args.args == ("socks5h://new.example:1080",)
        assert client.post("/api/account-proxy/test", json={"id": 7, "proxy": ""}).status_code == 400
        assert (
            client.post("/api/account-proxy/test", json={"id": "missing", "proxy": ""}).status_code
            == 404
        )

        # Saving the masked value again keeps the password; a new host replaces it.
        path = f"/api/accounts/{key}/proxy"
        kept = client.post(path, json={"proxy": SHOWN_B}).json()["accounts"][1]
        assert kept["proxy"] == SHOWN_B and kept["proxy_has_auth"]
        client.post("/api/account-proxy/test", json={"id": key, "proxy": SHOWN_B})
        assert probe.await_args.args == (EXIT_B,)
        edited = client.post(path, json={"proxy": "moved.example:1080:user:***"})
        assert edited.status_code == 400 and "重新填写" in edited.text
        moved = client.post(path, json={"proxy": "exit-c.example:1080"})
        assert moved.json()["accounts"][1]["proxy"] == "exit-c.example:1080"
        cleared = client.post(path, json={"proxy": ""}).json()["accounts"][1]
        assert cleared["proxy"] == "" and not cleared["proxy_has_auth"]
        primary = client.post("/api/accounts/default/proxy", json={"proxy": typed})
        assert primary.json()["accounts"][0]["proxy"] == SHOWN_B
        assert "exit-secret" not in primary.text + client.get("/api/activities").text


def _connect(routes):
    def connect(cookies, vm_id=None):
        wire = Wire()
        wire.vm_id = "vm-a" if "service-a" in cookies else "vm-b"
        routes.append((wire.vm_id, routed_proxy()))
        wire.responses.update(
            {
                "identity": {"email": wire.vm_id + "@example.org"},
                "egress.approvals": {"pending_approvals": []},
            }
        )
        return wire

    return connect


def _real_settings(tmp_path):
    return isolated_settings(
        tmp_path,
        ADMIN_TOKEN="local-test",
        MUSE_CONNECT_MOCK=False,
        MUSE_PROXY=RULE,
        MUSE_WATCH_INTERVAL_SEC=60,
    )


def test_every_account_signs_in_and_comes_back_only_through_its_own_exit(tmp_path, monkeypatch):
    routes: list[tuple[str, str | None]] = []
    monkeypatch.setattr(sdk, "Gateway", _connect(routes))
    quota = AsyncMock(return_value=decode_quota({"usage": {"percent_used": 10}}))
    monkeypatch.setattr("muse_connect.web.accounts.fetch_quota", quota)

    def seen(vm):
        return [proxy for name, proxy in routes if name == vm]

    with TestClient(build_runtime(_real_settings(tmp_path)), headers=HEADERS) as client:
        assert client.post("/api/cookie", json={"cookie": "service-a"}).status_code == 200
        added = client.post("/api/accounts", json={"cookie": "secondary-b", "proxy": TYPED_B})
        assert added.status_code == 200, added.text
        key = added.json()["id"]
        # Not even the first sign-in of the new account used the shared Muse rule.
        assert seen("vm-b") and set(seen("vm-b")) == {EXIT_B}
        assert set(seen("vm-a")) == {RULE}
        assert client.post(f"/api/accounts/{key}/quota").status_code == 200
        assert quota.await_args.args[2] == EXIT_B
        assert client.post("/api/accounts/default/quota").status_code == 200
        assert quota.await_args.args[2] == ""

        service_logins = len(seen("vm-a"))
        moved = client.post(f"/api/accounts/{key}/proxy", json={"proxy": "exit-c.example:1080"})
        assert moved.json()["accounts"][1]["connected"] and routes[-1] == ("vm-b", EXIT_C)
        assert len(seen("vm-a")) == service_logins  # the other account was left alone
        renewed = client.post(f"/api/accounts/{key}/login", json={"cookie": "secondary-b"})
        assert renewed.status_code == 200 and routes[-1] == ("vm-b", EXIT_C)

        own = client.post("/api/accounts/default/proxy", json={"proxy": "exit-a.example:1080"})
        assert own.json()["accounts"][0]["connected"] and routes[-1] == ("vm-a", EXIT_A)
        logins = len(seen("vm-b"))
        assert client.put("/api/proxy", json={"enabled": True, "default_proxy": RULE}).is_success
        assert len(seen("vm-b")) == logins and routes[-1] == ("vm-a", EXIT_A)
        assert client.post(f"/api/accounts/{key}/yolo", json={"enabled": True}).is_success

    routes.clear()
    with TestClient(build_runtime(_real_settings(tmp_path)), headers=HEADERS) as client:
        # After a restart the very first handshake of each login is already on its exit.
        assert routes[0] == ("vm-a", EXIT_A)
        account = {**HEADERS, "X-Muse-Account": key}
        assert client.get("/api/status", headers=account).json()["gateway"]["vm_id"] == "vm-b"
        assert set(routes) == {("vm-a", EXIT_A), ("vm-b", EXIT_C)}

    routes.clear()
    assert asyncio.run(main._check_gateway(_real_settings(tmp_path))).authenticated
    assert routes == [("vm-a", EXIT_A)]  # the CLI signs the service login in the same way
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert b"exit-secret" not in file.read_bytes(), file.name


async def test_service_exit_that_cannot_be_read_keeps_the_service_login_offline(
    tmp_path, monkeypatch
):
    settings = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, MUSE_COOKIE="s", MUSE_PROXY=RULE)
    monkeypatch.setattr(sdk, "Gateway", factory := Mock(return_value=Wire()))
    gateway = MuseGateway(settings)
    async with _open_store(settings) as store:
        await store.set_kv(_KEY, '{"default": {"proxy": "gAAAA-not-readable"}}')
        await apply_service_exit(gateway, settings, store)
        status = await gateway.connect()
        assert not status.connected and "无法读取此账号的代理" in status.last_error
        factory.assert_not_called()
        await store.set_kv(_KEY, '{"default": {}}')
        await apply_service_exit(gateway, settings, store)
        assert (await gateway.connect()).connected
    await gateway.close()
