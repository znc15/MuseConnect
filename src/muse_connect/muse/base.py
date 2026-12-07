"""Abstract MuseClient interface shared by real muse-cli gateway and mock gateway."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from muse_connect.models import (
    ApprovalRequest,
    Attachment,
    GatewayStatus,
    MuseMessage,
    MuseReply,
    MuseSession,
)


class MuseError(Exception):
    """Base error for Muse upstream interactions."""


class MuseAuthError(MuseError):
    """Raised when hatch_sess cookie is missing, invalid, or expired."""


class MuseGatewayError(MuseError):
    """Raised for transport, RPC, or session errors."""


ProgressCallback = Callable[[str], Awaitable[None]]


class MuseClient(ABC):
    """Unified async interface for talking to Meta muse.ai."""

    @abstractmethod
    async def connect(self) -> GatewayStatus:
        """Connect/authenticate with muse.ai (does not raise if cookie missing; updates status)."""

    @abstractmethod
    async def close(self) -> None:
        """Close gateway resources cleanly."""

    @abstractmethod
    async def get_status(self, refresh: bool = False) -> GatewayStatus:
        """Return current connection & auth status."""

    @abstractmethod
    async def update_cookie(self, raw_cookie: str) -> GatewayStatus:
        """Validate, persist (mode 0600), and hot-reload hatch_sess cookie."""

    @abstractmethod
    async def list_sessions(self) -> list[MuseSession]:
        """List main chat + non-archived side chats."""

    @abstractmethod
    async def create_session(self, title: str = "") -> MuseSession:
        """Create a new side chat thread."""

    @abstractmethod
    async def get_history(self, session_id: str | None = None, limit: int = 20) -> list[MuseMessage]:
        """Fetch recent messages for main chat (session_id=None) or a side chat."""

    @abstractmethod
    async def send_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MuseReply:
        """Send text + optional attachments and wait for the complete reply + generated media."""

    @abstractmethod
    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        """Return new assistant messages in main chat with seq > after_seq."""

    @abstractmethod
    async def list_pending_approvals(self) -> list[ApprovalRequest]:
        """Fetch currently pending Muse human approval requests."""

    @abstractmethod
    async def decide_approval(self, approval_id: str, decision: str) -> ApprovalRequest:
        """Submit an approval decision (e.g., approve/yes or deny/no)."""
