"""Muse secure credential card extraction, validation, and upstream RPC builders."""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

from muse_connect.models import (
    ApprovalCredentialCandidate,
    ApprovalCredentialSelection,
    CredentialAuthMethod,
    CredentialCaptureMode,
    CredentialPasswordRules,
    CredentialSubmitRequest,
    MuseCredentialCard,
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_VERIFICATION_CODE_RE = re.compile(r"^[A-Za-z0-9]+$")
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CUSTOM_NAME_RE = re.compile(r"^custom\.[A-Za-z0-9_.-]+$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_QUERY_PARAM_RE = re.compile(r"^[A-Za-z0-9_.\-~]+$")
_FIELD_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PATH_SEG_RE = re.compile(r"^/[A-Za-z0-9_.\-~/{}]+$")
_HOST_RE = re.compile(
    r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)(?:\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*\.[A-Za-z]{2,63}$"
)
_BLOCKED_WILDCARD_HOSTS = ("nip.io", "sslip.io", "xip.io")
_SPECIAL_CHARS_RE = re.compile(r"^[!-/:-@\[-`{-~]+$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_VALID_DECISION_OPTIONS = (
    "allow_once",
    "allow_session",
    "allow_always",
    "deny_always",
    "deny",
)

# Inline markdown/raw link extraction fallback for assistant bubbles that emit direct connect links.
_INLINE_CREDENTIAL_URL_RE = re.compile(
    r"(?:https://(?:[a-z0-9-]+\.)*muse\.ai/connect/(?:browser-credentials(?:#[^\s\)\]>\"']*)?|"
    r"(?:api-key|password)(?:\?[^\s\)\]>\"']*)?)|"
    r"(?:api-key|password)://[^\s\)\]>\"']+)",
    re.IGNORECASE,
)


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _label(value: Any, *, max_bytes: int = 256) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned.encode("utf-8")) > max_bytes:
        return None
    return cleaned


def _uuid(value: Any) -> str | None:
    text = _str(value)
    return text if _UUID_RE.fullmatch(text) else None


def _utf8_len(value: str) -> int:
    return len(value.encode("utf-8"))


def parse_https_origin(url: Any) -> tuple[str, str] | None:
    """Validate an HTTPS page URL with no embedded userinfo and return (href, origin)."""
    raw = _str(url)
    if not raw or len(raw) > 2048:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    port = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    origin = f"https://{parsed.hostname.lower()}{port}"
    return raw, origin


def _is_muse_host(hostname: str | None) -> bool:
    host = (hostname or "").lower()
    return host == "muse.ai" or host.endswith(".muse.ai")


def parse_browser_credentials_hash(hash_fragment: str) -> dict[str, Any] | None:
    """Parse Muse's #page_url=... browser credential capture fragment."""
    frag = hash_fragment.strip()
    if frag.startswith("#"):
        frag = frag[1:]
    if not frag.startswith("page_url="):
        return None

    parts = frag.split("&")
    raw_page_url = parts[0][len("page_url=") :]
    if not raw_page_url:
        return None
    decoded_page = unquote(raw_page_url)
    validated = parse_https_origin(decoded_page)
    if validated is None:
        return None
    page_url, origin = validated

    result: dict[str, Any] = {"page_url": page_url, "origin": origin}
    for part in parts[1:]:
        if "=" not in part:
            continue
        key, raw_val = part.split("=", 1)
        val = unquote(raw_val)
        if key == "verification_code_label":
            lbl = _label(val)
            if lbl is None:
                return None
            result["verification_code_label"] = lbl
        elif key == "username_label":
            result["username_label"] = _label(val)
        elif key == "password_label":
            result["password_label"] = _label(val)
        elif key == "capture_authorization":
            if val:
                result["capture_authorization"] = val
    return result


def parse_browser_credentials_url(url: str) -> dict[str, Any] | None:
    """Parse https://muse.ai/connect/browser-credentials#page_url=... URLs."""
    raw = _str(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not _is_muse_host(parsed.hostname):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    path = parsed.path.rstrip("/")
    if path != "/connect/browser-credentials":
        return None
    if not parsed.fragment:
        return None
    return parse_browser_credentials_hash(parsed.fragment)


def parse_connector_credential_url(
    url: str,
) -> tuple[Literal["api_key", "password"], str, str | None] | None:
    """Parse /connect/api-key, api-key://, /connect/password, or password:// URLs."""
    raw = _str(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    query = parse_qs(parsed.query, keep_blank_values=False)
    spec = (query.get("spec") or [None])[0]
    spec_text = _str(spec) or None

    if scheme == "api-key":
        service = _str(parsed.netloc or parsed.path.lstrip("/"))
        if service and _SERVICE_NAME_RE.fullmatch(service):
            return "api_key", service, spec_text
        return None
    if scheme == "password":
        service = _str(parsed.netloc or parsed.path.lstrip("/"))
        if service and _SERVICE_NAME_RE.fullmatch(service):
            return "password", service, None
        return None

    if scheme == "https" and _is_muse_host(parsed.hostname):
        path = parsed.path.rstrip("/")
        service = _str((query.get("service") or [None])[0])
        if path == "/connect/api-key" and service and _SERVICE_NAME_RE.fullmatch(service):
            return "api_key", service, spec_text
        if path == "/connect/password" and service and _SERVICE_NAME_RE.fullmatch(service):
            return "password", service, None
    return None


def decode_spec_json(raw_spec: str | None) -> dict[str, Any] | None:
    """Decode raw JSON or URL-safe base64 JSON spec parameter."""
    text = _str(raw_spec)
    if not text:
        return None
    if text.startswith("{"):
        decoded = text
    else:
        padded = text.replace("-", "+").replace("_", "/")
        padded += "=" * ((4 - len(padded) % 4) % 4)
        try:
            decoded = base64.b64decode(padded).decode("utf-8")
        except Exception:
            return None
    try:
        data = json.loads(decoded)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _valid_spec_host(value: Any) -> bool:
    host = _str(value).lower()
    if not host or not _HOST_RE.fullmatch(host):
        return False
    return not any(host == blocked or host.endswith(f".{blocked}") for blocked in _BLOCKED_WILDCARD_HOSTS)


def _valid_v2_token_proxy(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    field = _str(item.get("field"))
    if not field or not _FIELD_NAME_RE.fullmatch(field):
        return False
    placement = item.get("placement")
    if placement == "bearer_header":
        return True
    if not isinstance(placement, dict):
        return False
    custom_header = _str(placement.get("custom_header"))
    if custom_header:
        return bool(_HEADER_NAME_RE.fullmatch(custom_header))
    url_path_segment = placement.get("url_path_segment")
    if isinstance(url_path_segment, str):
        return (
            len(url_path_segment) <= 256
            and bool(_PATH_SEG_RE.fullmatch(url_path_segment))
            and "{}" in url_path_segment
            and ".." not in url_path_segment
        )
    query_param = _str(placement.get("query_param"))
    if query_param:
        return bool(_QUERY_PARAM_RE.fullmatch(query_param))
    return False


def parse_custom_api_key_spec(
    raw_spec: str | None, service_name: str | None = None
) -> dict[str, Any] | None:
    """Validate Muse v2 custom API key connector spec."""
    data = decode_spec_json(raw_spec)
    if data is None or data.get("version") != 2:
        return None
    connector = _obj(data.get("connector"))
    name = _str(connector.get("name"))
    if (
        not name
        or len(name) > 128
        or not _CUSTOM_NAME_RE.fullmatch(name)
        or connector.get("mode") != "api_key"
    ):
        return None
    hosts = connector.get("hosts")
    if not isinstance(hosts, list) or not (1 <= len(hosts) <= 10) or not all(_valid_spec_host(h) for h in hosts):
        return None
    token_proxy = connector.get("token_proxy")
    if not isinstance(token_proxy, list) or len(token_proxy) != 1 or not all(_valid_v2_token_proxy(tp) for tp in token_proxy):
        return None
    if service_name:
        normalized_spec = name.removeprefix("custom.").replace("-", "_").lower()
        normalized_svc = service_name.strip().removeprefix("custom.").replace("-", "_").lower()
        if normalized_spec != normalized_svc:
            return None
    return data


def parse_dynamic_api_key_spec(raw_spec: str | None) -> dict[str, Any] | None:
    """Validate Muse v1 dynamic API key credential spec."""
    data = decode_spec_json(raw_spec)
    if data is None or data.get("version") != 1:
        return None
    cred = _obj(data.get("credential"))
    name = _str(cred.get("name"))
    if not name or not _CUSTOM_NAME_RE.fullmatch(name):
        return None
    domains = cred.get("domains")
    if not isinstance(domains, list) or not domains or not all(bool(_str(d)) for d in domains):
        return None
    creds = cred.get("credentials")
    if not isinstance(creds, list) or len(creds) != 1:
        return None
    entry = creds[0]
    if not isinstance(entry, dict):
        return None
    entry_name = _str(entry.get("name"))
    if not entry_name or not _FIELD_NAME_RE.fullmatch(entry_name) or entry.get("type") != "api_key":
        return None
    placement = entry.get("placement")
    valid_placement = (
        placement == "bearer_header"
        or (
            isinstance(placement, dict)
            and (
                bool(_str(placement.get("custom_header")))
                or (
                    isinstance(placement.get("url_path_segment"), str)
                    and "{}" in placement["url_path_segment"]
                )
            )
        )
    )
    return data if valid_placement else None


def _spec_hosts(raw_spec: str | None, service_name: str | None = None) -> list[str]:
    v2 = parse_custom_api_key_spec(raw_spec, service_name)
    if v2 is not None:
        return [str(h).strip() for h in v2["connector"]["hosts"] if isinstance(h, str) and h.strip()]
    v1 = parse_dynamic_api_key_spec(raw_spec)
    if v1 is not None:
        return [str(d).strip() for d in v1["credential"]["domains"] if isinstance(d, str) and d.strip()]
    return []


def _parse_widget_state(raw_state: Any) -> tuple[int, dict[str, Any]]:
    if isinstance(raw_state, str):
        try:
            raw_state = json.loads(raw_state)
        except Exception:
            return 0, {}
    if not isinstance(raw_state, dict):
        return 0, {}
    version = raw_state.get("version")
    data = raw_state.get("data")
    if isinstance(version, int) and not isinstance(version, bool) and version >= 0 and isinstance(data, dict):
        return version, dict(data)
    return 0, dict(raw_state)


def _parse_password_rules(raw: Any) -> CredentialPasswordRules | None:
    obj = _obj(raw)
    if not obj:
        return None
    recipe = _str(obj.get("recipe")).lower()
    if recipe not in {"numeric", "alpha", "alphanumeric", "alphanumericspecial"}:
        recipe = ""
    min_len = obj.get("min_length")
    max_len = obj.get("max_length")
    min_i = min_len if isinstance(min_len, int) and not isinstance(min_len, bool) and min_len > 0 else None
    max_i = max_len if isinstance(max_len, int) and not isinstance(max_len, bool) and max_len > 0 else None
    if min_i is not None and max_i is not None and min_i > max_i:
        return None
    special = obj.get("use_special")
    special_s = special if isinstance(special, str) and _SPECIAL_CHARS_RE.fullmatch(special) else None
    if not any((recipe, min_i, max_i, special_s)):
        return None
    return CredentialPasswordRules(
        recipe=recipe or None,
        min_length=min_i,
        max_length=max_i,
        use_special=special_s,
    )


def _parse_auth_method(value: Any) -> CredentialAuthMethod | None:
    text = _str(value).lower()
    if text in ("login", "email", "otp"):
        return text  # type: ignore[return-value]
    return None


def _parse_action_card_payload(
    payload: dict[str, Any], *, persist_state: bool = True
) -> MuseCredentialCard | None:
    if _str(payload.get("kind")) != "internal_link_action_card":
        return None
    if payload.get("role", "assistant") != "assistant":
        return None

    card_id = (
        _str(payload.get("presentation_id"))
        or _str(payload.get("widget_id"))
        or _str(payload.get("id"))
        or _str(payload.get("message_id"))
    )
    host_message_id = _str(payload.get("host_message_id")) or None
    data = _obj(payload.get("data"))
    if not data:
        return None

    action_type = _str(data.get("type")).lower()
    inner = _obj(data.get("data"))
    title = _str(data.get("title"))[:512]
    subtitle = _str(data.get("subtitle"))[:2048]
    state_version, state_data = _parse_widget_state(payload.get("state"))
    completed = state_data.get("credential_capture_completed") is True
    completed_method = _str(state_data.get("credential_capture_method")) or None

    if action_type == "credentials_vault":
        raw_url = _str(inner.get("url"))
        from_url = parse_browser_credentials_url(raw_url) if raw_url else None

        structured_page = parse_https_origin(inner.get("page_url"))
        page_url = (structured_page[0] if structured_page else None) or (
            from_url["page_url"] if from_url else None
        )
        origin = (structured_page[1] if structured_page else None) or (
            from_url["origin"] if from_url else None
        )
        if not page_url and not completed:
            return None

        ver_label = _label(inner.get("verification_code_label")) or (
            from_url.get("verification_code_label") if from_url else None
        )
        user_label = _label(inner.get("username_label")) or (
            from_url.get("username_label") if from_url else None
        )
        pass_label = _label(inner.get("password_label")) or (
            from_url.get("password_label") if from_url else None
        )
        capture_auth = _str(inner.get("capture_authorization")) or (
            from_url.get("capture_authorization") if from_url else None
        )

        raw_capture = _str(inner.get("capture")).lower()
        create_available = inner.get("create_account_available") is True
        capture_mode: CredentialCaptureMode | None
        if raw_capture == "verification_code" or ver_label is not None:
            capture_mode = "verification_code"
            kind: Literal["browser_credentials", "verification_code"] = "verification_code"
        elif raw_capture == "create_password" and create_available:
            capture_mode = "create_password"
            kind = "browser_credentials"
        else:
            capture_mode = "sign_in"
            kind = "browser_credentials"

        cred_id = _uuid(inner.get("credential_id")) if capture_mode == "sign_in" else None
        saved_cred_id = _str(inner.get("credential_id"))[:256] or None
        auth_method = _parse_auth_method(inner.get("auth_method")) if capture_mode == "sign_in" else None
        replaces_id = _uuid(inner.get("replaces_credential_id")) if capture_mode == "create_password" else None
        account_hint = _str(inner.get("account_hint"))[:320] or None
        password_rules = _parse_password_rules(inner.get("password_rules")) if capture_mode == "create_password" else None

        host_display = urlparse(origin).hostname if origin else ""
        default_title = (
            "输入验证码"
            if kind == "verification_code"
            else ("创建新密码" if capture_mode == "create_password" else "填写安全登录凭据")
        )
        return MuseCredentialCard(
            card_id=card_id,
            host_message_id=host_message_id,
            kind=kind,
            capture_mode=capture_mode,
            title=title or default_title,
            subtitle=subtitle or host_display or "",
            page_url=page_url,
            origin=origin,
            username_label=user_label,
            password_label=pass_label,
            verification_code_label=ver_label,
            auth_method=auth_method,
            credential_id=cred_id,
            saved_credential_id=saved_cred_id,
            replaces_credential_id=replaces_id,
            account_hint=account_hint,
            create_account_available=create_available,
            password_rules=password_rules,
            save_supported=(kind == "browser_credentials" and cred_id is None),
            completed=completed,
            completed_method=completed_method,
            state_version=state_version,
            state_data=state_data,
            persist_state=persist_state and bool(card_id),
            capture_authorization=capture_auth or None,
        )

    if action_type in {"connector", "connector_add_account", "connector_reconnect"}:
        raw_url = _str(inner.get("url"))
        parsed = parse_connector_credential_url(raw_url)
        if parsed is None:
            return None
        conn_kind, service_name, spec = parsed
        connector_id = _str(inner.get("connector_id") or inner.get("connectorId")) or service_name
        hosts = _spec_hosts(spec, service_name) if conn_kind == "api_key" else []
        default_title = f"连接 {service_name}"
        return MuseCredentialCard(
            card_id=card_id,
            host_message_id=host_message_id,
            kind=conn_kind,
            title=title or default_title,
            subtitle=subtitle or (", ".join(hosts) if hosts else service_name),
            service_name=service_name,
            connector_id=connector_id,
            save_supported=False,
            completed=completed,
            completed_method=completed_method,
            state_version=state_version,
            state_data=state_data,
            persist_state=False,
            spec=spec,
            spec_hosts=hosts,
        )

    return None


def _extract_inline_link_cards(text: str, *, message_id: str = "") -> list[MuseCredentialCard]:
    if not text or (
        "/connect/" not in text and "api-key://" not in text and "password://" not in text
    ):
        return []
    cards: list[MuseCredentialCard] = []
    seen: set[tuple[str, str]] = set()
    for match in _INLINE_CREDENTIAL_URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?`'\"")
        browser = parse_browser_credentials_url(url)
        if browser is not None:
            is_code = "verification_code_label" in browser
            dedup_key = ("verification_code" if is_code else "browser_credentials", browser["page_url"])
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            host = urlparse(browser["origin"]).hostname or browser["origin"]
            cards.append(
                MuseCredentialCard(
                    card_id=f"link:{message_id}:{len(cards)}",
                    kind="verification_code" if is_code else "browser_credentials",
                    capture_mode="verification_code" if is_code else "sign_in",
                    title="输入验证码" if is_code else "填写安全登录凭据",
                    subtitle=host,
                    page_url=browser["page_url"],
                    origin=browser["origin"],
                    username_label=browser.get("username_label"),
                    password_label=browser.get("password_label"),
                    verification_code_label=browser.get("verification_code_label"),
                    save_supported=not is_code,
                    persist_state=False,
                    capture_authorization=browser.get("capture_authorization"),
                )
            )
            continue

        connector = parse_connector_credential_url(url)
        if connector is not None:
            conn_kind, service_name, spec = connector
            dedup_key = (conn_kind, service_name)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            hosts = _spec_hosts(spec, service_name) if conn_kind == "api_key" else []
            cards.append(
                MuseCredentialCard(
                    card_id=f"link:{message_id}:{len(cards)}",
                    kind=conn_kind,
                    title=f"连接 {service_name}",
                    subtitle=", ".join(hosts) if hosts else service_name,
                    service_name=service_name,
                    connector_id=service_name,
                    save_supported=False,
                    persist_state=False,
                    spec=spec,
                    spec_hosts=hosts,
                )
            )
    return cards


def extract_credential_cards(event: dict[str, Any]) -> list[MuseCredentialCard]:
    """Extract secure credential cards from a Muse chat event."""
    if not isinstance(event, dict):
        return []
    event_name = event.get("event_name")
    payload = _obj(event.get("payload"))
    if event.get("role", "assistant") != "assistant" or payload.get("role", "assistant") != "assistant":
        return []

    cards: list[MuseCredentialCard] = []
    if event_name == "delta.presentation":
        card = _parse_action_card_payload(payload, persist_state=True)
        if card is not None:
            cards.append(card)
        return cards

    if event_name == "message.assistant":
        widgets = payload.get("widgets")
        if isinstance(widgets, list):
            for widget in widgets:
                if isinstance(widget, dict):
                    card = _parse_action_card_payload(widget, persist_state=True)
                    if card is not None:
                        cards.append(card)
        if not cards:
            text = _str(payload.get("display_text")) or _str(payload.get("content"))
            mid = _str(payload.get("message_id") or event.get("message_id"))
            cards.extend(_extract_inline_link_cards(text, message_id=mid))
    return cards


def extract_approval_credential_selection(
    raw: dict[str, Any],
) -> ApprovalCredentialSelection | None:
    """Extract Sentinel browser_credential_selection candidates from a raw approval."""
    if not isinstance(raw, dict):
        return None
    block = _obj(raw.get("browser_credential_selection"))
    if not block:
        display = _obj(raw.get("display"))
        block = _obj(display.get("browser_credential_selection"))
    if not block:
        return None

    origin_raw = _str(block.get("origin"))
    validated = parse_https_origin(origin_raw) if origin_raw else None
    origin = validated[1] if validated else (origin_raw or None)

    candidates: list[ApprovalCredentialCandidate] = []
    raw_candidates = block.get("candidates")
    if isinstance(raw_candidates, list):
        for item in raw_candidates:
            row = _obj(item)
            cid = _str(row.get("credential_id"))
            label = _str(row.get("label"))
            if not cid or not label:
                continue
            opts = [
                opt.strip().lower()
                for opt in (row.get("decision_options") or [])
                if isinstance(opt, str) and opt.strip().lower() in _VALID_DECISION_OPTIONS
            ]
            candidates.append(
                ApprovalCredentialCandidate(
                    credential_id=cid,
                    label=label,
                    decision_options=list(dict.fromkeys(opts)),
                )
            )

    required = bool(
        raw.get("browser_credential_selection_required")
        or block.get("credential_selection_required")
    )
    optional = bool(
        raw.get("browser_credential_selection_optional")
        or block.get("credential_selection_optional")
    )
    if not origin and not candidates and not required and not optional:
        return None
    return ApprovalCredentialSelection(
        origin=origin,
        required=required,
        optional=optional,
        candidates=candidates,
    )


def build_credential_rpc(req: CredentialSubmitRequest) -> tuple[str, dict[str, Any], str]:
    """Validate a credential submission and construct the exact Muse upstream RPC call.

    Returns (rpc_method, body_dict, safe_target_label). Never includes secrets in error messages.
    """
    session_id = _uuid(req.session_id)

    if req.kind == "verification_code":
        validated = parse_https_origin(req.page_url)
        if validated is None:
            raise ValueError("目标网站地址无效，必须为 HTTPS 链接。")
        page_url, origin = validated
        code = req.verification_code.strip()
        if not code:
            raise ValueError("请输入验证码。")
        if _utf8_len(code) > 256:
            raise ValueError("验证码长度超过 256 字节限制。")
        if not _VERIFICATION_CODE_RE.fullmatch(code):
            raise ValueError("验证码仅支持字母和数字。")
        body: dict[str, Any] = {
            "page_url": page_url,
            "idempotency_key": str(uuid4()),
            "label": None,
            "fields": [{"name": "verification_code", "value": code, "protected": True}],
            "lifetime": "on_read",
        }
        if session_id:
            body["session_id"] = session_id
        if req.capture_authorization:
            body["capture_authorization"] = req.capture_authorization
        return "credentials.capture", body, urlparse(origin).hostname or origin

    if req.kind == "browser_credentials":
        validated = parse_https_origin(req.page_url)
        if validated is None:
            raise ValueError("目标网站地址无效，必须为 HTTPS 链接。")
        page_url, origin = validated
        host = urlparse(origin).hostname or origin
        username = req.username
        password = req.password
        auth_method = req.auth_method
        requires_password = auth_method is None or auth_method == "login"
        if not username:
            raise ValueError("请输入用户名或邮箱。")
        if _utf8_len(username) > 256:
            raise ValueError("用户名长度超过 256 字节限制。")
        if requires_password:
            if not password:
                raise ValueError("请输入密码。")
            if _utf8_len(password) > 1024:
                raise ValueError("密码长度超过 1024 字节限制。")

        fields: list[dict[str, Any]] = [{"name": "username", "value": username, "protected": True}]
        if requires_password:
            fields.append({"name": "password", "value": password, "protected": True})

        cred_id = _uuid(req.credential_id)
        if cred_id and req.operation != "insert" and not req.new_account:
            update_body: dict[str, Any] = {
                "page_url": page_url,
                "credential_id": cred_id,
                "auth_method": auth_method or "login",
                "fields": fields,
                "lifetime": "persist",
            }
            return "credentials.capture.update", update_body, host

        body = {
            "page_url": page_url,
            "idempotency_key": str(uuid4()),
            "label": None,
            "fields": fields,
        }
        if auth_method is not None:
            body["auth_method"] = auth_method
        if req.operation == "insert":
            body["operation"] = "insert"
            body["lifetime"] = "persist"
            if req.new_account:
                body["new_account"] = True
                if replaces := _uuid(req.replaces_credential_id):
                    body["replaces_credential_id"] = replaces
        else:
            body["lifetime"] = "persist" if req.save_to_storage else "on_read"
            if req.new_account:
                body["new_account"] = True
                if replaces := _uuid(req.replaces_credential_id):
                    body["replaces_credential_id"] = replaces
        if session_id:
            body["session_id"] = session_id
        if req.capture_authorization:
            body["capture_authorization"] = req.capture_authorization
        return "credentials.capture", body, host

    if req.kind == "api_key":
        service = _str(req.service_name)
        if not service or not _SERVICE_NAME_RE.fullmatch(service):
            raise ValueError("缺少有效的服务标识。")
        api_key = req.api_key.strip()
        if not api_key:
            raise ValueError("请输入 API Key。")
        if _utf8_len(api_key) > 4096:
            raise ValueError("API Key 长度超过 4096 字节限制。")

        v2 = parse_custom_api_key_spec(req.spec, service)
        if v2 is not None:
            conn = v2["connector"]
            body = {
                "connector": {
                    "name": conn["name"],
                    "mode": "api_key",
                    "hosts": conn["hosts"],
                    "token_proxy": conn["token_proxy"],
                },
                "api_key": {"key": api_key},
                "replace_existing": True,
            }
            if session_id:
                body["session_id"] = session_id
            return "custom_connectors.register", body, service

        v1 = parse_dynamic_api_key_spec(req.spec)
        if v1 is not None:
            cred = v1["credential"]
            entry = cred["credentials"][0]
            body = {
                "name": cred["name"],
                "domains": cred["domains"],
                "credentials": [
                    {
                        "name": entry["name"],
                        "type": entry["type"],
                        "placement": entry["placement"],
                        "value": api_key,
                    }
                ],
            }
            return "credentials.register", body, service

        body = {"provider": service, "key": api_key}
        if session_id:
            body["session_id"] = session_id
        return "api_key_auth.callback", body, service

    if req.kind == "password":
        service = _str(req.service_name)
        if not service or not _SERVICE_NAME_RE.fullmatch(service):
            raise ValueError("缺少有效的服务标识。")
        username = req.username.strip()
        password = req.password
        display_name = req.display_name.strip()
        if not username:
            raise ValueError("请输入账号或邮箱。")
        if not password:
            raise ValueError("请输入密码。")
        if _utf8_len(password) > 4096:
            raise ValueError("密码长度超过 4096 字节限制。")
        if display_name:
            if _utf8_len(display_name) > 256:
                raise ValueError("显示名称长度超过 256 字节限制。")
            if _CONTROL_CHAR_RE.search(display_name):
                raise ValueError("显示名称包含无效字符。")
        body = {
            "provider": service,
            "username": username,
            "password": password,
        }
        if display_name:
            body["display_name"] = display_name
        if session_id:
            body["session_id"] = session_id
        return "username_password_auth.callback", body, service

    raise ValueError("不支持的安全凭据类型。")


def build_widget_state_body(
    card_id: str,
    state_version: int,
    state_data: dict[str, Any] | None = None,
    *,
    method: str = "password",
) -> dict[str, Any]:
    """Construct the exact widgets.state.set payload matching Muse's web client."""
    merged = dict(state_data or {})
    merged["credential_capture_completed"] = True
    merged["credential_capture_method"] = method
    return {
        "base_version": max(0, int(state_version)),
        "mutation_id": str(uuid4()),
        "widget_id": card_id,
        "state": merged,
    }


def format_credential_cards_for_im(
    cards: list[MuseCredentialCard] | None, *, session_id: str | None = None
) -> str:
    """Format pending credential cards into a safe IM reminder (no secrets or grants)."""
    pending = [card for card in (cards or []) if not card.completed]
    if not pending:
        return ""
    lines = ["[Muse 安全凭据请求]"]
    for card in pending:
        target = card.subtitle or card.service_name or card.origin or ""
        if card.kind == "verification_code":
            need = card.verification_code_label or "一次性验证码"
        elif card.kind == "api_key":
            need = "API Key"
        elif card.kind == "password":
            need = "账号与密码"
        elif card.auth_method in ("email", "otp"):
            need = card.username_label or "用户名或邮箱"
        else:
            u = card.username_label or "用户名"
            p = card.password_label or "密码"
            need = f"{u}、{p}"
        head = card.title or "填写安全凭据"
        detail = f"{head}（{target}）" if target and target not in head else head
        lines.append(f"- {detail}：需填写 {need}")
    session_hint = f"/chat?session={session_id}" if session_id else "/chat"
    lines.append(f"请打开 MuseConnect 网页控制台对话台（{session_hint}）在对话内安全卡片中直接填写，避免在聊天记录中发送明文密码。")
    return "\n".join(lines)
