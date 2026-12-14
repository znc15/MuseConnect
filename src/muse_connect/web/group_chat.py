"""Admin-only group chat HTTP API and event stream."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from muse_connect.config import Settings
from muse_connect.core.group_chat import GroupChatManager, GroupSettings, MemberSettings
from muse_connect.core.maintenance import save_uploads_checked
from muse_connect.core.push import normalize_push_route, parse_thread_id_from_conversation_key
from muse_connect.models import IM_CHANNELS, Attachment

if TYPE_CHECKING:
    from muse_connect.web.accounts import AccountManager

_MAX_BYTES = 50 * 1024 * 1024
_HEARTBEAT_SECONDS = 15


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = ""
    mentioned_member_ids: list[str] = Field(default_factory=list)


class _Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    binding_ids: list[str] | None = None


async def _read_message(
    request: Request, directory: Path, settings: Settings
) -> tuple[_Message, list[Attachment]]:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    try:
        if content_type == "application/json":
            return _Message.model_validate(await request.json()), []
        if content_type == "multipart/form-data":
            async with request.form(max_files=settings.upload_max_files + 10) as form:
                ids = form.getlist("mentioned_member_ids")
                if len(ids) == 1 and isinstance(ids[0], str):
                    raw = ids[0].strip()
                    ids = (
                        json.loads(raw)
                        if raw.startswith("[")
                        else [s.strip() for s in raw.split(",") if s.strip()]
                    )
                body = _Message(text=form.get("text", ""), mentioned_member_ids=ids)
                files = form.getlist("files")
                if any(not isinstance(file, UploadFile) for file in files):
                    raise HTTPException(400, "请选择要上传的文件。")
                if not files:
                    return body, []
                return body, await run_in_threadpool(
                    save_uploads_checked,
                    files,
                    directory,
                    max_file_bytes=min(settings.upload_max_file_bytes, _MAX_BYTES),
                    max_files=settings.upload_max_files,
                )
    except ValueError as exc:
        raise HTTPException(400, "请检查消息内容和提及的成员。") from exc
    raise HTTPException(415, "请使用 application/json 或 multipart/form-data 提交消息。")


async def _stream(manager: GroupChatManager, group_id: str) -> AsyncIterator[str]:
    queue = manager.subscribe(group_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HEARTBEAT_SECONDS
    try:
        while True:
            if loop.time() >= deadline:
                yield "event: ping\ndata: {}\n\n"
                deadline = loop.time() + _HEARTBEAT_SECONDS
                continue
            try:
                async with asyncio.timeout_at(deadline):
                    event = await queue.get()
            except TimeoutError:
                continue
            yield f"event: group_event\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if event.get("deleted"):
                return
    finally:
        manager.unsubscribe(group_id, queue)


def create_group_chat_router(
    manager: GroupChatManager,
    accounts: AccountManager,
    settings: Settings,
    require_admin: Callable,
    require_stream_admin: Callable,
) -> APIRouter:
    """Mount directly on the FastAPI app; the stream has its own authentication."""
    router = APIRouter()
    api = APIRouter(prefix="/api/groups", dependencies=[Depends(require_admin)])

    @api.get("")
    async def groups(include_archived: bool = False):
        return {"groups": await manager.list_groups(include_archived)}

    @api.post("")
    async def create(body: GroupSettings):
        return {"group": await manager.create_group(body)}

    @api.get("/{group_id}")
    async def get(group_id: str):
        return {"group": await manager.get_group(group_id)}

    @api.patch("/{group_id}")
    async def update(group_id: str, body: dict):
        return {"group": await manager.update_group(group_id, body)}

    @api.delete("/{group_id}")
    async def delete(group_id: str):
        await manager.delete_group(group_id)
        return {"ok": True, "group_id": group_id}

    @api.post("/{group_id}/members")
    async def add_member(group_id: str, body: MemberSettings):
        group = await manager.add_member(group_id, body)
        member = next(m for m in group.members if m.account_id == body.account_id)
        return {"member": member, "group": group}

    @api.patch("/{group_id}/members/{member_id}")
    async def update_member(group_id: str, member_id: str, body: dict):
        group = await manager.update_member(group_id, member_id, body)
        return {
            "member": next(m for m in group.members if m.member_id == member_id),
            "group": group,
        }

    @api.delete("/{group_id}/members/{member_id}")
    async def remove_member(group_id: str, member_id: str):
        return {"ok": True, "group": await manager.remove_member(group_id, member_id)}

    @api.get("/{group_id}/messages")
    async def messages(
        group_id: str,
        limit: int = Query(60, ge=1, le=200),
        before_id: int | None = Query(None, gt=0),
    ):
        return await manager.messages(group_id, limit, before_id)

    @api.post("/{group_id}/messages")
    async def send(group_id: str, request: Request):
        body, files = await _read_message(request, settings.media_dir, settings)
        try:
            return await manager.send_message(group_id, body.text, body.mentioned_member_ids, files)
        except HTTPException:
            for file in files:
                Path(file.local_path).unlink(missing_ok=True)
            raise

    @api.post("/{group_id}/stop")
    async def stop(group_id: str):
        await manager.get_group(group_id)
        return {"ok": True, "stopped": await manager.stop_round(group_id)}

    @api.get("/{group_id}/outputs/candidates")
    async def candidates(group_id: str):
        await manager.get_group(group_id)
        found: dict[str, dict] = {}
        for route in manager.service.router.push_manager.config.routes:
            found[route.route_id] = {**route.model_dump(mode="json"), "source": "push_route"}
        for item in await accounts.im_bindings():
            if item.channel not in IM_CHANNELS:
                continue
            try:
                route = normalize_push_route(
                    {
                        "channel": item.channel,
                        "scope": item.scope,
                        "chat_id": item.chat_id,
                        "thread_id": parse_thread_id_from_conversation_key(item.conversation_key),
                        "label": item.muse_session_title,
                    }
                )
            except ValueError:
                continue
            found.setdefault(
                route.route_id, {**route.model_dump(mode="json"), "source": "im_binding"}
            )
        return {"candidates": list(found.values())}

    @api.post("/{group_id}/outputs")
    async def add_output(group_id: str, body: dict):
        output, group = await manager.save_output(group_id, body)
        return {"output": output, "group": group}

    @api.patch("/{group_id}/outputs/{binding_id}")
    async def update_output(group_id: str, binding_id: str, body: dict):
        output, group = await manager.save_output(group_id, body, binding_id)
        return {"output": output, "group": group}

    @api.delete("/{group_id}/outputs/{binding_id}")
    async def remove_output(group_id: str, binding_id: str):
        return {"ok": True, "group": await manager.remove_output(group_id, binding_id)}

    @api.post("/{group_id}/outputs/{binding_id}/test")
    async def test_output(group_id: str, binding_id: str):
        return await manager.test_output(group_id, binding_id)

    @api.post("/{group_id}/messages/{message_id}/deliver")
    async def deliver(group_id: str, message_id: int, body: _Delivery):
        return await manager.deliver_message(group_id, message_id, body.binding_ids)

    @router.get("/api/groups/{group_id}/events", dependencies=[Depends(require_stream_admin)])
    async def events(group_id: str):
        await manager.get_group(group_id)
        return StreamingResponse(
            _stream(manager, group_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Referrer-Policy": "no-referrer",
            },
        )

    router.include_router(api)
    return router
