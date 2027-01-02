"""Browser sign-in lifecycle; use synthetic identities, never installed browser profiles."""

from __future__ import annotations

import asyncio
import json
import time
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
import websockets
from fastapi import HTTPException, WebSocketDisconnect
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect.main import build_runtime
from muse_connect.web import browser_login, login_display, login_window
from muse_connect.web.cdp_display import SCREEN_HEIGHT, SCREEN_WIDTH, CdpDisplay
from muse_connect.web.login_display import parse_vnc_address, resolve_remote_targets
from muse_connect.web.login_window import LoginWindow, login_proxy
from tests.test_accounts import HEADERS, select
from tests.test_muse import Wire
from tests.test_router import isolated_settings

ROOT = "/api/browser-login"
LOCAL = "http://localhost"
ADMIN = {**HEADERS, "Origin": LOCAL}


def start(client, target=None, *, automatic=False):
    reply = client.post(ROOT + "/start", json={"target": target, "automatic": automatic})
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    return {"X-Muse-Login": reply.json()["ticket"]}


def wait_for(client, ticket, phase):
    for _ in range(140):
        response = client.post(ROOT + "/status", headers=ticket)
        assert response.status_code == 200
        assert "private" not in response.text
        data = response.json()
        if data["phase"] == phase:
            return data
        assert data["phase"] not in ("failed", "cancelled"), data
        time.sleep(0.012)
    pytest.fail(f"Last state: {data}")


def preview(client, ticket, phase="ready"):
    wait_for(client, ticket, "waiting")
    result = client.post(ROOT + "/verify", headers=ticket)
    assert result.status_code == 200
    return wait_for(client, ticket, phase)


def confirm(client, ticket):
    result = client.post(ROOT + "/confirm", headers=ticket, json={"label": "工作"})
    assert "private" not in result.text and "hatch_sess" not in result.text
    return result


def test_mock_flow_requires_same_origin_admin_and_single_use_ticket(tmp_path):
    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test"))
    with TestClient(app, base_url=LOCAL) as client:
        assert client.get(ROOT).status_code == 401
        assert client.post(ROOT + "/start", json={"target": None}).status_code == 401
        client.headers.update(ADMIN)
        assert (
            client.post(
                ROOT + "/start",
                headers={"Origin": "https://elsewhere.example"},
                json={"target": None},
            ).status_code
            == 403
        )
        assert client.post(ROOT + "/start", json={}).status_code == 400
        assert client.post(ROOT + "/start", json={"target": "removed"}).status_code == 404
        ticket = start(client)
        assert client.post(ROOT + "/start", json={"target": None}).status_code == 409
        assert client.post(ROOT + "/status").status_code == 404
        assert client.post(ROOT + "/cancel", headers={"X-Muse-Login": "wrong"}).status_code == 404
        assert confirm(client, ticket).status_code == 409
        identity = preview(client, ticket)
        assert len(client.get("/api/accounts").json()["accounts"]) == 1
        saved = confirm(client, ticket).json()
        assert saved["accounts"][-1]["vm_id"] == identity["vm_id"]
        assert confirm(client, ticket).status_code in (404, 409)
        assert (
            client.post(
                "/api/chats", headers=select(saved["id"]), json={"title": "新对话"}
            ).status_code
            == 200
        )
        assert "新对话" not in client.get("/api/chats").text
        ticket = start(client, saved["id"])
        assert preview(client, ticket)["identity"] == identity["identity"]
        assert confirm(client, ticket).json()["id"] == saved["id"]
        assert "新对话" in client.get("/api/chats", headers=select(saved["id"])).text
        ticket = start(client, "default")
        assert preview(client, ticket)["vm_id"] == "vm-mock-01"
        assert confirm(client, ticket).json()["id"] == "default"


class FakeWindow:
    login = "hatch_sess=private-a"
    opened = 0
    closed = 0
    blocked = None
    instances = []
    cdp_ws_url = "ws://127.0.0.1:9222/devtools/browser/fixture"
    cdp_is_browser_target = True

    def __init__(self, mode, proxy):
        self.mode = mode
        self.proxy = proxy
        type(self).instances.append(self)

    def open(self):
        type(self).opened += 1

    def is_open(self):
        return True

    def authorize(self):
        if self.blocked:
            self.blocked.wait(3)
        if self.login == "crash":
            raise RuntimeError("private-browser-url")
        return self.login

    def close(self):
        type(self).closed += 1


@pytest.fixture
def browser(tmp_path, monkeypatch, request):
    cfg = isolated_settings(
        tmp_path, ADMIN_TOKEN="local-test", MUSE_CONNECT_MOCK=False, MUSE_WATCH_INTERVAL_SEC=60
    )
    FakeWindow.instances.clear()

    def connect(cookies, vm_id=None):
        if "invalid" in cookies:
            raise sdk.AuthError("auth/check -> 401 private")
        wire = Wire()
        wire.vm_id = connect.override or ("vm-a" if "private-a" in cookies else "vm-b")
        wire.responses.update(
            {
                "identity": {"email": wire.vm_id + "@example.org"},
                "egress.approvals": {"pending_approvals": []},
            }
        )
        return wire

    connect.override = ""
    monkeypatch.setattr(sdk, "Gateway", connect)

    class Driver(FakeWindow):
        pass

    mode = getattr(request, "param", "chrome")
    if mode == "auto":
        monkeypatch.delenv("MUSE_BROWSER_LOGIN", raising=False)
        monkeypatch.setattr(login_window, "sys", Mock(platform="win32"))
        monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
        (tmp_path / "Google/Chrome/Application").mkdir(parents=True)
        (tmp_path / "Google/Chrome/Application/chrome.exe").touch()
    else:
        monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "CHECK_INTERVAL", 0.02)
    monkeypatch.setattr(browser_login, "has_gui_display", lambda: True)
    monkeypatch.setattr(browser_login, "LoginWindow", Driver)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: True)
    app = build_runtime(cfg)
    with TestClient(app, base_url=LOCAL, headers=ADMIN, client=("127.0.0.1", 9000)) as client:
        yield cfg, client, Driver, connect
    assert Driver.opened == Driver.closed


