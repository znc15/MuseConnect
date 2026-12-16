"""Public /v1 transport and the administrator's compatibility controls."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect

from muse_connect.compat.audit import RequestAudit, redacted_log
from muse_connect.compat.engine import CompatEngine, TurnReady, TurnTarget
from muse_connect.compat.prompt import ToolPolicy, Transcript
from muse_connect.compat.protocol import WireResponse
from muse_connect.compat.resilience import gateway_error
from muse_connect.compat.schema import (
    CompatError,
    CompatRequest,
    CompatResult,
    Protocol,
    digest,
    load_json,
)
from muse_connect.compat.schema import parse_request as normalize_request
from muse_connect.compat.sessions import conversation_id, conversation_key
from muse_connect.compat.tool_validation import compile_schema, compile_tools
from muse_connect.compat.uploads import FileInputs, Form, files_disabled, is_multipart, read_form
from muse_connect.config import ApiMode, Settings
from muse_connect.muse.base import MuseError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError
from muse_connect.web.auth import token_matches, verify_admin_request

if TYPE_CHECKING:
    from muse_connect.media.stt import STTClient
    from muse_connect.media.tts import TTSClient

_MAX_BODY_BYTES = 20 * 1024 * 1024
_AUDIO_MAX_FILE_BYTES = 25 * 1024 * 1024
_AUDIO_MAX_INPUT_CHARS = 4096
_AUDIO_FORMATS = {
    "mp3": ("audio/mpeg", ".mp3"),
    "ogg": ("audio/ogg", ".ogg"),
    "wav": ("audio/wav", ".wav"),
}
_KEEP_ALIVE_SECONDS = 8.0
_LOG = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]*")
_MODES = ("side", "main", "ephemeral")
_MODEL_MODES: dict[str, ApiMode] = {
    "muse-side": "side",
    "muse-main": "main",
    "muse-ephemeral": "ephemeral",
}
_MODELS = [
    {"id": "muse", "mode": "default", "description": "使用服务器配置的默认模式"},
    {"id": "muse-side", "mode": "side", "description": "按 API 会话复用 Muse 旁支"},
    {"id": "muse-main", "mode": "main", "description": "写入 Muse 主对话"},
    {"id": "muse-ephemeral", "mode": "ephemeral", "description": "每次使用临时旁支，回复后回收"},
]
_ENDPOINTS = [
    "/v1/models",
    "/v1/models/{id}",
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/files",
    "/v1/files/{id}",
    "/v1/files/{id}/content",
    "/v1/conversations",
    "/v1/conversations/{id}",
    "/v1/audio/transcriptions",
    "/v1/audio/speech",
]
_PRIVATE_CACHE = {"Cache-Control": "private, no-store"}


def _api_keys(settings: Settings) -> list[str]:
    return settings.api_keys.replace(",", " ").split()


def _authorize(request: Request, settings: Settings, keys: list[str]) -> str:
    if not settings.api_enabled:
        raise CompatError("API 兼容接口未启用。", 404, "api_disabled")
    if not keys:
        try:
            verify_admin_request(request, settings)
        except HTTPException:
            raise CompatError("请配置 API_KEYS 或 ADMIN_TOKEN 后从其他主机访问。", 403) from None
        return "loopback"
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    candidates = (
        bearer.strip() if scheme.lower() == "bearer" else "",
        request.headers.get("x-api-key", "").strip(),
    )
    for candidate in candidates:
        if candidate and any(token_matches(candidate, key) for key in keys):
            return digest(candidate)
    raise CompatError("请提供有效的 API 密钥。", 401, "invalid_api_key")


def _safe_label(value: str, keys: list[str], fallback: str) -> str:
    if not _IDENTIFIER.fullmatch(value) or any(key in value for key in keys):
        return fallback
    return value


def _client_label(request: Request, keys: list[str]) -> str:
    agent = request.headers.get("user-agent", "").strip()
    lower = agent.lower()
    for marker, label in (
        ("claude", "Claude Code"),
        ("codex", "Codex CLI"),
        ("cherrystudio", "Cherry Studio"),
        ("cherry studio", "Cherry Studio"),
        ("openai", "OpenAI SDK"),
        ("anthropic", "Anthropic SDK"),
    ):
        if marker in lower:
            return label
    product = agent.split(maxsplit=1)[0].partition("/")[0] if agent else ""
    return _safe_label(product, keys, "客户端")[:32]


def _target(
    request: Request, body: CompatRequest, raw: dict[str, Any], settings: Settings,
    fingerprint: str, keys: list[str],
) -> TurnTarget:
    pin = request.headers.get("x-muse-session", "").strip()
    override = request.headers.get("x-muse-mode", "").strip().lower()
    if override and override not in _MODES:
        raise CompatError("X-Muse-Mode 请选择 side、main 或 ephemeral。")
    if pin:
        mode: ApiMode = "side"
    elif override:
        mode = cast("ApiMode", override)
    else:
        model = body.model.lower()
        mode = _MODEL_MODES.get(
            model, "ephemeral" if "haiku" in model else settings.api_default_mode
        )
    header = request.headers.get("x-muse-conversation", "").strip()
    system_hash = body.system_hash
    if header:
        hint = ("explicit", header)
    elif body.client_hint:
        hint = ("hint", body.client_hint)
    else:
        first = next((msg for msg in body.messages if msg.role == "user"), body.messages[0])
        hint = ("first_message", digest(first.canonical()))
    legacy_key = digest((fingerprint, hint, "" if header else system_hash, mode, body.model))[:32]
    selected = raw.get("conversation_id")
    metadata = raw.get("metadata")
    if selected is None and body.protocol == "anthropic" and isinstance(metadata, dict):
        selected = metadata.get("conversation_id")
    if not settings.api_conversations_enabled and selected is not None:
        raise _conversations_disabled()
    if selected is None and settings.api_conversations_enabled and header:
        selected = header
    explicit = selected is not None
    if explicit:
        logical_id = conversation_id(selected)
    elif mode == "ephemeral" and settings.api_conversations_enabled:
        logical_id = f"conv_{uuid4().hex}"
    else:
        logical_id = f"conv_{legacy_key}"
    if explicit and mode == "ephemeral":
        mode = "side"
    return TurnTarget(
        conversation_key(fingerprint, logical_id),
        legacy_key if not explicit or header == logical_id else "",
        fingerprint,
        logical_id,
        explicit,
        settings.api_conversations_enabled,
        mode,
        bool(pin or override or body.model.lower() in _MODEL_MODES),
        system_hash,
        _client_label(request, keys),
        _safe_label(body.model, keys, "自定义模型"),
        pin,
    )


def _conversations_disabled() -> CompatError:
    return CompatError("API 会话接口未启用。", 404, "api_conversations_disabled")


def _json_object(raw: str | bytearray) -> dict[str, Any]:
    try:
        body = load_json(raw)
        if isinstance(body, dict):
            return body
    except (ValueError, RecursionError):
        pass
    raise CompatError("请提交有效的 JSON 对象。")


async def _json_body(request: Request, *, optional: bool = False) -> dict[str, Any]:
    too_large = CompatError("请求体超过 20 MiB，请缩短历史或缩小附件。", 413, "request_too_large")
    try:
        if int(request.headers.get("content-length", 0)) > _MAX_BODY_BYTES:
            raise too_large
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_BODY_BYTES:
                raise too_large
            raw.extend(chunk)
        if optional and not raw.strip():
            return {}
    except (ValueError, ClientDisconnect):
        raise CompatError("请提交有效的 JSON 对象。") from None
    return _json_object(raw)


def _error(error: CompatError, protocol: Protocol, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(error.payload(protocol), status_code=error.status, headers=(headers or {}) | error.headers)


async def _prepare(
    engine: CompatEngine, request: Request, raw: dict[str, Any], protocol: Protocol,
    owner: str, keys: list[str], audit: RequestAudit, form: Form | None = None,
) -> tuple[ToolPolicy, TurnTarget, dict[str, str]]:
    settings = engine.settings
    tools_enabled = settings.api_tools_enabled
    files = await FileInputs(engine.files, owner, audit, settings).apply(
        raw, protocol, form, tools_enabled=tools_enabled
    )
    headers: dict[str, str] = {}
    effective = raw
    file_refs = raw.get("muse_files")
    has_tools = (
        raw.get("tools") is not None
        or (isinstance(file_refs, dict) and "tools" in file_refs)
        or (form is not None and b"tools" in form.uploads)
    )
    if not tools_enabled and has_tools:
        choice = raw.get("tool_choice")
        choice = choice.get("type") if isinstance(choice, dict) else choice
        if choice in ("any", "required", "function", "tool"):
            raise CompatError("服务已关闭工具调用，请调整 tool_choice 或联系管理员。", code="tools_not_supported")
        effective = {**raw, "tools": []}
        headers["X-Muse-Tools"] = "disabled"
    body = normalize_request(effective, protocol, files)
    body.model.encode("utf-8")
    validators = compile_tools(body.tools) if tools_enabled and settings.api_tool_validation else {}
    output_validator = None
    if body.response_format.kind == "json_schema" and body.response_format.schema is not None:
        param = (
            "text.format.schema"
            if body.protocol == "responses"
            else "response_format.json_schema.schema"
        )
        output_validator = compile_schema(
            body.response_format.schema,
            param=param,
            message="response_format 的 JSON Schema 无效；请使用 Draft 2020-12 或 Draft 7 及有效的本地引用。",
            code="invalid_response_format",
        )
    policy = ToolPolicy(body, tools_enabled, validators, output_validator)
    target = _target(request, body, raw, settings, owner, keys)
    audit.key, audit.model, audit.mode = target.key, body.model, target.mode
    return policy, target, headers


async def _files(
    engine: CompatEngine, request: Request, owner: str, audit: RequestAudit,
    file_id: str, content: bool,
) -> Response:
    settings = engine.settings
    if not settings.api_files_enabled:
        raise files_disabled()
    files = engine.files
    if request.method == "POST":
        async with files.upload_slot(owner, settings.api_file_total_bytes) as remaining:
            with ExitStack() as temporary:
                form = await read_form(
                    request, settings, owner, remaining, temporary,
                    chat=False, request_limit=_MAX_BODY_BYTES, audit=audit,
                )
                if not form.ordered:
                    raise CompatError("请在 file 字段上传一个文件。", code="invalid_multipart")
                upload = form.ordered[0]
                upload.record.purpose = form.values.get(b"purpose", "user_data")
                if len(upload.record.purpose) > 64:
                    raise CompatError("purpose 最多 64 个字符。", param="purpose")
                await files.put(form.ordered)
                record = upload.record
                audit.file(record.id, record.bytes, record.sha256)
                return JSONResponse(record.public(), headers=_PRIVATE_CACHE)
    if not file_id:
        return JSONResponse(
            {"object": "list", "data": [row.public() for row in await files.list(owner)], "has_more": False},
            headers=_PRIVATE_CACHE,
        )
    if request.method == "DELETE":
        await files.delete(owner, file_id)
        return JSONResponse({"id": file_id, "object": "file", "deleted": True}, headers=_PRIVATE_CACHE)
    record, body = await files.get(owner, file_id, content=content)
    audit.file(record.id, record.bytes, record.sha256)
    if content:
        return Response(body, media_type="text/plain", headers=_PRIVATE_CACHE)
    return JSONResponse(record.public(), headers=_PRIVATE_CACHE)


async def _conversations(
    engine: CompatEngine, request: Request, owner: str, logical_id: str,
) -> Response:
    settings = engine.settings
    if not settings.api_conversations_enabled:
        raise _conversations_disabled()
    if request.method == "POST":
        body = await _json_body(request, optional=True)
        raw_id = body.get("conversation_id")
        logical_id = f"conv_{uuid4().hex}" if raw_id is None else conversation_id(raw_id)
        mode = body.get("mode")
        if mode is not None:
            if mode not in _MODES:
                raise CompatError("mode 请选择 side、main 或 ephemeral。", param="mode")
            mode = "side" if mode == "ephemeral" else mode
        title = body.get("title", "")
        if not isinstance(title, str) or len(title) > 200 or (title and not title.isprintable()):
            raise CompatError("title 须为 200 个字符以内的单行文本。", param="title")
        title.encode("utf-8")
        record = await engine.create_conversation(owner, logical_id, mode, title.strip())
        return JSONResponse(record.public(settings.api_side_idle_hours))
    if not logical_id:
        return JSONResponse(
            {"object": "list", "data": await engine.sessions.for_owner(owner, settings.api_side_idle_hours), "has_more": False}
        )
    logical_id = conversation_id(logical_id)
    try:
        if request.method == "DELETE":
            await engine.delete_conversation(owner, logical_id)
            return JSONResponse({"id": logical_id, "object": "conversation", "deleted": True})
        record = await engine.get_conversation(owner, logical_id)
    except (MuseError, ProxyRequiredError, ProxyValidationError, TimeoutError) as exc:
        raise gateway_error(exc) from None
    return JSONResponse(record.public(settings.api_side_idle_hours))


class _AudioForm:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.fields: dict[str, str] = {}
        self.path: Path | None = None
        self._headers: dict[bytes, bytes] = {}
        self._name = bytearray()
        self._value = bytearray()
        self._part_name = b""
        self._part_file = False
        self._stream = None
        self._extension = ".bin"
        self._bytes = 0
        self.ended = False

    def part_begin(self) -> None:
        self._headers = {}
        self._name.clear()
        self._value.clear()
        self._part_name = b""
        self._part_file = False
        self._stream = None
        self._extension = ".bin"
        self._bytes = 0

    def header_field(self, data: bytes, start: int, end: int) -> None:
        if len(self._name) + end - start > 8192:
            raise CompatError("multipart 表单头过大。", code="invalid_multipart")
        self._name.extend(data[start:end])

    def header_value(self, data: bytes, start: int, end: int) -> None:
        if len(self._value) + end - start > 8192:
            raise CompatError("multipart 表单头过大。", code="invalid_multipart")
        self._value.extend(data[start:end])

    def header_end(self) -> None:
        self._headers[bytes(self._name).lower()] = bytes(self._value)
        self._name.clear()
        self._value.clear()

    def headers_finished(self) -> None:
        disposition, options = parse_options_header(
            self._headers.get(b"content-disposition")
        )
        name = options.get(b"name", b"")
        if disposition != b"form-data" or name not in {b"file", b"model", b"language"}:
            raise CompatError("请提交 file、model、language 表单字段。", code="invalid_multipart")
        self._part_name = name
        filename = options.get(b"filename")
        if name == b"file":
            if filename is None or self.path is not None:
                raise CompatError("请在 file 字段上传一个音频文件。", code="invalid_multipart")
            raw_name = filename.decode("utf-8", errors="replace")
            leaf = re.split(r"[/\\]", raw_name)[-1]
            suffix = Path(leaf).suffix.lower()
            if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                self._extension = suffix
            self.path = self.directory / f"audio{self._extension}"
            self._stream = self.path.open("wb")
            self._part_file = True
        elif filename is not None:
            raise CompatError("model 和 language 须为文本字段。", code="invalid_multipart")

    def part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if self._part_file:
            self._bytes += len(chunk)
            if self._bytes > _AUDIO_MAX_FILE_BYTES:
                raise CompatError("音频文件超过 25 MiB 上限。", 413, "file_too_large")
            assert self._stream is not None
            self._stream.write(chunk)
        else:
            if len(self._value) + len(chunk) > 512:
                raise CompatError("model 或 language 字段过长。", code="invalid_multipart")
            self._value.extend(chunk)

    def part_end(self) -> None:
        if self._part_file:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
            self._part_file = False
            return
        try:
            self.fields[self._part_name.decode("ascii")] = self._value.decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            raise CompatError("表单文本字段须为 UTF-8。", code="invalid_multipart") from None

    def end(self) -> None:
        self.ended = True


async def _read_audio_form(request: Request, directory: Path) -> tuple[Path, str, str]:
    parser = _AudioForm(directory)
    try:
        media, options = parse_options_header(request.headers.get("content-type"))
        boundary = options.get(b"boundary", b"")
        if media.lower() != b"multipart/form-data" or not (1 <= len(boundary) <= 70):
            raise CompatError("请使用 multipart/form-data 上传音频。", code="invalid_multipart")
        multipart = MultipartParser(
            boundary,
            {
                f"on_{name}": getattr(parser, name)
                for name in (
                    "part_begin",
                    "header_field",
                    "header_value",
                    "header_end",
                    "headers_finished",
                    "part_data",
                    "part_end",
                    "end",
                )
            },
        )
        multipart.logger = logging.Logger(__name__, level=logging.CRITICAL + 1)
        received = 0
        limit = _AUDIO_MAX_FILE_BYTES + 1024 * 1024
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                raise CompatError("上传请求体过大。", 413, "request_too_large")
            multipart.write(chunk)
        multipart.finalize()
        if not parser.ended:
            raise CompatError("请提交有效的 multipart/form-data 表单。", code="invalid_multipart")
    except (MultipartParseError, ValueError, ClientDisconnect):
        raise CompatError("请提交有效的 multipart/form-data 表单。", code="invalid_multipart") from None
    finally:
        if parser._stream is not None:
            parser._stream.close()
    if parser.path is None:
        raise CompatError("请在 file 字段上传音频文件。", code="invalid_multipart")
    return (
        parser.path,
        parser.fields.get("model", ""),
        parser.fields.get("language", ""),
    )


def missing_route(path: str) -> JSONResponse:
    protocol: Protocol = "anthropic" if path.partition("/")[0] == "messages" else "openai"
    return _error(CompatError("接口不存在。", 404), protocol)


async def _stream(
    renderer: WireResponse, started: TurnReady, task: asyncio.Task[CompatResult]
) -> AsyncIterator[str]:
    yield renderer.opening(started.input_tokens)
    while not task.done():
        finished, _ = await asyncio.wait({task}, timeout=_KEEP_ALIVE_SECONDS)
        if not finished:
            yield renderer.keep_alive()
    try:
        result = await asyncio.shield(task)
    except CompatError as exc:
        yield renderer.error(exc)
        return
    for chunk in renderer.completion(result):
        yield chunk


def public_router(
    engine: CompatEngine,
    created: datetime,
    resolve: Callable[[str], Any] | None = None,
    *,
    stt: STTClient | None = None,
    tts: TTSClient | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1")
    root = engine
    settings = engine.settings
    models = {
        info["id"]: {
            "id": info["id"],
            "object": "model",
            "created": int(created.timestamp()),
            "owned_by": "muse-connect",
            "type": "model",
            "lifecycle": "active",
            "display_name": info["id"],
            "created_at": created.astimezone(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
        }
        for info in _MODELS
    }

    async def serve(
        request: Request,
        protocol: Protocol,
        action: Literal["models", "model", "count", "turn", "files", "content", "conversations"] = "turn",
        resource_id: str = "",
    ) -> Response:
        engine = root
        audit = None
        delegated = False
        failed = True
        headers: dict[str, str] = {}
        lease_stack = AsyncExitStack()
        try:
            keys = _api_keys(settings)
            if settings.admin_token:
                keys.append(settings.admin_token)
            fingerprint = _authorize(request, settings, keys)
            root.admit(fingerprint)
            if resolve and action not in ("models", "model", "count"):
                resolved = resolve(fingerprint)
                if hasattr(resolved, "__aenter__"):
                    engine = await lease_stack.enter_async_context(resolved)
                else:
                    engine = await resolved
            audit = engine.begin(protocol)
            audit.authorized = True
            if action == "models":
                failed = False
                return JSONResponse(
                    {
                        "object": "list",
                        "data": list(models.values()),
                        "has_more": False,
                        "first_id": next(iter(models)),
                        "last_id": next(reversed(models)),
                    }
                )
            if action == "model":
                if resource_id not in models:
                    raise CompatError("模型不存在。", 404, "model_not_found")
                audit.model = resource_id
                failed = False
                return JSONResponse(models[resource_id])
            if action in ("files", "content"):
                response = await _files(engine, request, fingerprint, audit, resource_id, action == "content")
                failed = False
                return response
            if action == "conversations":
                response = await _conversations(engine, request, fingerprint, resource_id)
                failed = False
                return response
            if action == "turn" and is_multipart(request):
                if not settings.api_files_enabled:
                    raise files_disabled()
                async with engine.files.upload_slot(fingerprint, settings.api_file_total_bytes) as remaining:
                    with ExitStack() as temporary:
                        form = await read_form(
                            request, settings, fingerprint, remaining, temporary,
                            chat=True, request_limit=_MAX_BODY_BYTES, audit=audit,
                        )
                        raw = _json_object(form.values[b"request"]) if b"request" in form.values else {}
                        raw.setdefault("model", "muse")
                        store = form.values.get(b"store", "false").strip().lower()
                        if store not in {"true", "false"}:
                            raise CompatError("store 须为 true 或 false。", param="store")
                        policy, target, headers = await _prepare(
                            engine, request, raw, protocol, fingerprint, keys, audit, form,
                        )
                        if store == "true" and form.ordered:
                            await engine.files.put(form.ordered)
                            headers["X-Muse-File-Ids"] = ",".join(row.record.id for row in form.ordered)
            else:
                policy, target, headers = await _prepare(
                    engine, request, await _json_body(request), protocol, fingerprint, keys, audit,
                )
            body = policy.request
            if action == "count":
                audit.input_tokens = Transcript(body, policy).input_tokens()
                failed = False
                return JSONResponse({"input_tokens": audit.input_tokens}, headers=headers)

            ready, task = engine.start(policy, target, audit)
            delegated = True
            started = await asyncio.shield(ready)
            renderer = WireResponse(body, started.conversation_id if started is not None else None)
            if started is not None:
                headers.update(started.headers)
            if body.stream and started is not None:
                return StreamingResponse(
                    _stream(renderer, started, task),
                    media_type="text/event-stream",
                    headers={
                        **headers,
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                    },
                )
            result = await asyncio.shield(task)
            return JSONResponse(renderer.json(result), headers=headers)
        except CompatError as exc:
            return _error(exc, protocol, headers)
        except (ValueError, RecursionError):
            return _error(CompatError("请检查消息与工具定义中的字符或 JSON 数值。"), protocol, headers)
        except (MuseError, ProxyRequiredError, ProxyValidationError, TimeoutError) as exc:
            return _error(gateway_error(exc), protocol, headers)
        except Exception:
            redacted_log(_LOG, logging.ERROR, "兼容 API 请求处理失败。", protocol)
            return _error(CompatError("兼容 API 处理失败，请检查服务状态。", 500), protocol, headers)
        finally:
            try:
                if not delegated:
                    await engine.finish(audit or engine.begin(protocol), failed)
            finally:
                await lease_stack.aclose()

    @router.get("/models")
    async def list_models(request: Request) -> Response:
        return await serve(request, "openai", "models")

    @router.get("/models/{model_id}")
    async def get_model(request: Request, model_id: str) -> Response:
        return await serve(request, "openai", "model", model_id)

    @router.post("/chat/completions")
    async def chat(request: Request) -> Response:
        return await serve(request, "openai")

    @router.post("/messages")
    async def messages(request: Request) -> Response:
        return await serve(request, "anthropic")

    @router.post("/messages/count_tokens")
    async def count_tokens(request: Request) -> Response:
        return await serve(request, "anthropic", "count")

    @router.post("/responses")
    async def responses(request: Request) -> Response:
        return await serve(request, "responses")

    @router.api_route("/files", methods=["GET", "POST"])
    async def files(request: Request) -> Response:
        return await serve(request, "openai", "files")

    @router.api_route("/files/{file_id}", methods=["GET", "DELETE"])
    async def file(request: Request, file_id: str) -> Response:
        return await serve(request, "openai", "files", file_id)

    @router.get("/files/{file_id}/content")
    async def file_content(request: Request, file_id: str) -> Response:
        return await serve(request, "openai", "content", file_id)

    @router.api_route("/conversations", methods=["GET", "POST"])
    async def conversations(request: Request) -> Response:
        return await serve(request, "openai", "conversations")

    @router.api_route("/conversations/{logical_id}", methods=["GET", "DELETE"])
    async def conversation(request: Request, logical_id: str) -> Response:
        return await serve(request, "openai", "conversations", logical_id)

    def audio_authorize(request: Request) -> str:
        keys = _api_keys(settings)
        if settings.admin_token:
            keys.append(settings.admin_token)
        fingerprint = _authorize(request, settings, keys)
        root.admit(fingerprint)
        return fingerprint

    async def transcribe_audio(
        audio: STTClient, path: Path, model: str, language: str
    ) -> str:
        payload = {"model": model or None, "language": language or None}
        try:
            parameters = inspect.signature(audio.transcribe).parameters
        except (TypeError, ValueError):
            parameters = {}
        if any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()):
            kwargs = payload
        else:
            kwargs = {key: value for key, value in payload.items() if key in parameters}
        return await audio.transcribe(path, **kwargs)

    @router.post("/audio/transcriptions")
    async def transcriptions(request: Request) -> Response:
        try:
            audio_authorize(request)
            if stt is None or not stt.is_configured():
                raise CompatError("语音转写服务未配置。", 503, "stt_not_configured")
            if not is_multipart(request):
                raise CompatError(
                    "请使用 multipart/form-data 上传音频。", code="invalid_multipart"
                )
            with TemporaryDirectory(prefix="muse-stt-") as directory:
                path, model, language = await _read_audio_form(request, Path(directory))
                try:
                    text = await transcribe_audio(stt, path, model, language)
                except CompatError:
                    raise
                except (RuntimeError, OSError, ValueError, httpx.HTTPError):
                    raise CompatError("语音转写失败，请稍后重试。", 502, "stt_failed") from None
            return JSONResponse({"text": text}, headers=_PRIVATE_CACHE)
        except CompatError as exc:
            return _error(exc, "openai")

    @router.post("/audio/speech")
    async def speech(request: Request) -> Response:
        try:
            audio_authorize(request)
            if tts is None or not tts.is_configured():
                raise CompatError("语音合成服务未配置。", 503, "tts_not_configured")
            body = await _json_body(request)
            text = body.get("input")
            if not isinstance(text, str) or not text.strip():
                raise CompatError("请填写 input。", code="invalid_input", param="input")
            if len(text) > _AUDIO_MAX_INPUT_CHARS:
                raise CompatError(
                    "input 最多 4096 个字符。", code="invalid_input", param="input"
                )
            model = body.get("model")
            if model is not None and (not isinstance(model, str) or len(model) > 200):
                raise CompatError(
                    "model 须为 200 个字符以内的字符串。",
                    code="invalid_model",
                    param="model",
                )
            voice = body.get("voice")
            if voice is not None and (
                not isinstance(voice, str) or len(voice) > 200 or "\x00" in voice
            ):
                raise CompatError(
                    "voice 须为 200 个字符以内的字符串。",
                    code="invalid_voice",
                    param="voice",
                )
            fmt = body.get("response_format", "mp3")
            if not isinstance(fmt, str) or fmt.lower() not in _AUDIO_FORMATS:
                raise CompatError(
                    "response_format 仅支持 mp3、ogg 或 wav。",
                    code="invalid_response_format",
                    param="response_format",
                )
            fmt = fmt.lower()
            with TemporaryDirectory(prefix="muse-tts-") as directory:
                try:
                    path = await tts.synthesize(
                        text, Path(directory), voice=voice or None, fmt=fmt
                    )
                except CompatError:
                    raise
                except ValueError:
                    raise CompatError(
                        "input 不包含可合成文本。", code="invalid_input", param="input"
                    ) from None
                except (RuntimeError, OSError, httpx.HTTPError):
                    raise CompatError("语音合成失败，请稍后重试。", 502, "tts_failed") from None
                data = await asyncio.to_thread(path.read_bytes)
            media_type = _AUDIO_FORMATS[fmt][0]
            suffix = path.suffix.lower()
            for mime, expected in (
                ("audio/mpeg", ".mp3"),
                ("audio/ogg", ".ogg"),
                ("audio/wav", ".wav"),
            ):
                if suffix == expected:
                    media_type = mime
                    break
            return Response(data, media_type=media_type, headers=_PRIVATE_CACHE)
        except CompatError as exc:
            return _error(exc, "openai")

    @router.api_route(
        "/{path:path}",
        methods=["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def unknown(path: str) -> JSONResponse:
        return missing_route(path)

    return router


def admin_router(
    engine: CompatEngine,
    resolve: Callable[[Request], Any] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/compat")
    root = engine
    settings = engine.settings

    @asynccontextmanager
    async def selected(request: Request):
        if resolve is None:
            yield root
            return
        resolved = resolve(request)
        if hasattr(resolved, "__aenter__"):
            async with resolved as selected_engine:
                yield selected_engine
        else:
            yield await resolved

    @router.get("/status")
    async def status(
        request: Request,
        page: int | None = Query(default=None, ge=1),
        page_size: int = Query(default=10, ge=1, le=100),
    ) -> dict[str, Any]:
        async with selected(request) as engine:
            return await _status_payload(engine, root, request, page, page_size)

    async def _status_payload(
        engine: CompatEngine,
        root_engine: CompatEngine,
        _request: Request,
        page: int | None,
        page_size: int,
    ) -> dict[str, Any]:
        files = await engine.files.list()
        all_sessions = await engine.sessions.visible()
        total = len(all_sessions)
        if page is not None:
            total_pages = max(1, (total + page_size - 1) // page_size)
            safe_page = min(page, total_pages)
            start = (safe_page - 1) * page_size
            sessions_page = all_sessions[start : start + page_size]
        else:
            total_pages = 1
            safe_page = 1
            sessions_page = all_sessions
        payload: dict[str, Any] = {
            "enabled": settings.api_enabled,
            "default_mode": settings.api_default_mode,
            "tools_enabled": settings.api_tools_enabled,
            "keys_configured": bool(_api_keys(settings)),
            "admin_token_configured": bool(settings.admin_token),
            "models": _MODELS,
            "endpoints": _ENDPOINTS,
            "sessions": sessions_page,
            "files": {"count": len(files), "bytes": sum(record.bytes for record in files)},
            "stats": {
                "requests_total": engine.requests_total,
                "active_requests": engine.active_requests,
                "errors_total": engine.errors_total,
                "rate_limited_total": root_engine.rate_limited_total,
                "retried_total": engine.retried_total,
            },
        }
        if page is not None:
            payload.update(
                {
                    "sessions_total": total,
                    "sessions_page": safe_page,
                    "sessions_page_size": page_size,
                    "sessions_total_pages": total_pages,
                }
            )
        return payload

    @router.delete("/sessions/{conversation_key}", response_model=None)
    async def delete(conversation_key: str, request: Request) -> dict[str, Any] | JSONResponse:
        async with selected(request) as engine:
            try:
                removed = await engine.sessions.delete(
                    conversation_key, settings.api_lock_timeout_sec
                )
            except CompatError as exc:
                return JSONResponse(
                    {"detail": str(exc), "muse_action": exc.action}, status_code=exc.status
                )
            except (MuseError, ProxyRequiredError, ProxyValidationError, TimeoutError) as exc:
                error = gateway_error(exc)
                return JSONResponse(
                    {"detail": str(error), "muse_action": error.action}, status_code=error.status
                )
            return {"ok": True, "removed": removed, "conversation_key": conversation_key}

    @router.post("/cleanup", response_model=None)
    async def cleanup(request: Request) -> dict[str, Any] | JSONResponse:
        async with selected(request) as engine:
            try:
                body = await _json_body(request, optional=True)
                all_sessions = body.get("all", False)
                if not isinstance(all_sessions, bool):
                    raise CompatError("all 须为布尔值。")
            except CompatError as exc:
                return JSONResponse(
                    {"detail": str(exc), "muse_action": exc.action}, status_code=exc.status
                )
            removed = await engine.sessions.cleanup(
                settings.api_side_idle_hours, all_sessions=all_sessions
            )
            return {
                "ok": True,
                "removed": removed,
                "files_removed": await engine.files.cleanup(),
            }

    return router
