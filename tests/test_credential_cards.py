from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect.channels.base import ChannelRegistry
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    ChannelType,
    ChatScope,
    CredentialSubmitRequest,
    MuseCredentialCard,
)
from muse_connect.muse.base import MuseGatewayError
from muse_connect.muse.credentials import (
    build_credential_rpc,
    extract_approval_credential_selection,
    extract_credential_cards,
    format_credential_cards_for_im,
)
from muse_connect.muse.gateway import MuseGateway, _parse_approval
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.store import StateStore
from muse_connect.web.app import AppContext, create_app
from tests.test_router import FakeChannel, inbound, isolated_settings
from tests.test_web import StubWatcher


def _b64url_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class _FakeSDKGateway:
    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.vm_id = "vm-test-cred"
        self.calls: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = []
        self.responses = responses or {}

    def call_json(
        self,
        method: str,
        *,
        body: dict[str, Any] | None = None,
        path_params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append((method, body, path_params))
        handler = self.responses.get(method)
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler(body, path_params)
        return handler if handler is not None else {}

    def close(self) -> None:
        return None


def test_extract_credentials_vault_login_and_verification_code() -> None:
    page = quote("https://github.com/login", safe="")
    user_lbl = quote("Email or Username", safe="")
    pass_lbl = quote("Password", safe="")
    auth = quote("cap_tok_secret_123", safe="")
    login_event = {
        "seq": 10,
        "event_name": "delta.presentation",
        "payload": {
            "presentation_id": "pres-login-1",
            "host_message_id": "msg-parent-1",
            "kind": "internal_link_action_card",
            "data": {
                "title": "Sign in to GitHub",
                "subtitle": "github.com",
                "type": "credentials_vault",
                "data": {
                    "url": (
                        f"https://muse.ai/connect/browser-credentials"
                        f"#page_url={page}&username_label={user_lbl}"
                        f"&password_label={pass_lbl}&capture_authorization={auth}"
                    ),
                    "capture": "sign_in",
                },
            },
            "state": {"version": 2, "data": {}},
        },
    }

    cards = extract_credential_cards(login_event)
    assert len(cards) == 1
    card = cards[0]
    assert card.card_id == "pres-login-1"
    assert card.kind == "browser_credentials"
    assert card.capture_mode == "sign_in"
    assert card.page_url == "https://github.com/login"
    assert card.origin == "https://github.com"
    assert card.username_label == "Email or Username"
    assert card.password_label == "Password"
    assert card.capture_authorization == "cap_tok_secret_123"
    assert card.state_version == 2
    assert card.persist_state is True
    assert card.completed is False
    assert "cap_tok_secret_123" not in repr(card)

    otp_event = {
        "seq": 11,
        "event_name": "delta.presentation",
        "payload": {
            "presentation_id": "pres-otp-1",
            "kind": "internal_link_action_card",
            "data": {
                "title": "Enter 2FA code",
                "type": "credentials_vault",
                "data": {
                    "url": (
                        f"https://muse.ai/connect/browser-credentials"
                        f"#page_url={page}&verification_code_label={quote('6-digit code', safe='')}"
                    ),
                    "capture": "verification_code",
                },
            },
            "state": {"version": 1, "data": {"credential_capture_completed": True}},
        },
    }
    otp_cards = extract_credential_cards(otp_event)
    assert len(otp_cards) == 1
    assert otp_cards[0].kind == "verification_code"
    assert otp_cards[0].verification_code_label == "6-digit code"
    assert otp_cards[0].save_supported is False
    assert otp_cards[0].completed is True


def test_extract_create_password_and_connector_cards() -> None:
    replaces_id = str(uuid4())
    signup_event = {
        "seq": 12,
        "event_name": "delta.presentation",
        "payload": {
            "presentation_id": "pres-signup-1",
            "kind": "internal_link_action_card",
            "data": {
                "title": "Create account",
                "type": "credentials_vault",
                "data": {
                    "page_url": "https://example.com/register",
                    "capture": "create_password",
                    "create_account_available": True,
                    "account_hint": "alice@example.com",
                    "replaces_credential_id": replaces_id,
                    "password_rules": {
                        "recipe": "alphanumericspecial",
                        "min_length": 16,
                        "max_length": 64,
                    },
                },
            },
        },
    }
    signup_cards = extract_credential_cards(signup_event)
    assert len(signup_cards) == 1
    assert signup_cards[0].capture_mode == "create_password"
    assert signup_cards[0].account_hint == "alice@example.com"
    assert signup_cards[0].replaces_credential_id == replaces_id
    assert signup_cards[0].password_rules is not None
    assert signup_cards[0].password_rules.min_length == 16

    v2_spec = _b64url_json(
        {
            "version": 2,
            "connector": {
                "name": "custom.acme_api",
                "mode": "api_key",
                "hosts": ["api.acme.example"],
                "token_proxy": [{"field": "api_key", "placement": "bearer_header"}],
            },
        }
    )
    api_key_event = {
        "seq": 13,
        "event_name": "delta.presentation",
        "payload": {
            "presentation_id": "pres-apikey-1",
            "kind": "internal_link_action_card",
            "data": {
                "title": "Connect Acme API",
                "type": "connector",
                "data": {
                    "connector_id": "custom.acme_api",
                    "url": f"https://muse.ai/connect/api-key?service=acme_api&spec={v2_spec}",
                },
            },
        },
    }
    api_cards = extract_credential_cards(api_key_event)
    assert len(api_cards) == 1
    assert api_cards[0].kind == "api_key"
    assert api_cards[0].service_name == "acme_api"
    assert api_cards[0].spec_hosts == ["api.acme.example"]

    pwd_event = {
        "seq": 14,
        "event_name": "delta.presentation",
        "payload": {
            "presentation_id": "pres-pwd-1",
            "kind": "internal_link_action_card",
            "data": {
                "title": "Connect Fastmail",
                "type": "connector",
                "data": {
                    "connector_id": "fastmail",
                    "url": "https://muse.ai/connect/password?service=fastmail",
                },
            },
        },
    }
    pwd_cards = extract_credential_cards(pwd_event)
    assert len(pwd_cards) == 1
    assert pwd_cards[0].kind == "password"
    assert pwd_cards[0].service_name == "fastmail"


def test_extract_inline_markdown_credential_link() -> None:
    event = {
        "seq": 15,
        "event_name": "message.assistant",
        "payload": {
            "message_id": "msg-inline-1",
            "display_text": (
                "请点击 [输入凭据](https://muse.ai/connect/browser-credentials"
                "#page_url=https%3A%2F%2Fnews.ycombinator.com%2Flogin) 继续。"
            ),
        },
    }
    cards = extract_credential_cards(event)
    assert len(cards) == 1
    assert cards[0].kind == "browser_credentials"
    assert cards[0].origin == "https://news.ycombinator.com"
    assert cards[0].persist_state is False


def test_build_credential_rpc_validation_and_schemas() -> None:
    sid = str(uuid4())
    # 1. Non-HTTPS page_url rejected
    with pytest.raises(ValueError, match="HTTPS"):
        build_credential_rpc(
            CredentialSubmitRequest(
                kind="browser_credentials",
                page_url="http://example.com/login",
                username="alice",
                password="secret",
            )
        )
    # 2. Non-alphanumeric verification code rejected
    with pytest.raises(ValueError, match="字母和数字"):
        build_credential_rpc(
            CredentialSubmitRequest(
                kind="verification_code",
                page_url="https://example.com/2fa",
                verification_code="123-456",
            )
        )
    # 3. Valid browser capture with on_read lifetime
    method, body, target = build_credential_rpc(
        CredentialSubmitRequest(
            kind="browser_credentials",
            session_id=sid,
            page_url="https://example.com/login",
            username="alice",
            password="s3cr3t-password",
            save_to_storage=False,
            capture_authorization="auth-grant-1",
        )
    )
    assert method == "credentials.capture"
    assert target == "example.com"
    assert body["lifetime"] == "on_read"
    assert body["session_id"] == sid
    assert body["capture_authorization"] == "auth-grant-1"
    assert body["fields"] == [
        {"name": "username", "value": "alice", "protected": True},
        {"name": "password", "value": "s3cr3t-password", "protected": True},
    ]

    # 4. Update existing credential
    cid = str(uuid4())
    method, body, _ = build_credential_rpc(
        CredentialSubmitRequest(
            kind="browser_credentials",
            page_url="https://example.com/login",
            credential_id=cid,
            auth_method="login",
            username="alice",
            password="new-password",
        )
    )
    assert method == "credentials.capture.update"
    assert body["credential_id"] == cid

    # 5. Dynamic v1 API key spec
    v1_spec = _b64url_json(
        {
            "version": 1,
            "credential": {
                "name": "custom.demo",
                "domains": ["api.demo.test"],
                "credentials": [
                    {"name": "api_key", "type": "api_key", "placement": "bearer_header"}
                ],
            },
        }
    )
    method, body, _ = build_credential_rpc(
        CredentialSubmitRequest(
            kind="api_key",
            service_name="demo",
            spec=v1_spec,
            api_key="sk-test-1234",
        )
    )
    assert method == "credentials.register"
    assert body["credentials"][0]["value"] == "sk-test-1234"


@pytest.mark.asyncio
async def test_gateway_submit_credential_and_widget_state(tmp_path: Path) -> None:
    settings = isolated_settings(tmp_path)
    gw = MuseGateway(settings)
    fake_sdk = _FakeSDKGateway(
        {
            "credentials.capture": {"id": "cred-returned-1"},
            "widgets.state.set": {"applied": True},
            "username_password_auth.callback": {"status": "connected", "provider": "fastmail"},
            "api_key_auth.callback": {"status": "connected"},
        }
    )
    gw._gateway = fake_sdk  # type: ignore[assignment]

    res = await gw.submit_credential_card(
        CredentialSubmitRequest(
            kind="browser_credentials",
            card_id="pres-1",
            persist_state=True,
            state_version=3,
            page_url="https://github.com/login",
            username="alice@example.com",
            password="super-secret-password",
            save_to_storage=True,
        )
    )
    assert res.ok is True
    assert res.credential_id == "cred-returned-1"
    assert res.state_persisted is True
    assert res.saved_to_storage is True
    assert fake_sdk.calls[0][0] == "credentials.capture"
    assert fake_sdk.calls[1][0] == "widgets.state.set"
    state_body = fake_sdk.calls[1][1]
    assert state_body is not None
    assert state_body["widget_id"] == "pres-1"
    assert state_body["base_version"] == 3
    assert state_body["state"]["credential_capture_completed"] is True

    # Password connector callback
    pwd_res = await gw.submit_credential_card(
        CredentialSubmitRequest(
            kind="password",
            service_name="fastmail",
            username="alice@fastmail.com",
            password="app-password",
            display_name="Alice Mail",
        )
    )
    assert pwd_res.ok is True
    assert fake_sdk.calls[2][0] == "username_password_auth.callback"
    assert fake_sdk.calls[2][1]["display_name"] == "Alice Mail"

    # Credit card refusal maps to clear Chinese error without echoing input
    fake_sdk.responses["credentials.capture"] = sdk.GatewayError(
        400, '{"code":"credit_card_capture_refusal"}'
    )
    with pytest.raises(MuseGatewayError, match="银行卡号"):
        await gw.submit_credential_card(
            CredentialSubmitRequest(
                kind="browser_credentials",
                page_url="https://shop.example/checkout",
                username="4111111111111111",
                password="123",
            )
        )


@pytest.mark.asyncio
async def test_approval_credential_selection_and_decide(tmp_path: Path) -> None:
    raw = {
        "approval_id": "ap-cred-1",
        "title": "Use saved login for github.com",
        "status": "pending",
        "requested_at_ms": 1700000000000,
        "browser_credential_selection_required": True,
        "browser_credential_selection": {
            "origin": "https://github.com",
            "candidates": [
                {
                    "credential_id": "cred-a",
                    "label": "alice@github.com",
                    "decision_options": ["allow_once", "allow_always"],
                }
            ],
        },
        "display": {
            "title": "Use saved login",
            "summary": "Sign in to github.com",
            "options": [
                {"kind": "allow_once", "label": "Allow once"},
                {"kind": "deny", "label": "Deny"},
            ],
        },
    }
    sel = extract_approval_credential_selection(raw)
    assert sel is not None
    assert sel.origin == "https://github.com"
    assert sel.required is True
    assert sel.candidates[0].credential_id == "cred-a"

    parsed = _parse_approval(raw, 1700000001000)
    assert parsed is not None
    assert parsed[0].credential_selection is not None
    assert parsed[0].credential_selection.origin == "https://github.com"

    settings = isolated_settings(tmp_path)
    gw = MuseGateway(settings)
    fake_sdk = _FakeSDKGateway(
        {
            "egress.approval": {"approval": raw},
            "egress.approval.decide": {"approval": {**raw, "status": "approved"}},
            "widgets.credential_capture_completed": {"ok": True},
        }
    )
    gw._gateway = fake_sdk  # type: ignore[assignment]

    decided = await gw.decide_approval("ap-cred-1", "allow_once", credential_id="cred-a")
    assert decided.status == "approved"
    decide_call = next(c for c in fake_sdk.calls if c[0] == "egress.approval.decide")
    assert decide_call[1]["credential_id"] == "cred-a"

    await gw.record_approval_credential_capture("ap-cred-1", "cred-a")
    completed_call = next(
        c for c in fake_sdk.calls if c[0] == "widgets.credential_capture_completed"
    )
    assert completed_call[1] == {"approval_id": "ap-cred-1", "credential_id": "cred-a"}


def test_web_credential_submit_no_store_and_zero_secret_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated_settings(
        tmp_path, ADMIN_TOKEN="secret-admin", MUSE_CONNECT_MOCK=True
    )
    monkeypatch.setenv("MUSE_CONNECT_STATIC_DIR", str(tmp_path / "static"))
    store = StateStore(settings.db_path)
    muse = MockMuseGateway(settings)
    channels = ChannelRegistry()
    router = MessageRouter(settings, muse, store, channels)
    watcher = StubWatcher(
        muse,
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
    )
    ctx = AppContext(
        settings=settings,
        store=store,
        muse=muse,
        channels=channels,
        router=router,
        watcher=watcher,
    )

    @asynccontextmanager
    async def lifespan(_app):
        settings.ensure_dirs()
        await store.initialize()
        try:
            yield
        finally:
            await store.close()

    app = create_app(ctx, lifespan)
    headers = {"Authorization": "Bearer secret-admin"}

    secret_user = "alice-private-login@example.com"
    secret_pass = "UltraSecretPass!998877"
    secret_grant = "grant_token_never_log_999"

    with TestClient(app) as client:
        # Unauthenticated request rejected
        unauth = client.post(
            "/api/credentials/submit",
            json={
                "kind": "browser_credentials",
                "page_url": "https://github.com/login",
                "username": secret_user,
                "password": secret_pass,
            },
        )
        assert unauth.status_code == 401

        # Trigger mock login card in chat
        send_res = client.post(
            "/api/chat/send",
            headers=headers,
            json={"text": "请帮我登录 GitHub"},
        )
        assert send_res.status_code == 200
        reply = send_res.json()["reply"]
        cards = reply["credential_cards"]
        assert len(cards) == 1
        card = cards[0]
        assert card["kind"] == "browser_credentials"
        assert card["completed"] is False

        # Submit credential directly
        sub = client.post(
            "/api/credentials/submit",
            headers=headers,
            json={
                "kind": "browser_credentials",
                "card_id": card["card_id"],
                "persist_state": True,
                "page_url": card["page_url"],
                "username": secret_user,
                "password": secret_pass,
                "capture_authorization": secret_grant,
                "save_to_storage": True,
            },
        )
        assert sub.status_code == 200
        assert sub.headers.get("cache-control") == "no-store"
        body = sub.json()
        assert body["ok"] is True
        assert body["target"] == "github.com"
        assert secret_user not in sub.text
        assert secret_pass not in sub.text
        assert secret_grant not in sub.text

        # Card is now marked completed in history and follow-up reply has no secrets
        hist = client.get("/api/chats/messages", headers=headers)
        assert hist.status_code == 200
        msgs = hist.json()["messages"]
        assert secret_user not in hist.text
        assert secret_pass not in hist.text
        updated_card = next(
            c for m in msgs for c in m.get("credential_cards", []) if c["card_id"] == card["card_id"]
        )
        assert updated_card["completed"] is True

        # Activities and diagnostic export contain zero secrets
        acts = client.get("/api/activities", headers=headers)
        assert acts.status_code == 200
        assert secret_user not in acts.text
        assert secret_pass not in acts.text
        assert secret_grant not in acts.text
        cred_act = next(
            a for a in acts.json()["activities"] if a["title"] == "已提交安全凭据"
        )
        assert cred_act["detail"] == "github.com"

        export = client.post(
            "/api/activities/export",
            headers=headers,
            json={"ids": [cred_act["id"]]},
        )
        assert export.status_code == 200
        assert secret_user not in export.text
        assert secret_pass not in export.text
        assert export.json()["events"][0]["title"] == "已提交安全凭据"
        assert export.json()["events"][0]["code"] == "CREDENTIAL_SUBMITTED"


@pytest.mark.asyncio
async def test_router_formats_credential_cards_safely_for_im(tmp_path: Path) -> None:
    card = MuseCredentialCard(
        card_id="pres-im-1",
        kind="browser_credentials",
        title="填写安全登录凭据",
        subtitle="github.com",
        page_url="https://github.com/login",
        origin="https://github.com",
        username_label="用户名",
        password_label="密码",
        capture_authorization="secret_cap_auth_token",
    )
    notice = format_credential_cards_for_im([card], session_id="side-42")
    assert "github.com" in notice
    assert "/chat?session=side-42" in notice
    assert "secret_cap_auth_token" not in notice

    settings = isolated_settings(
        tmp_path,
        TELEGRAM_ENABLED=True,
        TELEGRAM_ADMIN_USERS="admin1",
        TELEGRAM_ALLOWED_USERS="admin1",
    )
    settings.ensure_dirs()
    store = StateStore(settings.db_path)
    await store.initialize()
    muse = MockMuseGateway(settings)
    tg = FakeChannel(ChannelType.TELEGRAM)
    channels = ChannelRegistry()
    channels.register(tg)
    router = MessageRouter(settings, muse, store, channels)

    await router.handle_inbound(
        inbound(
            "帮我登录 GitHub",
            channel=ChannelType.TELEGRAM,
            user_id="admin1",
            chat_id="admin1",
            scope=ChatScope.PRIVATE,
        )
    )
    delivered = [msg.text for msg in tg.sent] + [text for _cid, _mid, text, _sc in tg.edits]
    assert delivered
    combined = "\n".join(delivered)
    assert "[Muse 安全凭据请求]" in combined
    assert "github.com" in combined
    assert "/chat" in combined
    await store.close()