def test_isolated_browser_cancel_invalid_login_and_cross_identity_do_not_overwrite(browser):
    cfg, client, driver, connect = browser
    assert client.get(ROOT).json()["mode"] == "chrome"
    ticket = start(client, "default")
    assert preview(client, ticket)["identity"] == "vm-a@example.org"
    assert not cfg.cookies_file.exists()
    assert client.post(ROOT + "/cancel", headers=ticket).status_code == 200
    assert not cfg.cookies_file.exists()
    ticket = start(client, "default")
    preview(client, ticket)
    assert confirm(client, ticket).status_code == 200
    previous = cfg.cookies_file.read_bytes()
    for value in ("hatch_sess=private-b", "hatch_sess=invalid", "crash"):
        driver.login = value
        ticket = start(client, "default")
        assert preview(client, ticket, "failed")["error"]
        assert cfg.cookies_file.read_bytes() == previous
        assert client.get("/api/status").json()["gateway"]["vm_id"] == "vm-a"
    driver.login = "hatch_sess=private-a"
    assert "已添加" in preview(client, start(client), "failed")["error"]
    driver.login = "hatch_sess=private-b"
    ticket = start(client)
    assert preview(client, ticket)["vm_id"] == "vm-b"
    connect.override = "vm-new"
    assert confirm(client, ticket).status_code == 409
    assert len(client.get("/api/accounts").json()["accounts"]) == 1
    connect.override = ""
    ticket = start(client)
    preview(client, ticket)
    key = confirm(client, ticket).json()["id"]
    driver.login = "hatch_sess=private-a"
    assert "身份" in preview(client, start(client, key), "failed")["error"]
    assert client.get("/api/status", headers=select(key)).json()["gateway"]["vm_id"] == "vm-b"
    for url in ("/api/accounts", "/api/activities", "/api/activities/export"):
        reply = client.get(url)
        assert "private" not in reply.text and ticket["X-Muse-Login"] not in reply.text


@pytest.mark.parametrize("browser", ["auto"], indirect=True)
def test_default_desktop_detects_login_and_requires_confirmation(browser):
    cfg, client, driver, _ = browser
    assert client.get(ROOT).json() == {"mode": "chrome", "error": ""}
    driver.login = None
    ticket = start(client, "default", automatic=True)
    wait_for(client, ticket, "waiting")
    assert confirm(client, ticket).status_code == 409
    driver.login = "hatch_sess=private-a"
    assert wait_for(client, ticket, "ready")["vm_id"] == "vm-a"
    assert driver.closed == 1 and not cfg.cookies_file.exists()
    assert confirm(client, ticket).is_success
    driver.login = "hatch_sess=private-b"
    ticket = start(client, automatic=True)
    assert wait_for(client, ticket, "ready")["vm_id"] == "vm-b"
    assert len(client.get("/api/accounts").json()["accounts"]) == 1
    saved = confirm(client, ticket).json()
    assert saved["accounts"][1]["vm_id"] == "vm-b"
    ticket = start(client, saved["id"], automatic=True)
    wait_for(client, ticket, "ready")
    assert confirm(client, ticket).json()["id"] == saved["id"]
    assert len(client.get("/api/accounts").json()["accounts"]) == 2


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_embedded_screen_only_follows_its_login_and_closes_on_success(browser, monkeypatch):
    cfg, client, driver, _ = browser
    driver.login = None
    path = ROOT + "/screen"
    address = "ws://localhost" + path
    calls = []

    async def connect(host, port):
        calls.append((host, port))
        reader = asyncio.StreamReader()
        reader.feed_data(b"synthetic display")
        writer = Mock()
        writer.write.side_effect = reader.feed_data
        writer.wait_closed = writer.drain = AsyncMock()
        return reader, writer

    monkeypatch.setattr(login_display, "open_connection", connect)
    assert client.get(ROOT).json()["mode"] == "embedded"
    assert client.get(ROOT, headers={"Host": "remote.example"}).json()["mode"] == "off"
    assert client.get("https://remote.example" + ROOT).json()["mode"] == "embedded"
    ticket = start(client, automatic=True)
    wait_for(client, ticket, "waiting")
    assert client.post(path).status_code == 404
    assert client.post(path, headers={**ticket, "Authorization": "Bearer bad"}).status_code == 401
    assert (
        client.post(
            "https://remote.example" + path, headers={**ticket, "Origin": "https://remote.example"}
        ).status_code
        == 404
    )
    response = client.post(path, headers=ticket)
    assert response.headers["cache-control"] == "no-store"
    grant = response.json()["grant"]
    assert grant != ticket["X-Muse-Login"]
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(address, headers={"Origin": "https://other.example"}),
    ):
        pytest.fail("foreign viewer accepted")
    with client.websocket_connect(address) as ws:
        ws.send_text(ticket["X-Muse-Login"])
        assert ws.receive()["code"] == 1008
    assert not calls
    with client.websocket_connect(address) as ws:
        ws.send_text(grant)
        assert ws.receive_bytes() == b"synthetic display"
        assert client.post(path, headers=ticket).status_code == 409
        with client.websocket_connect(address) as second:
            second.send_text(grant)
            assert second.receive()["code"] == 1008
        ws.send_bytes(b"test")
        assert ws.receive_bytes() == b"test"
        driver.login = "hatch_sess=private-a"
        wait_for(client, ticket, "ready")
        assert ws.receive()["code"] == 1000
    assert calls == [("muse-browser", 5900)]
    assert client.post(path, headers=ticket).status_code == 409
    assert client.post(ROOT + "/cancel", headers=ticket).is_success
    assert not cfg.cookies_file.exists()
    assert len(client.get("/api/accounts").json()["accounts"]) == 1


def test_display_grant_expires_and_is_revoked_on_cancel(monkeypatch):
    display = login_display.LoginDisplay()
    now = 100
    monkeypatch.setattr(login_display, "monotonic", lambda: now)
    grant = display.issue()
    now += 11
    assert not display._claim(grant)
    fresh = display.issue()
    display.stop()
    assert not display._claim(fresh)


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_cancel_embedded_login_invalidates_viewer_and_pending_grant(browser):
    cfg, client, driver, _ = browser
    driver.login = None
    ticket = start(client, "default", automatic=True)
    wait_for(client, ticket, "waiting")
    path = ROOT + "/screen"
    assert client.post(path, headers=ticket).is_success
    assert client.post(ROOT + "/cancel", headers=ticket).is_success
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("ws://localhost" + path):
        pytest.fail("cancelled login is still accessible")
    assert client.post(path, headers=ticket).status_code == 409
    assert not cfg.cookies_file.exists()


def test_missing_session_retry_and_timeout_clear_browser(browser, monkeypatch):
    cfg, client, driver, _ = browser
    now = 100
    monkeypatch.setattr(browser_login, "monotonic", lambda: now)
    driver.login = None
    ticket = start(client)
    assert preview(client, ticket, "waiting")["error"]
    driver.login = "hatch_sess=private-a"
    preview(client, ticket)
    now += browser_login.LOGIN_SECONDS + 1
    assert confirm(client, ticket).status_code == 410
    assert not cfg.cookies_file.exists()
    assert len(client.get("/api/accounts").json()["accounts"]) == 1


