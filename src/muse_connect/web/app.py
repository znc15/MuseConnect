"""FastAPI console, activity stream, and OneBot reverse WebSocket."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile

from muse_connect import __version__
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    MuseMailInfo,
    MuseMessage,
    MuseOverviewInfo,
    MuseReply,
    utc_now,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError
from muse_connect.proxy import (
    ProxyManager,
    ProxyRequiredError,
    ProxyUpdateRequest,
    ProxyValidationError,
)
from muse_connect.store import StateStore
from muse_connect.web.auth import token_matches, verify_admin_request

if TYPE_CHECKING:
    from muse_connect.channels.onebot_v11 import OneBotV11Adapter
    from muse_connect.media.stt import STTClient
    from muse_connect.media.tts import TTSClient
    from muse_connect.muse.mock import MockMuseGateway
    from muse_connect.muse.watcher import MuseWatcher

_HEARTBEAT_SECONDS = 15.0
_UPLOAD_KINDS = {
    "image": AttachmentKind.IMAGE,
    "audio": AttachmentKind.AUDIO,
    "video": AttachmentKind.VIDEO,
}


@dataclass
class AppContext:
    settings: Settings
    store: StateStore
    muse: MuseClient
    channels: ChannelRegistry
    router: MessageRouter
    watcher: MuseWatcher
    stt: STTClient | None = None
    tts: TTSClient | None = None
    onebot_adapter: OneBotV11Adapter | None = None
    proxy_manager: ProxyManager | None = None
    started_at: datetime = field(default_factory=utc_now)


class _TokenRequest(BaseModel):
    token: str


class _CookieRequest(BaseModel):
    cookie: str


class _CreateChatRequest(BaseModel):
    title: str


class _SendRequest(BaseModel):
    text: str = ""
    session_id: str | None = None


class _DecisionRequest(BaseModel):
    decision: str


class _MockRequest(BaseModel):
    kind: Literal["proactive", "approval"]
    title: str = ""
    text: str = ""


def _path_inside(directory: Path, child: str) -> Path:
    try:
        path = (directory / child).resolve()
        if path.is_relative_to(directory):
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    raise HTTPException(404, "文件不存在。")


def _attachment_json(attachment: Attachment, media_dir: Path) -> dict[str, Any]:
    url = attachment.url
    if attachment.local_path:
        try:
            path = Path(attachment.local_path).resolve()
            if path.parent == media_dir:
                url = "/api/media/" + quote(path.name, safe="")
        except (OSError, RuntimeError, ValueError):
            pass
    return {
        "kind": attachment.kind,
        "filename": attachment.filename,
        "mime_type": attachment.mime_type,
        "url": url,
    }


def _message_json(message: MuseMessage, media_dir: Path) -> dict[str, Any]:
    data = message.model_dump(mode="json", exclude={"raw", "attachments"})
    data["attachments"] = [_attachment_json(a, media_dir) for a in message.attachments]
    return data


def _reply_json(reply: MuseReply, media_dir: Path) -> dict[str, Any]:
    data = reply.model_dump(mode="json", exclude={"messages", "attachments"})
    data["messages"] = [_message_json(message, media_dir) for message in reply.messages]
    data["attachments"] = [_attachment_json(a, media_dir) for a in reply.attachments]
    return data


def _save_uploads(files: list[UploadFile], directory: Path) -> list[Attachment]:
    directory.mkdir(parents=True, exist_ok=True)
    attachments = []
    written = []
    try:
        for file in files:
            filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1] or "attachment"
            suffix = Path(filename).suffix.lower()
            suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) else ""
            guessed_type = mimetypes.guess_type(filename)[0]
            mime_type = file.content_type or guessed_type or "application/octet-stream"
            kind = _UPLOAD_KINDS.get(mime_type.partition("/")[0], AttachmentKind.FILE)
            destination = directory / f"{uuid4().hex}{suffix}"
            with destination.open("xb") as output:
                written.append(destination)
                shutil.copyfileobj(file.file, output)
            attachments.append(
                Attachment(
                    kind=kind,
                    filename=filename,
                    mime_type=mime_type,
                    local_path=str(destination),
                    size_bytes=file.size,
                )
            )
    except OSError:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return attachments


async def _read_send(request: Request, directory: Path) -> tuple[_SendRequest, list[Attachment]]:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    try:
        if content_type == "application/json":
            body = _SendRequest.model_validate(await request.json())
            if not body.text.strip():
                raise HTTPException(400, "请输入消息或添加附件。")
            return body, []
        if content_type == "multipart/form-data":
            async with request.form() as form:
                body = _SendRequest.model_validate(
                    {"text": form.get("text", ""), "session_id": form.get("session_id")}
                )
                files = form.getlist("files")
                if any(not isinstance(file, UploadFile) for file in files):
                    raise HTTPException(400, "请选择要上传的文件。")
                if not body.text.strip() and not files:
                    raise HTTPException(400, "请输入消息或添加附件。")
                saved = await run_in_threadpool(_save_uploads, files, directory) if files else []
                return body, saved
    except (ValidationError, ValueError) as exc:
        raise HTTPException(400, "请检查消息内容和会话 ID。") from exc
    raise HTTPException(415, "请使用 application/json 或 multipart/form-data 提交消息。")


async def _read_proxy_update(
    request: Request, *, optional: bool = False
) -> ProxyUpdateRequest | None:
    try:
        body = await request.body()
        data = json.loads(body) if body.strip() else None
        if optional and (data is None or data == {}):
            return None
        return ProxyUpdateRequest.model_validate(data)
    except ValueError:
        # Request validation errors may include the input, including proxy credentials.
        raise HTTPException(400, "请检查代理配置字段。") from None


async def _activity_stream(store: StateStore) -> AsyncIterator[str]:
    queue = store.subscribe_activities()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HEARTBEAT_SECONDS
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                yield "event: ping\ndata: {}\n\n"
                deadline = loop.time() + _HEARTBEAT_SECONDS
                continue
            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                continue
            yield f"event: activity\ndata: {event.model_dump_json()}\n\n"
    finally:
        store.unsubscribe_activities(queue)


def create_app(
    context: AppContext,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    app = FastAPI(
        title="MuseConnect",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.context = context
    settings = context.settings
    proxy_manager = context.proxy_manager or ProxyManager(settings)
    context.proxy_manager = proxy_manager
    static_override = os.environ.get("MUSE_CONNECT_STATIC_DIR")
    static_dir = (
        Path(static_override) if static_override else Path(__file__).with_name("static")
    ).resolve()

    def require_admin(request: Request) -> None:
        verify_admin_request(request, settings)

    def require_stream_admin(request: Request) -> None:
        verify_admin_request(request, settings, allow_query_token=True)

    api = APIRouter(prefix="/api", dependencies=[Depends(require_admin)])

    @app.exception_handler(MuseAuthError)
    async def auth_error(_request: Request, _exc: MuseAuthError) -> JSONResponse:
        return JSONResponse(
            {"detail": "Muse Cookie 已失效或未配置，请更新 hatch_sess。"}, status_code=401
        )

    @app.exception_handler(MuseError)
    async def gateway_error(_request: Request, exc: MuseError) -> JSONResponse:
        detail = (
            str(exc.__cause__)
            if isinstance(exc.__cause__, ProxyRequiredError)
            else "Muse 请求失败，请检查网关连接后重试。"
        )
        return JSONResponse({"detail": detail}, status_code=502)

    @app.exception_handler(ProxyRequiredError)
    async def proxy_required(_request: Request, exc: ProxyRequiredError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.get("/healthz")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "mock_mode": settings.muse_connect_mock,
            "auth_required": bool(settings.admin_token),
        }

    @app.post("/api/auth/verify")
    async def verify(request: Request, body: _TokenRequest) -> dict[str, bool]:
        if settings.admin_token:
            if not token_matches(body.token, settings.admin_token):
                raise HTTPException(401, "Invalid admin token")
        else:
            verify_admin_request(request, settings)
        return {"ok": True, "auth_required": bool(settings.admin_token)}

    def channel_statuses() -> list[ChannelStatus]:
        statuses = {status.channel: status for status in context.channels.statuses()}
        return [
            statuses[channel]
            if channel in statuses
            else ChannelStatus(
                channel=channel,
                enabled=enabled,
                detail="Adapter unavailable" if enabled else "Disabled",
            )
            for channel, enabled in (
                (ChannelType.QQ, settings.onebot_enabled),
                (ChannelType.TELEGRAM, settings.telegram_enabled),
            )
        ]

    def media_status() -> dict[str, Any]:
        return {
            "stt_configured": context.stt is not None and context.stt.is_configured(),
            "stt_model": settings.stt_model,
            "tts_voice": settings.tts_voice,
            "tts_default_mode": settings.tts_default_mode,
            "ffmpeg_available": shutil.which("ffmpeg") is not None,
        }

    @api.get("/status")
    async def status() -> dict[str, Any]:
        gateway = await context.muse.get_status()
        approvals = []
        if gateway.authenticated:
            try:
                approvals = await context.muse.list_pending_approvals()
            except MuseError:
                approvals = []
        return {
            "version": __version__,
            "mock_mode": settings.muse_connect_mock,
            "gateway": gateway,
            "channels": channel_statuses(),
            "media": media_status(),
            "push_targets": settings.push_targets,
            "proxy_configured": proxy_manager.is_configured,
            "proxy": proxy_manager.summary().model_dump(mode="json"),
            "pending_approvals_count": len(approvals),
            "active_bindings_count": len(await context.store.list_bindings()),
        }

    @api.get("/info/overview")
    async def info_overview() -> dict[str, Any]:
        gateway = await context.muse.get_status()
        muse = MuseOverviewInfo()
        if gateway.authenticated:
            try:
                muse = await context.muse.get_overview_info()
            except MuseError:
                pass
            # The request may have filled in the identity or detected an expired cookie.
            gateway = await context.muse.get_status()
        bindings = await context.store.list_bindings()
        return {
            "version": __version__,
            "mock_mode": settings.muse_connect_mock,
            "started_at": context.started_at.isoformat().replace("+00:00", "Z"),
            "uptime_sec": max(0, int((utc_now() - context.started_at).total_seconds())),
            "gateway": gateway,
            "muse": muse,
            "channels": channel_statuses(),
            "proxy": proxy_manager.summary().model_dump(mode="json"),
            "media": media_status(),
            "active_bindings_count": len(bindings),
            "bindings": bindings,
        }

    @api.get("/info/tasks")
    async def info_tasks() -> dict[str, Any]:
        return {"tasks": await context.muse.list_tasks()}

    @api.get("/info/goals")
    async def info_goals() -> dict[str, Any]:
        return {"goals": await context.muse.list_goals()}

    @api.get("/info/mail")
    async def info_mail(limit: int = Query(10, ge=1, le=50)) -> MuseMailInfo:
        return await context.muse.get_mail_info(limit=limit)

    @api.get("/info/connectors")
    async def info_connectors(connected_only: bool = Query(True)) -> dict[str, Any]:
        return {"connectors": await context.muse.list_connectors(connected_only=connected_only)}

    @api.get("/info/activity")
    async def info_activity(limit: int = Query(15, ge=1, le=50)) -> dict[str, Any]:
        return {"activities": await context.muse.list_cloud_activity(limit=limit)}

    @api.get("/info/files")
    async def info_files(
        session_id: str | None = None, limit: int = Query(20, ge=1, le=100)
    ) -> dict[str, Any]:
        session_id = session_id or None
        return {
            "session_id": session_id,
            "files": await context.muse.list_session_files(session_id=session_id, limit=limit),
        }

    @api.get("/info/search")
    async def info_search(
        q: str = Query(""),
        session_id: str | None = None,
        limit: int = Query(15, ge=1, le=50),
    ) -> dict[str, Any]:
        query = q.strip()
        if not query:
            raise HTTPException(400, "请输入搜索关键词。")
        session_id = session_id or None
        return {
            "query": query,
            "session_id": session_id,
            "hits": await context.muse.search_messages(query, session_id=session_id, limit=limit),
        }

    @api.get("/proxy")
    async def get_proxy() -> dict[str, Any]:
        return proxy_manager.to_view().model_dump(mode="json")

    @api.put("/proxy")
    async def update_proxy(request: Request) -> dict[str, Any]:
        payload = await _read_proxy_update(request)
        assert payload is not None
        try:
            view = await proxy_manager.update(context.store, payload)
        except ProxyValidationError as exc:
            raise HTTPException(400, str(exc)) from None
        details = [
            f"全局代理：{view.default_proxy_masked or '未配置'}",
            f"仅走代理：{'开启' if view.proxy_only else '关闭'}",
            *(
                f"{scope}：{rule.url_masked}"
                for scope, rule in view.services.items()
                if rule.mode == "custom"
            ),
        ]
        await context.store.record_activity(
            kind="network",
            title="已更新网络代理配置",
            detail=" · ".join(details),
            channel="web",
        )
        return {"ok": True, "proxy": view.model_dump(mode="json")}

    @api.post("/proxy/reset")
    async def reset_proxy() -> dict[str, Any]:
        view = await proxy_manager.reset_to_env(context.store)
        await context.store.record_activity(
            kind="network", title="已恢复环境变量代理默认配置", channel="web"
        )
        return {"ok": True, "proxy": view.model_dump(mode="json")}

    @api.post("/proxy/test")
    async def test_proxy(request: Request) -> dict[str, Any]:
        candidate = await _read_proxy_update(request, optional=True)
        try:
            result = await proxy_manager.test_connectivity(candidate)
        except ProxyValidationError as exc:
            raise HTTPException(400, str(exc)) from None
        return result.model_dump(mode="json")

    @api.post("/cookie")
    async def update_cookie(body: _CookieRequest) -> dict[str, Any]:
        if not body.cookie.strip():
            raise HTTPException(400, "请输入包含 hatch_sess 的 Muse Cookie。")
        try:
            gateway = await context.muse.update_cookie(body.cookie)
        except ValueError as exc:
            raise HTTPException(400, "Cookie 格式有误，请检查 hatch_sess。") from exc
        except MuseAuthError:
            raise
        except MuseError as exc:
            if isinstance(exc.__cause__, ProxyRequiredError):
                raise HTTPException(400, str(exc.__cause__)) from None
            raise HTTPException(400, "Muse Cookie 验证失败，请检查网络连接后重试。") from exc
        if not gateway.authenticated:
            raise MuseAuthError("Muse Cookie validation failed")
        await context.store.record_activity(
            level="success", kind="auth", title="Muse Cookie 已更新", channel="web"
        )
        return {"ok": True, "gateway": gateway}

    @api.get("/chats")
    async def chats() -> dict[str, Any]:
        return {
            "sessions": await context.muse.list_sessions(),
            "bindings": await context.store.list_bindings(),
        }

    @api.post("/chats")
    async def create_chat(body: _CreateChatRequest) -> dict[str, Any]:
        return {"session": await context.muse.create_session(body.title)}

    @api.get("/chats/messages")
    async def messages(
        session_id: str | None = None, limit: int = Query(40, ge=1)
    ) -> dict[str, Any]:
        session_id = session_id or None
        history = await context.muse.get_history(session_id=session_id, limit=limit)
        media_dir = settings.media_dir.resolve()
        return {
            "session_id": session_id,
            "messages": [_message_json(message, media_dir) for message in history],
        }

    @api.post("/chat/send")
    async def send_chat(request: Request) -> dict[str, Any]:
        body, attachments = await _read_send(request, settings.media_dir)
        reply = await context.router.send_from_web(
            body.text,
            session_id=body.session_id or None,
            attachments=attachments or None,
        )
        return {"reply": _reply_json(reply, settings.media_dir.resolve())}

    @api.get("/approvals")
    async def approvals() -> dict[str, Any]:
        return {"approvals": await context.muse.list_pending_approvals()}

    @api.post("/approvals/{approval_id}/decide")
    async def decide_approval(approval_id: str, body: _DecisionRequest) -> dict[str, Any]:
        if not body.decision.strip():
            raise HTTPException(400, "请选择审批决定。")
        approval = await context.router.decide_approval(
            approval_id, body.decision, channel=ChannelType.WEB
        )
        return {"approval": approval}

    @api.get("/activities")
    async def activities(limit: int = Query(100, ge=1)) -> dict[str, Any]:
        return {"activities": await context.store.list_activities(limit)}

    @app.get("/api/events", dependencies=[Depends(require_stream_admin)])
    async def events() -> StreamingResponse:
        return StreamingResponse(
            _activity_stream(context.store),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/api/media/{filename}", dependencies=[Depends(require_stream_admin)])
    async def media(filename: str) -> FileResponse:
        path = _path_inside(settings.media_dir.resolve(), filename)
        if not path.is_file():
            raise HTTPException(404, "文件不存在。")
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        inline = (
            mime_type.startswith(("image/", "audio/", "video/")) and mime_type != "image/svg+xml"
        )
        return FileResponse(
            path,
            media_type=mime_type,
            filename=path.name,
            content_disposition_type="inline" if inline else "attachment",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    @api.post("/mock/trigger")
    async def mock_trigger(body: _MockRequest) -> dict[str, bool]:
        if not settings.muse_connect_mock:
            raise HTTPException(404, "模拟模式未启用。")
        muse = cast("MockMuseGateway", context.muse)
        if body.kind == "proactive":
            muse.enqueue_proactive_message(body.text)
        else:
            muse.enqueue_approval(body.title, body.text)
        await context.watcher.poll_once()
        return {"ok": True}

    @app.websocket("/onebot/v11/ws")
    async def reverse_ws(websocket: WebSocket) -> None:
        if context.onebot_adapter is None:
            await websocket.close(code=1008)
            return
        await context.onebot_adapter.handle_reverse_ws(websocket)

    app.include_router(api)

    @app.get("/{path:path}", include_in_schema=False, response_model=None)
    async def spa(path: str) -> FileResponse | HTMLResponse:
        if path.partition("/")[0] in {"api", "onebot"}:
            raise HTTPException(404, "接口不存在。")
        candidate = _path_inside(static_dir, path)
        if candidate.is_file():
            return FileResponse(candidate)
        index = _path_inside(static_dir, "index.html")
        if index.is_file():
            if path.startswith("assets/"):
                raise HTTPException(404, "文件不存在。")
            return FileResponse(index)
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>MuseConnect</title>'
            "<h1>Web 控制台尚未构建</h1><p>请构建 web/ 前端，或使用包含前端的 Docker 镜像。</p></html>"
        )

    return app
