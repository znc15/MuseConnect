"""Offline Muse simulator for the web console and channel integrations."""

from __future__ import annotations

import asyncio
import math
import struct
import zlib
from typing import Literal
from uuid import uuid4

from muse_connect.config import Settings
from muse_connect.models import (
    ApprovalChoice,
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    GatewayStatus,
    MuseMessage,
    MuseReply,
    MuseSession,
    utc_now,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseGatewayError, ProgressCallback
from muse_connect.muse.media import _save_media


def _preview_png() -> bytes:
    """A small mountain illustration, encoded with the standard library."""
    width, height = 192, 112
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # PNG row filter: none
        for x in range(width):
            if (x - 139) ** 2 + (y - 30) ** 2 <= 13**2:
                rgb = (255, 219, 156)
            elif y > 79 - 27 * math.sin(x / 32) + 9 * math.sin(x / 12):
                rgb = (27 + y // 4, 64 + y // 4, 89 + y // 4)
            else:
                rgb = (79 + y, 135 + y // 2, 176 + y // 3)
            rows.extend(rgb)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


class MockMuseGateway(MuseClient):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._status = GatewayStatus(
            connected=True,
            authenticated=True,
            mock_mode=True,
            cookie_present=True,
            vm_id="vm-mock-01",
            identity="demo@muse.ai",
            last_checked_at=utc_now(),
        )
        self._seq = 0
        demo_session_id = "mock-research"
        self._sessions = {
            None: MuseSession(is_main=True, pinned=True),
            demo_session_id: MuseSession(session_id=demo_session_id, title="项目调研"),
        }
        self._histories: dict[str | None, list[MuseMessage]] = {sid: [] for sid in self._sessions}
        self._approvals: dict[str, ApprovalRequest] = {}
        self._add_message(
            None, "assistant", "你好，我是 Muse。可以帮你整理信息，也可以试试说「画一张图」。"
        )
        self._add_message(
            demo_session_id, "assistant", "我们先列出调研目标，再按用户需求、竞品和验证方式整理。"
        )

    def _require_session(self, session_id: str | None) -> str | None:
        session_id = session_id or None
        if session_id not in self._sessions:
            raise MuseGatewayError("找不到该对话。")
        return session_id

    def _add_message(
        self,
        session_id: str | None,
        role: Literal["user", "assistant"],
        text: str,
        *,
        attachments: list[Attachment] | None = None,
        is_commentary: bool = False,
    ) -> MuseMessage:
        self._seq += 1
        msg = MuseMessage(
            seq=self._seq,
            message_id=f"mock-msg-{self._seq}",
            session_id=session_id,
            role=role,
            text=text,
            is_commentary=is_commentary,
            attachments=[item.model_copy(deep=True) for item in attachments or []],
        )
        self._histories[session_id].append(msg)
        self._sessions[session_id].updated_at_ms = int(msg.created_at.timestamp() * 1000)
        return msg

    async def connect(self) -> GatewayStatus:
        self._status.connected = self._status.authenticated = True
        self._status.last_checked_at = utc_now()
        return self._status.model_copy()

    async def close(self) -> None:
        self._status.connected = self._status.authenticated = False

    async def get_status(self, refresh: bool = False) -> GatewayStatus:
        return await self.connect() if refresh else self._status.model_copy()

    async def update_cookie(self, raw_cookie: str) -> GatewayStatus:
        if raw_cookie.strip() in {"", "invalid"}:
            raise MuseAuthError("Cookie 校验失败，请提供有效的 hatch_sess。")
        return await self.connect()

    async def list_sessions(self) -> list[MuseSession]:
        sessions = sorted(self._sessions.values(), key=lambda s: (not s.is_main, -s.updated_at_ms))
        return [s.model_copy() for s in sessions]

    async def create_session(self, title: str = "") -> MuseSession:
        sid = f"mock-{uuid4().hex}"
        session = MuseSession(
            session_id=sid,
            title=title.strip() or "新对话",
            updated_at_ms=int(utc_now().timestamp() * 1000),
        )
        self._sessions[sid] = session
        self._histories[sid] = []
        return session.model_copy()

    async def get_history(
        self, session_id: str | None = None, limit: int = 20
    ) -> list[MuseMessage]:
        history = self._histories[self._require_session(session_id)]
        return [msg.model_copy(deep=True) for msg in history[-limit:]] if limit > 0 else []

    async def send_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MuseReply:
        sid = self._require_session(session_id)
        previous = next(
            (msg.text for msg in reversed(self._histories[sid]) if msg.role == "user"), ""
        )
        self._add_message(sid, role="user", text=text, attachments=attachments or [])
        commentary = "正在检索与整理结果…"
        self._add_message(sid, role="assistant", text=commentary, is_commentary=True)
        if on_progress:
            await on_progress(commentary)

        prompt = text.casefold()
        output: list[Attachment] = []
        lines = [
            f"我在「{self._sessions[sid].title}」中收到：{text.strip()}"
            if text.strip()
            else "我收到了你的附件。"
        ]
        if previous:
            lines.append(f"这次可以接着上条请求「{previous[:80]}」继续。")
        if attachments:
            names = "、".join(f"{item.filename}（{item.kind.value}）" for item in attachments)
            lines.append(f"共 {len(attachments)} 个附件：{names}。")
        if any(word in prompt for word in ("画", "图", "image", "draw")):
            image = await asyncio.to_thread(_preview_png)
            path = await asyncio.to_thread(
                _save_media, self.settings.media_dir, "mock-image.png", image
            )
            output.append(
                Attachment(
                    kind=AttachmentKind.IMAGE,
                    filename=path.name,
                    mime_type="image/png",
                    local_path=str(path),
                    url=f"/api/media/{path.name}",
                    size_bytes=len(image),
                )
            )
            lines.append("我生成了一张山景演示图，见附件。")
        if any(word in prompt for word in ("审批", "approve", "发邮件", "email")):
            approval = self.enqueue_approval("确认执行操作", text)
            self._approvals[approval.approval_id].session_id = sid
            lines.append("审批已提交，请在审批面板选择是否继续。")
        if len(lines) == 1:
            lines.append("我可以先列要点，再整理成一份可核对的行动清单。")
        reply = self._add_message(
            sid, role="assistant", text="\n\n".join(lines), attachments=output
        )
        return MuseReply(
            session_id=sid,
            text=reply.text,
            messages=[reply],
            attachments=output,
            commentaries=[commentary],
            last_seq=reply.seq,
        ).model_copy(deep=True)

    def enqueue_proactive_message(self, text: str) -> MuseMessage:
        return self._add_message(None, role="assistant", text=text).model_copy(deep=True)

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return [
            msg.model_copy(deep=True)
            for msg in self._histories[None]
            if msg.seq > after_seq and msg.role == "assistant" and not msg.is_commentary
        ]

    def enqueue_approval(self, title: str, description: str) -> ApprovalRequest:
        approval = ApprovalRequest(
            approval_id=f"mock-approval-{uuid4().hex}",
            title=title,
            description=description,
            choices=[
                ApprovalChoice(id="approve", label="允许一次", style="primary"),
                ApprovalChoice(id="deny", label="拒绝", style="danger"),
            ],
        )
        self._approvals[approval.approval_id] = approval
        return approval.model_copy(deep=True)

    async def list_pending_approvals(self) -> list[ApprovalRequest]:
        return [
            ap.model_copy(deep=True) for ap in self._approvals.values() if ap.status == "pending"
        ]

    async def decide_approval(self, approval_id: str, decision: str) -> ApprovalRequest:
        approval = self._approvals.get(approval_id)
        if approval is None or approval.status != "pending":
            raise MuseGatewayError("该审批已结束或不存在。")
        decision = decision.strip().casefold()
        if decision in {"approve", "yes", "allow_once"}:
            approval.status = "approved"
        elif decision in {"deny", "no", "reject"}:
            approval.status = "denied"
        else:
            raise MuseGatewayError("请选择该审批提供的选项。")
        approval.decided_at = utc_now()
        return approval.model_copy(deep=True)