def test_cancel_during_verification_never_binds(browser):
    cfg, client, driver, _ = browser
    driver.blocked = Event()
    ticket = start(client, "default")
    wait_for(client, ticket, "waiting")
    assert client.post(ROOT + "/verify", headers=ticket).status_code == 200
    try:
        assert client.post(ROOT + "/cancel", headers=ticket).status_code == 200
    finally:
        driver.blocked.set()
    assert confirm(client, ticket).status_code == 409
    assert not cfg.cookies_file.exists()


def test_forwarded_proto_and_localhost_host_do_not_trust_public_client(browser):
    _, client, _, _ = browser
    spoofed = {
        "Host": "localhost",
        "Origin": "https://localhost",
        "X-Forwarded-Proto": "https",
    }
    remote = TestClient(
        client.app,
        base_url="http://localhost",
        headers=ADMIN,
        client=("203.0.113.9", 50001),
    )
    try:
        assert remote.get(ROOT, headers=spoofed).json()["mode"] == "off"
        assert (
            remote.post(
                ROOT + "/start",
                headers=spoofed,
                json={"target": None, "automatic": True},
            ).status_code
            in (403, 503)
        )
    finally:
        remote.close()


def test_real_mode_rejects_remote_console_and_keeps_manual_login(browser):
    _, client, _, _ = browser
    remote = {"Host": "remote.example", "Origin": "http://remote.example"}
    assert client.get(ROOT, headers=remote).json()["mode"] == "off"
    assert client.post(ROOT + "/start", headers=remote, json={"target": None}).status_code == 503
    assert client.post("/api/accounts", json={"cookie": "private-b"}).status_code == 200


def test_idle_browser_expires_without_a_connected_tab(browser, monkeypatch):
    cfg, client, driver, _ = browser
    monkeypatch.setattr(browser_login, "LOGIN_SECONDS", 0.12)
    ticket = start(client, "default")
    for _ in range(100):
        if driver.closed:
            break
        time.sleep(0.01)
    assert driver.closed == 1
    assert client.post(ROOT + "/verify", headers=ticket).status_code == 410
    assert not cfg.cookies_file.exists()


def test_login_window_opens_on_the_accounts_exit_but_stays_off_one_with_a_password(
    browser, monkeypatch
):
    from muse_connect.muse.sdk_proxy import routed_proxy

    _, client, driver, connect = browser
    handshakes = []

    def routed(cookies, vm_id=None):
        handshakes.append(routed_proxy())
        return connect(cookies, vm_id)

    monkeypatch.setattr(sdk, "Gateway", routed)
    assert (
        client.post(
            ROOT + "/start", json={"target": None, "proxy": "http://exit.example:8080"}
        ).status_code
        == 400
    )
    assert client.post(ROOT + "/start", json={"target": None, "proxy": 5}).status_code == 400
    assert driver.opened == 0

    driver.login = "hatch_sess=private-b"
    opened = client.post(ROOT + "/start", json={"target": None, "proxy": "exit.example:1080"})
    ticket = {"X-Muse-Login": opened.json()["ticket"]}
    assert preview(client, ticket)["vm_id"] == "vm-b"
    # Chrome resolves names at a socks5:// proxy; curl needs socks5h:// for the same.
    assert driver.instances[-1].proxy == "socks5://exit.example:1080"
    saved = confirm(client, ticket).json()
    assert saved["accounts"][-1]["proxy"] == "exit.example:1080"
    assert handshakes and set(handshakes) == {"socks5h://exit.example:1080"}

    # A renewal uses the saved exit, whatever the request names.
    again = client.post(
        ROOT + "/start", json={"target": saved["id"], "proxy": "elsewhere.example:1"}
    )
    ticket = {"X-Muse-Login": again.json()["ticket"]}
    wait_for(client, ticket, "waiting")
    assert driver.instances[-1].proxy == "socks5://exit.example:1080"
    # The exit changes while the window is open: that sign-in is void.
    path = f"/api/accounts/{saved['id']}/proxy"
    assert client.post(path, json={"proxy": "moved.example:1080"}).is_success
    client.post(ROOT + "/verify", headers=ticket)
    assert "代理配置已变化" in wait_for_failure(client, ticket)
    assert set(handshakes) == {"socks5h://exit.example:1080", "socks5h://moved.example:1080"}

    # Chrome cannot sign in to a proxy. With a password on the exit the window stays off it
    # and follows the Muse rule, direct here; what follows the sign-in still uses the exit.
    secret = "moved.example:1080:user:private"
    assert client.post(path, json={"proxy": secret}).is_success
    handshakes.clear()
    again = client.post(ROOT + "/start", json={"target": saved["id"]})
    assert again.status_code == 200 and "private" not in again.text
    ticket = {"X-Muse-Login": again.json()["ticket"]}
    assert preview(client, ticket)["vm_id"] == "vm-b"
    assert driver.instances[-1].proxy is None
    assert confirm(client, ticket).status_code == 200
    assert handshakes and set(handshakes) == {"socks5h://user:private@moved.example:1080"}
    # The same for an account that is being added.
    fresh = client.post(
        ROOT + "/start", json={"target": None, "proxy": "exit.example:1080:user:private"}
    )
    ticket = {"X-Muse-Login": fresh.json()["ticket"]}
    wait_for(client, ticket, "waiting")
    assert driver.instances[-1].proxy is None
    assert client.post(ROOT + "/cancel", headers=ticket).status_code == 200


def wait_for_failure(client, ticket):
    for _ in range(140):
        data = client.post(ROOT + "/status", headers=ticket).json()
        if data["phase"] == "failed":
            return data["error"]
        time.sleep(0.012)
    pytest.fail(f"Last state: {data}")


def test_proxy_only_and_credentialed_proxies_do_not_fall_back_to_direct(tmp_path):
    from muse_connect.proxy import ProxyManager

    for proxy in ("", "http://user:private@localhost:8118"):
        settings = isolated_settings(
            tmp_path, MUSE_CONNECT_MOCK=False, PROXY_ONLY=True, MUSE_PROXY=proxy
        )
        with pytest.raises(HTTPException) as error:
            login_proxy(ProxyManager(settings))
        assert error.value.status_code == 409
        assert "private" not in error.value.detail


