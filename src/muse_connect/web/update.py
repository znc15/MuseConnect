"""Admin API for online updates and hot backups."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from muse_connect.core.updater import OnlineUpdateManager, UpdateBusyError, UpdateChecker
from muse_connect.models import UpdateChannel

_HEARTBEAT_SECONDS = 15.0


class UpdateApplyRequest(BaseModel):
    target_version: str | None = None
    create_backup: bool = True
    channel: UpdateChannel | None = None


class BackupCreateRequest(BaseModel):
    note: str = Field(default="", max_length=200)
    include_secrets: bool = True


class BackupRestoreRequest(BaseModel):
    create_pre_snapshot: bool = True


def _backup_json(backup: Any) -> dict[str, Any]:
    return backup.model_dump(mode="json")


async def _update_events(manager: OnlineUpdateManager) -> AsyncIterator[str]:
    queue = manager.subscribe()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HEARTBEAT_SECONDS
    try:
        yield f"event: update_status\ndata: {manager.status.model_dump_json()}\n\n"
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                yield "event: ping\ndata: {}\n\n"
                deadline = loop.time() + _HEARTBEAT_SECONDS
                continue
            try:
                status = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                continue
            yield f"event: update_status\ndata: {status.model_dump_json()}\n\n"
    finally:
        manager.unsubscribe(queue)


def create_update_router(
    update_manager: OnlineUpdateManager,
    update_checker: UpdateChecker,
    require_admin: Callable[[Any], None],
    require_stream_admin: Callable[[Any], None],
) -> APIRouter:
    """Build the update and backup routes wired by the application factory."""
    router = APIRouter(prefix="/api/system", tags=["system"])
    admin = [Depends(require_admin)]
    stream_admin = [Depends(require_stream_admin)]

    @router.get("/update/status", dependencies=admin)
    async def update_status() -> dict[str, Any]:
        return update_manager.status.model_dump(mode="json")

    @router.post("/update/apply", dependencies=admin)
    async def apply_update(body: UpdateApplyRequest) -> dict[str, Any]:
        try:
            status = await update_manager.start_update(
                body.target_version,
                create_backup=body.create_backup,
                channel=body.channel,
            )
        except UpdateBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        return status.model_dump(mode="json")

    @router.get("/update/events", dependencies=stream_admin)
    async def update_events() -> StreamingResponse:
        return StreamingResponse(
            _update_events(update_manager),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Referrer-Policy": "no-referrer",
            },
        )

    @router.get("/backups", dependencies=admin)
    async def list_backups() -> dict[str, Any]:
        backups = await asyncio.to_thread(update_manager.backups.list_backups)
        return {"backups": [_backup_json(backup) for backup in backups]}

    @router.post("/backups", dependencies=admin)
    async def create_backup(body: BackupCreateRequest) -> dict[str, Any]:
        backup = await asyncio.to_thread(
            update_manager.backups.create_backup,
            body.note,
            include_secrets=body.include_secrets,
        )
        return {"backup": _backup_json(backup)}

    @router.post("/backups/{backup_id}/restore", dependencies=admin)
    async def restore_backup(
        backup_id: str, body: BackupRestoreRequest | None = None
    ) -> dict[str, Any]:
        try:
            update_manager.backups.resolve_backup_path(backup_id)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(404, "备份不存在。") from exc
        try:
            return await asyncio.to_thread(
                update_manager.backups.restore_backup,
                backup_id,
                create_pre_snapshot=True if body is None else body.create_pre_snapshot,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/backups/{backup_id}/download", dependencies=stream_admin)
    async def download_backup(backup_id: str) -> FileResponse:
        try:
            path = update_manager.backups.resolve_backup_path(backup_id)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(404, "备份不存在。") from exc
        return FileResponse(
            path,
            media_type="application/zip",
            filename=path.name,
            headers={
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.delete("/backups/{backup_id}", dependencies=admin)
    async def delete_backup(backup_id: str) -> dict[str, Any]:
        removed = await asyncio.to_thread(update_manager.backups.delete_backup, backup_id)
        if not removed:
            raise HTTPException(404, "备份不存在。")
        return {"ok": True, "backup_id": backup_id}

    @router.get("/update-check", dependencies=admin)
    async def update_check(
        force: bool = False,
        channel: UpdateChannel | None = Query(default=None),
    ) -> dict[str, Any]:
        result = await update_checker.check(force=force, channel=channel)
        return result.model_dump(mode="json")

    return router