def test_login_window_follows_the_muse_rule_when_the_exit_has_a_password(tmp_path):
    from muse_connect.proxy import ProxyManager

    def window(exit_, **env):
        settings = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, **env)
        return login_proxy(ProxyManager(settings), exit_)

    secret = "socks5h://user:private@exit.example:1080"
    assert window("socks5h://exit.example:1080") == "socks5://exit.example:1080"
    assert window(secret) is None
    assert window(secret, MUSE_PROXY="http://localhost:8118") == "http://localhost:8118"
    # Neither the exit nor the Muse rule can carry the window: no silent direct connection.
    for env in ({"PROXY_ONLY": True}, {"MUSE_PROXY": "http://user:other@localhost:8118"}):
        with pytest.raises(HTTPException) as error:
            window(secret, **env)
        assert error.value.status_code == 409 and "手动导入" in error.value.detail
        assert "private" not in error.value.detail and "other" not in error.value.detail


@pytest.mark.parametrize(
    "mode,installed", [("off", True), ("docker", True), ("embedded", True), ("chrome", False)]
)
def test_unavailable_login_preserves_the_legacy_console(tmp_path, monkeypatch, mode, installed):
    cfg = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, ADMIN_TOKEN="")
    monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: installed)
    with TestClient(
        build_runtime(cfg), base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 7000)
    ) as client:
        assert client.get(ROOT).json()["mode"] == "off"
        assert client.post(ROOT + "/start", json={"target": None}).status_code == 503
        assert client.get("/api/accounts").status_code == 200


def test_desktop_driver_setup_uses_same_http_proxy_as_login(monkeypatch):
    from selenium import webdriver
    from selenium.webdriver.common.selenium_manager import SeleniumManager

    proxy = "http://127.0.0.1:8118"
    paths = Mock(return_value={"browser_path": "browser", "driver_path": "driver"})
    chrome = Mock()
    monkeypatch.setattr(login_window.shutil, "which", lambda _: None)
    monkeypatch.setattr(SeleniumManager, "binary_paths", paths)
    monkeypatch.setattr(webdriver, "Chrome", chrome)
    window = LoginWindow("chrome", proxy)
    window.open()
    args = paths.call_args.args[0]
    assert args[args.index("--proxy") + 1] == proxy
    assert f"--proxy-server={proxy}" in chrome.call_args.kwargs["options"].arguments
    chrome.return_value.get.assert_called_once_with("https://muse.ai/")
    window.close()
    with pytest.raises(HTTPException):
        LoginWindow("chrome", "socks5://127.0.0.1:1080").open()
    paths.assert_called_once()


def test_login_window_only_uses_dedicated_muse_site():
    window = LoginWindow("chrome", None)
    driver = window.driver = Mock()
    driver.current_url = "https://muse.ai.example/"
    assert window.authorize() is None
    driver.get_cookie.assert_not_called()
    driver.current_url = "https://muse.ai/"
    driver.get_cookie.return_value = {"domain": ".muse.ai", "value": "synthetic"}
    assert window.authorize() == "hatch_sess=synthetic"
    driver.get_cookie.assert_called_once_with("hatch_sess")
    window.close()
    driver.quit.assert_called_once()


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_embedded_remote_login_allows_forwarded_https_and_opt_in_http(browser, monkeypatch):
    _, client, _, _ = browser
    remote_headers = {"Host": "remote.example"}
    assert client.get(ROOT, headers=remote_headers).json()["mode"] == "off"

    proxied_headers = {
        "Host": "remote.example",
        "X-Forwarded-Proto": "https",
        "Origin": "https://remote.example",
    }
    assert client.get(ROOT, headers=proxied_headers).json()["mode"] == "embedded"
    started = client.post(
        ROOT + "/start", headers=proxied_headers, json={"target": None, "automatic": True}
    )
    assert started.status_code == 200
    ticket = {"X-Muse-Login": started.json()["ticket"], **proxied_headers}
    assert client.post(ROOT + "/cancel", headers=ticket).status_code == 200

    monkeypatch.setenv("MUSE_BROWSER_ALLOW_REMOTE_HTTP", "true")
    http_headers = {"Host": "192.168.1.20:8080", "Origin": "http://192.168.1.20:8080"}
    assert client.get(ROOT, headers=http_headers).json()["mode"] == "embedded"
    started_http = client.post(
        ROOT + "/start", headers=http_headers, json={"target": None, "automatic": True}
    )
    assert started_http.status_code == 200
    ticket_http = {"X-Muse-Login": started_http.json()["ticket"], **http_headers}
    assert client.post(ROOT + "/cancel", headers=ticket_http).status_code == 200


def test_vnc_address_parsing_accepts_ipv4_domains_and_bracketed_ipv6():
    assert parse_vnc_address("192.168.1.20:5901") == ("192.168.1.20", 5901)
    assert parse_vnc_address("vnc.example.org") == ("vnc.example.org", 5900)
    assert parse_vnc_address("[::1]:5900") == ("::1", 5900)
    assert parse_vnc_address("[fd00::5]") == ("fd00::5", 5900)


@pytest.mark.parametrize(
    "address",
    [
        "",
        "http://vnc:5900",
        "vnc.example.org:0",
        "vnc.example.org:65536",
        "vnc:port",
        "::1:5900",
        "[::1]:x",
        "vnc/path",
        "vnc 5900",
        "user@vnc:5900",
        "vnc#frag",
        "[not-ipv6]:5900",
    ],
)
def test_vnc_address_parsing_rejects_unsafe_forms(address):
    with pytest.raises(ValueError):
        parse_vnc_address(address)


def test_remote_targets_derive_the_missing_endpoint_and_reject_bad_urls():
    assert resolve_remote_targets("", "") == ("http://muse-browser:4444", ("muse-browser", 5900))
    assert resolve_remote_targets("https://10.0.0.8:4444/", "") == (
        "https://10.0.0.8:4444",
        ("10.0.0.8", 5900),
    )
    assert resolve_remote_targets("", "vnc.example.org:5901") == (
        "http://vnc.example.org:4444",
        ("vnc.example.org", 5901),
    )
    assert resolve_remote_targets("", "[fd00::5]:5901") == (
        "http://[fd00::5]:4444",
        ("fd00::5", 5901),
    )
    assert resolve_remote_targets("http://gd:4444", "gd:5900") == (
        "http://gd:4444",
        ("gd", 5900),
    )
    for driver in ("ftp://gd:4444", "http://user:pw@gd:4444", "http://gd:0", "http://gd/#x"):
        with pytest.raises(ValueError):
            resolve_remote_targets(driver, "")


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_vnc_target_and_password_only_reach_the_screen_grant(browser, monkeypatch):
    cfg, client, driver, _ = browser
    monkeypatch.setenv("MUSE_BROWSER_DRIVER_URL", "http://10.0.0.9:4444")
    monkeypatch.setenv("MUSE_BROWSER_VNC_ADDR", "vnc.internal:5901")
    monkeypatch.setenv("MUSE_BROWSER_VNC_PASSWORD", "private-vnc")
    calls = []

    async def connect(host, port):
        calls.append((host, port))
        reader = asyncio.StreamReader()
        reader.feed_data(b"remote display")
        writer = Mock()
        writer.write.side_effect = reader.feed_data
        writer.wait_closed = writer.drain = AsyncMock()
        return reader, writer

    monkeypatch.setattr(login_display, "open_connection", connect)
    driver.login = None
    assert "private-vnc" not in client.get(ROOT).text
    ticket = start(client, automatic=True)
    wait_for(client, ticket, "waiting")
    assert driver.instances[-1].driver_url == "http://10.0.0.9:4444"
    assert "private-vnc" not in client.post(ROOT + "/status", headers=ticket).text
    response = client.post(ROOT + "/screen", headers=ticket)
    assert response.json()["transport"] == "vnc"
    assert response.json()["vnc_password"] == "private-vnc"
    assert "private-vnc" not in client.get(ROOT).text
    with client.websocket_connect("ws://localhost" + ROOT + "/screen") as ws:
        ws.send_text(response.json()["grant"])
        assert ws.receive_bytes() == b"remote display"
    assert calls == [("vnc.internal", 5901)]
    assert client.post(ROOT + "/cancel", headers=ticket).is_success


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_screen_grant_omits_an_unset_vnc_password(browser):
    _, client, driver, _ = browser
    driver.login = None
    ticket = start(client, automatic=True)
    wait_for(client, ticket, "waiting")
    response = client.post(ROOT + "/screen", headers=ticket)
    assert response.json() == {"grant": response.json()["grant"], "transport": "vnc"}
    assert "vnc_password" not in response.json()
    assert client.post(ROOT + "/cancel", headers=ticket).is_success


@pytest.mark.parametrize("browser", ["chrome"], indirect=True)
def test_runtime_browser_settings_override_env_without_restart(browser):
    _, client, _, _ = browser
    assert client.get(ROOT).json()["mode"] == "chrome"
    update = client.put(
        "/api/settings", json={"browser": {"login_mode": "cdp", "allow_remote_http": True}}
    )
    assert update.status_code == 200, update.text
    assert "browser" in update.json()["reloaded_sections"]
    assert client.get(ROOT).json()["mode"] == "embedded"
    remote = {"Host": "192.168.1.20:8080", "Origin": "http://192.168.1.20:8080"}
    assert client.get(ROOT, headers=remote).json()["mode"] == "embedded"
    assert client.post("/api/settings/reset", json={"section": "browser"}).is_success
    assert client.get(ROOT).json()["mode"] == "chrome"
    assert client.get(ROOT, headers=remote).json()["mode"] == "off"


@pytest.mark.parametrize("mode", ["auto", "chrome", "edge"])
def test_headless_linux_localhost_uses_builtin_cdp_screen(tmp_path, monkeypatch, mode):
    cfg = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, ADMIN_TOKEN="local-test", MUSE_WATCH_INTERVAL_SEC=60
    )
    monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "CHECK_INTERVAL", 0.02)
    monkeypatch.setattr(browser_login, "has_gui_display", lambda: False)
    monkeypatch.setattr(browser_login, "detect_local_browser", lambda: "chrome")
    monkeypatch.setattr(browser_login, "LoginWindow", FakeWindow)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: True)
    monkeypatch.setattr(FakeWindow, "login", None)
    FakeWindow.instances.clear()
    with TestClient(
        build_runtime(cfg), base_url=LOCAL, headers=ADMIN, client=("127.0.0.1", 9000)
    ) as client:
        assert client.get(ROOT).json()["mode"] == "embedded"
        ticket = start(client, automatic=True)
        wait_for(client, ticket, "waiting")
        assert FakeWindow.instances[-1].mode == f"cdp:{'chrome' if mode == 'auto' else mode}"
        assert client.post(ROOT + "/screen", headers=ticket).json()["transport"] == "cdp"
        assert client.post(ROOT + "/cancel", headers=ticket).is_success


@pytest.mark.parametrize("mode", ["auto", "chrome", "edge", "headless"])
def test_remote_browsers_fall_back_to_the_builtin_cdp_screen(tmp_path, monkeypatch, mode):
    cfg = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, ADMIN_TOKEN="local-test", MUSE_WATCH_INTERVAL_SEC=60
    )
    monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "CHECK_INTERVAL", 0.02)
    monkeypatch.setattr(browser_login, "LoginWindow", FakeWindow)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: True)
    monkeypatch.setattr(FakeWindow, "login", None)
    FakeWindow.instances.clear()
    remote = {"Host": "remote.example", "Origin": "http://remote.example"}
    with TestClient(
        build_runtime(cfg), base_url=LOCAL, headers=ADMIN, client=("127.0.0.1", 9000)
    ) as client:
        assert client.get(ROOT, headers=remote).json()["mode"] == "off"
        monkeypatch.setenv("MUSE_BROWSER_ALLOW_REMOTE_HTTP", "true")
        assert client.get(ROOT, headers=remote).json()["mode"] == "embedded"
        started = client.post(
            ROOT + "/start", headers=remote, json={"target": None, "automatic": True}
        )
        assert started.status_code == 200, started.text
        ticket = {"X-Muse-Login": started.json()["ticket"], **remote}
        wait_for(client, ticket, "waiting")
        assert FakeWindow.instances[-1].mode.startswith("cdp")
        assert client.post(ROOT + "/screen", headers=ticket).json()["transport"] == "cdp"
        assert client.post(ROOT + "/cancel", headers=ticket).is_success
    assert FakeWindow.opened == FakeWindow.closed


@pytest.mark.parametrize("browser", ["cdp"], indirect=True)
def test_cdp_mode_binds_loopback_target_and_streams_without_vnc(browser, monkeypatch):
    _, client, driver, _ = browser
    displays = []

    class Display:
        def __init__(self):
            self.targets = []
            self.stopped = False
            displays.append(self)

        def set_target(self, ws_url, is_browser_target=False):
            self.targets.append((ws_url, is_browser_target))

        def issue(self):
            return "cdp-grant"

        def stop(self):
            self.stopped = True

        async def connect(self, socket):
            await socket.accept()
            await socket.send_json(
                {"type": "frame", "data": "ZmFrZQ==", "width": SCREEN_WIDTH, "height": SCREEN_HEIGHT}
            )

    monkeypatch.setattr(browser_login, "CdpDisplay", Display)
    driver.login = None
    ticket = start(client, automatic=True)
    wait_for(client, ticket, "waiting")
    assert displays[0].targets == [(FakeWindow.cdp_ws_url, True)]
    response = client.post(ROOT + "/screen", headers=ticket)
    assert response.json() == {
        "grant": "cdp-grant",
        "transport": "cdp",
        "width": SCREEN_WIDTH,
        "height": SCREEN_HEIGHT,
    }
    with client.websocket_connect("ws://localhost" + ROOT + "/screen") as ws:
        ws.send_text("cdp-grant")
        assert ws.receive_json()["type"] == "frame"
    driver.login = "hatch_sess=private-a"
    wait_for(client, ticket, "ready")
    assert displays[0].stopped


def test_cdp_launch_arguments_and_loopback_debugger_discovery(monkeypatch):
    from selenium import webdriver
    from selenium.webdriver.common.selenium_manager import SeleniumManager

    paths = Mock(return_value={"browser_path": "browser", "driver_path": "driver"})
    chrome = Mock()
    chrome.return_value.capabilities = {
        "goog:chromeOptions": {"debuggerAddress": "127.0.0.1:9222"}
    }
    probes = []

    class Reply:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _limit=-1):
            return self.payload

    class Opener:
        def open(self, url, timeout=0):
            probes.append(url)
            return Reply(
                {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}
                if url.endswith("/json/version")
                else []
            )

    monkeypatch.setattr(login_window.shutil, "which", lambda _: None)
    monkeypatch.setattr(SeleniumManager, "binary_paths", paths)
    monkeypatch.setattr(webdriver, "Chrome", chrome)
    monkeypatch.setattr(login_window, "build_opener", lambda _: Opener())
    monkeypatch.setattr(login_window.sys, "platform", "win32")
    window = LoginWindow("cdp:chrome", None)
    window.open()
    arguments = chrome.call_args.kwargs["options"].arguments
    for argument in (
        "--headless=new",
        f"--window-size={SCREEN_WIDTH},{SCREEN_HEIGHT}",
        "--force-device-scale-factor=1",
        "--disable-gpu",
    ):
        assert argument in arguments
    assert window.cdp_ws_url == "ws://127.0.0.1:9222/devtools/browser/abc"
    assert window.cdp_is_browser_target is True
    assert probes == ["http://127.0.0.1:9222/json/version"]
    window.close()


def test_login_window_rejects_non_loopback_debugger_address(monkeypatch):
    from selenium import webdriver
    from selenium.webdriver.common.selenium_manager import SeleniumManager

    monkeypatch.setattr(login_window.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        SeleniumManager,
        "binary_paths",
        Mock(return_value={"browser_path": "browser", "driver_path": "driver"}),
    )
    chrome = Mock()
    chrome.return_value.capabilities = {"goog:chromeOptions": {"debuggerAddress": "10.0.0.5:9222"}}
    monkeypatch.setattr(webdriver, "Chrome", chrome)
    monkeypatch.setattr(login_window.sys, "platform", "linux")
    window = LoginWindow("cdp:chrome", None)
    with pytest.raises(HTTPException):
        window.open()
    window.close()


class NoSuchWindowException(Exception):
    pass


class PopupDriver:
    def __init__(self):
        self.reads = 0
        self.switched = []
        self.window_handles = ["main"]
        self.switch_to = Mock(window=self.switched.append)

    @property
    def current_url(self):
        self.reads += 1
        if self.reads == 1:
            raise NoSuchWindowException("popup closed")
        return "https://muse.ai/"

    def get_cookie(self, name):
        return {"domain": ".muse.ai", "value": "synthetic"}


def test_authorize_recovers_after_an_oauth_popup_closes():
    window = LoginWindow("chrome", None)
    driver = window.driver = PopupDriver()
    assert window.authorize() == "hatch_sess=synthetic"
    assert driver.switched == ["main"]


class FakeViewer:
    def __init__(self):
        self.frames = []
        self.codes = []
        self.inbox = asyncio.Queue()

    async def accept(self):
        return None

    async def receive(self):
        return await self.inbox.get()

    async def send_json(self, message):
        self.frames.append(message)

    async def close(self, code=1000):
        self.codes.append(code)


class LoopbackCdp:
    """Minimal CDP server used to exercise CdpDisplay without a real browser."""

    def __init__(self, *, browser: bool):
        self.browser = browser
        self.calls = []
        self.socket = None
        self.sessions = iter(("S-main", "S-popup", "S-main2"))
        self.targets = [{"targetId": "MAIN", "type": "page", "url": "https://muse.ai/"}]

    async def handler(self, connection):
        self.socket = connection
        async for raw in connection:
            message = json.loads(raw)
            method = message.get("method")
            self.calls.append((method, message.get("params"), message.get("sessionId")))
            result = {}
            if method == "Target.getTargets":
                result = {"targetInfos": list(self.targets)}
            elif method == "Target.attachToTarget":
                result = {"sessionId": next(self.sessions)}
            elif method == "Page.getNavigationHistory":
                result = {"currentIndex": 2, "entries": [{"id": 11}, {"id": 22}, {"id": 33}]}
            if "id" in message:
                await connection.send(json.dumps({"id": message["id"], "result": result}))

    async def push(self, payload):
        await self.socket.send(json.dumps(payload))

    def methods(self, name):
        return [call for call in self.calls if call[0] == name]


async def until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    pytest.fail("condition not reached")


async def test_cdp_display_streams_acknowledges_and_forwards_page_input():
    server = LoopbackCdp(browser=False)
    async with websockets.serve(server.handler, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        display = CdpDisplay()
        display.set_target(f"ws://127.0.0.1:{port}/devtools/page/MAIN")
        viewer = FakeViewer()
        viewer.inbox.put_nowait({"text": display.issue()})
        task = asyncio.create_task(display.connect(viewer))
        await until(lambda: server.methods("Page.startScreencast"))
        cast = server.methods("Page.startScreencast")[0]
        assert cast[2] is None
        assert cast[1] == {
            "format": "jpeg",
            "quality": 72,
            "maxWidth": SCREEN_WIDTH,
            "maxHeight": SCREEN_HEIGHT,
            "everyNthFrame": 1,
        }
        assert server.methods("Emulation.setDeviceMetricsOverride")[0][1] == {
            "width": SCREEN_WIDTH,
            "height": SCREEN_HEIGHT,
            "deviceScaleFactor": 1,
            "mobile": False,
        }

        await server.push(
            {"method": "Page.screencastFrame", "params": {"data": "ZnJhbWU=", "sessionId": 7}}
        )
        await until(lambda: viewer.frames)
        assert viewer.frames[0] == {
            "type": "frame",
            "data": "ZnJhbWU=",
            "width": SCREEN_WIDTH,
            "height": SCREEN_HEIGHT,
        }
        await until(lambda: server.methods("Page.screencastFrameAck"))
        assert server.methods("Page.screencastFrameAck")[0][1] == {"sessionId": 7}

        viewer.inbox.put_nowait(
            {
                "text": json.dumps(
                    {"type": "mouse", "action": "move", "x": 4096, "y": -5, "modifiers": 99}
                )
            }
        )
        await until(lambda: server.methods("Input.dispatchMouseEvent"))
        mouse = server.methods("Input.dispatchMouseEvent")[0]
        assert mouse[1] == {
            "type": "mouseMoved",
            "x": SCREEN_WIDTH,
            "y": 0,
            "modifiers": 15,
            "button": "none",
            "clickCount": 1,
        }

        viewer.inbox.put_nowait(
            {"text": json.dumps({"type": "key", "action": "down", "key": "Enter", "code": "Enter"})}
        )
        await until(lambda: server.methods("Input.dispatchKeyEvent"))
        key = server.methods("Input.dispatchKeyEvent")[0][1]
        assert key["text"] == "\r" and key["unmodifiedText"] == "\r"
        assert key["windowsVirtualKeyCode"] == 13 and key["type"] == "keyDown"

        viewer.inbox.put_nowait({"text": json.dumps({"type": "text", "text": "验证码 1234"})})
        await until(lambda: server.methods("Input.insertText"))
        assert server.methods("Input.insertText")[0][1] == {"text": "验证码 1234"}

        viewer.inbox.put_nowait({"text": json.dumps({"type": "nav", "action": "back"})})
        await until(lambda: server.methods("Page.navigateToHistoryEntry"))
        assert server.methods("Page.navigateToHistoryEntry")[0][1] == {"entryId": 22}

        viewer.inbox.put_nowait({"text": json.dumps({"type": "nav", "action": "reload"})})
        await until(lambda: server.methods("Page.reload"))

        display.stop()
        await asyncio.wait_for(task, 5)
        assert viewer.codes == [1000]
        assert server.methods("Page.stopScreencast")


@pytest.mark.parametrize("mode", ["cdp", "headless"])
def test_cdp_selection_launches_the_detected_browser(tmp_path, monkeypatch, mode):
    cfg = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, ADMIN_TOKEN="local-test", MUSE_WATCH_INTERVAL_SEC=60
    )
    monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: True)
    monkeypatch.setattr(browser_login, "LoginWindow", FakeWindow)
    monkeypatch.setattr(browser_login, "detect_local_browser", lambda: "edge")
    monkeypatch.setattr(FakeWindow, "login", None)
    with TestClient(
        build_runtime(cfg), base_url=LOCAL, headers=ADMIN, client=("127.0.0.1", 9000)
    ) as client:
        started = client.post(ROOT + "/start", json={"target": None, "automatic": True})
        assert started.status_code == 200, started.text
        ticket = {"X-Muse-Login": started.json()["ticket"]}
        wait_for(client, ticket, "waiting")
        assert FakeWindow.instances[-1].mode == "cdp:edge"
        assert client.post(ROOT + "/cancel", headers=ticket).is_success


def test_cdp_mode_resolves_the_installed_browser(monkeypatch):
    monkeypatch.setattr(login_window, "detect_local_browser", lambda: "edge")
    assert LoginWindow("cdp", None).browser == "edge"
    assert LoginWindow("cdp:chrome", None).browser == "chrome"
    assert LoginWindow("cdp:edge", None).browser == "edge"
    assert LoginWindow("edge", None).browser == "edge"
    assert LoginWindow("embed", None).browser == "chrome"


def test_detect_local_browser_platform_rules(monkeypatch):
    monkeypatch.setattr(login_window.sys, "platform", "linux")
    for commands, expected in (
        ({"microsoft-edge-stable"}, "edge"),
        ({"chromium"}, "chrome"),
        ({"google-chrome", "microsoft-edge"}, "chrome"),
        (set(), "chrome"),
    ):
        monkeypatch.setattr(
            login_window.shutil,
            "which",
            lambda name, commands=commands: f"/usr/bin/{name}" if name in commands else None,
        )
        assert login_window.detect_local_browser() == expected, commands

    monkeypatch.setattr(login_window.sys, "platform", "darwin")
    for chrome, edge, expected in ((False, True, "edge"), (True, True, "chrome"), (False, False, "chrome")):
        present = {
            "/Applications/Google Chrome.app": chrome,
            "/Applications/Microsoft Edge.app": edge,
        }

        class Finder:
            def __init__(self, value, table=present):
                self.value = value
                self.table = table

            def exists(self):
                return self.table[self.value]

        monkeypatch.setattr(login_window, "Path", Finder)
        assert login_window.detect_local_browser() == expected


@pytest.mark.parametrize(("euid", "sandbox"), [(None, False), (0, True), (1000, False)])
def test_linux_cdp_launch_always_disables_dev_shm_and_only_roots_sandbox(
    monkeypatch, euid, sandbox
):
    from selenium import webdriver
    from selenium.webdriver.common.selenium_manager import SeleniumManager

    if euid is None:
        monkeypatch.delattr(login_window.os, "geteuid", raising=False)
    else:
        monkeypatch.setattr(login_window.os, "geteuid", lambda: euid, raising=False)
    monkeypatch.setattr(login_window.sys, "platform", "linux")
    monkeypatch.setattr(login_window.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        SeleniumManager,
        "binary_paths",
        Mock(return_value={"browser_path": "browser", "driver_path": "driver"}),
    )
    monkeypatch.setattr(login_window.LoginWindow, "_discover_cdp", lambda self: ("", False))
    chrome = Mock()
    monkeypatch.setattr(webdriver, "Chrome", chrome)
    window = LoginWindow("cdp:chrome", None)
    window.open()
    arguments = chrome.call_args.kwargs["options"].arguments
    assert "--disable-dev-shm-usage" in arguments
    assert ("--no-sandbox" in arguments) is sandbox
    window.close()


def test_screen_upgrade_is_refused_after_login_is_disabled(tmp_path, monkeypatch):
    cfg = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, ADMIN_TOKEN="local-test", MUSE_WATCH_INTERVAL_SEC=60
    )
    monkeypatch.setenv("MUSE_BROWSER_LOGIN", "embedded")
    monkeypatch.setenv("MUSE_BROWSER_ALLOW_REMOTE_HTTP", "true")
    monkeypatch.setattr(browser_login, "find_spec", lambda _: True)
    monkeypatch.setattr(browser_login, "LoginWindow", FakeWindow)
    monkeypatch.setattr(FakeWindow, "login", None)
    remote = {"Host": "remote.example", "Origin": "http://remote.example"}
    with TestClient(
        build_runtime(cfg),
        base_url="http://remote.example",
        headers=ADMIN,
        client=("127.0.0.1", 9000),
    ) as client:
        started = client.post(
            ROOT + "/start", headers=remote, json={"target": None, "automatic": True}
        )
        assert started.status_code == 200, started.text
        ticket = {"X-Muse-Login": started.json()["ticket"], **remote}
        wait_for(client, ticket, "waiting")
        monkeypatch.setenv("MUSE_BROWSER_LOGIN", "off")
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(
                "ws://remote.example" + ROOT + "/screen", headers=remote
            ),
        ):
            pytest.fail("disabled login still upgrades the screen socket")
        monkeypatch.setenv("MUSE_BROWSER_LOGIN", "embedded")
        assert client.post(ROOT + "/cancel", headers=ticket).is_success


async def test_cdp_display_falls_back_when_a_popup_session_detaches():
    server = LoopbackCdp(browser=True)
    async with websockets.serve(server.handler, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        display = CdpDisplay()
        display.set_target(f"ws://127.0.0.1:{port}/devtools/browser/B1", True)
        viewer = FakeViewer()
        viewer.inbox.put_nowait({"text": display.issue()})
        task = asyncio.create_task(display.connect(viewer))
        await until(lambda: server.methods("Page.startScreencast"))
        assert server.methods("Page.startScreencast")[0][2] == "S-main"

        server.targets.append(
            {"targetId": "POP", "type": "page", "url": "https://accounts.google.com/"}
        )
        await server.push(
            {
                "method": "Target.targetCreated",
                "params": {
                    "targetInfo": {
                        "targetId": "POP",
                        "type": "page",
                        "url": "https://accounts.google.com/",
                    }
                },
            }
        )
        await until(lambda: any(call[2] == "S-popup" for call in server.methods("Page.startScreencast")))

        server.targets = [item for item in server.targets if item["targetId"] != "POP"]
        await server.push(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "S-popup"}}
        )
        await until(
            lambda: any(call[2] == "S-main2" for call in server.methods("Page.startScreencast"))
        )
        assert any(call[2] == "S-popup" for call in server.methods("Page.stopScreencast"))
        display.stop()
        await asyncio.wait_for(task, 5)
        assert viewer.codes == [1000]


def test_cdp_display_refuses_non_loopback_targets():
    for target in (
        "ws://10.0.0.5:9222/devtools/page/MAIN",
        "wss://127.0.0.1:9222/devtools/page/MAIN",
        "ws://user:pw@127.0.0.1:9222/devtools/page/MAIN",
        "ws://127.0.0.1:0/devtools/page/MAIN",
    ):
        with pytest.raises(HTTPException):
            CdpDisplay().set_target(target)


async def test_cdp_display_drops_oversized_and_malformed_viewer_payloads():
    server = LoopbackCdp(browser=False)
    async with websockets.serve(server.handler, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        display = CdpDisplay()
        display.set_target(f"ws://127.0.0.1:{port}/devtools/page/MAIN")
        viewer = FakeViewer()
        viewer.inbox.put_nowait({"text": display.issue()})
        task = asyncio.create_task(display.connect(viewer))
        await until(lambda: server.methods("Page.startScreencast"))
        viewer.inbox.put_nowait({"text": "not json"})
        viewer.inbox.put_nowait({"text": json.dumps({"type": "nav", "action": "https://evil.test"})})
        viewer.inbox.put_nowait({"text": json.dumps({"type": "text", "text": "ok"})})
        await until(lambda: server.methods("Input.insertText"))
        assert not server.methods("Page.navigateToHistoryEntry")
        viewer.inbox.put_nowait({"text": "x" * (17 * 1024)})
        await asyncio.wait_for(task, 5)
        assert 1009 in viewer.codes
        assert not server.methods("Page.navigateToHistoryEntry")


async def test_cdp_display_follows_popups_and_returns_to_the_muse_tab():
    server = LoopbackCdp(browser=True)
    async with websockets.serve(server.handler, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        display = CdpDisplay()
        display.set_target(f"ws://127.0.0.1:{port}/devtools/browser/B1", True)
        viewer = FakeViewer()
        viewer.inbox.put_nowait({"text": display.issue()})
        task = asyncio.create_task(display.connect(viewer))
        await until(lambda: server.methods("Page.startScreencast"))
        assert server.methods("Page.startScreencast")[0][2] == "S-main"
        assert server.methods("Target.setDiscoverTargets")[0][1] == {"discover": True}
        assert server.methods("Target.attachToTarget")[0][1] == {
            "targetId": "MAIN",
            "flatten": True,
        }

        server.targets.append(
            {"targetId": "POP", "type": "page", "url": "https://accounts.google.com/"}
        )
        await server.push(
            {
                "method": "Target.targetCreated",
                "params": {
                    "targetInfo": {
                        "targetId": "POP",
                        "type": "page",
                        "url": "https://accounts.google.com/",
                    }
                },
            }
        )
        await until(lambda: any(call[2] == "S-popup" for call in server.methods("Page.startScreencast")))
        assert any(call[2] == "S-main" for call in server.methods("Page.stopScreencast"))
        await server.push(
            {
                "method": "Page.screencastFrame",
                "sessionId": "S-popup",
                "params": {"data": "cG9wdXA=", "sessionId": 3},
            }
        )
        await until(lambda: viewer.frames and viewer.frames[-1]["data"] == "cG9wdXA=")
        await until(lambda: server.methods("Page.screencastFrameAck"))

        server.targets = [item for item in server.targets if item["targetId"] != "POP"]
        await server.push(
            {"method": "Target.targetDestroyed", "params": {"targetId": "POP"}}
        )
        await until(
            lambda: any(call[2] == "S-main2" for call in server.methods("Page.startScreencast"))
        )
        assert any(call[2] == "S-popup" for call in server.methods("Page.stopScreencast"))
        display.stop()
        await asyncio.wait_for(task, 5)
        assert viewer.codes == [1000]
