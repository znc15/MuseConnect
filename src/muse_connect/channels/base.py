"""Abstract ChannelAdapter interface for pluggable IM channels."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from muse_connect.models import (
    ApprovalRequest,
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    OutboundMessage,
)

InboundHandler = Callable[[InboundMessage], Awaitable[None]]


class ChannelAdapter(ABC):
    """Base interface implemented by every IM channel (QQ, Telegram, etc.)."""

    channel_type: ChannelType

    def __init__(self) -> None:
        self._handler: InboundHandler | None = None

    def set_inbound_handler(self, handler: InboundHandler) -> None:
        self._handler = handler

    async def emit_inbound(self, message: InboundMessage) -> None:
        if self._handler is not None:
            await self._handler(message)

    @abstractmethod
    async def start(self) -> None:
        """Start receiving messages (long polling, WS client, etc.)."""

    @abstractmethod
    async def stop(self) -> None:
        """Gracefully shut down connections and background tasks."""

    @abstractmethod
    async def send(self, message: OutboundMessage) -> str | None:
        """Send text and/or attachments to the target chat. Returns sent message ID if available."""

    async def send_typing(self, chat_id: str, scope: ChatScope = ChatScope.PRIVATE) -> None:
        """Optional typing indicator (no-op if channel does not support it)."""
        return None

    async def send_progress(
        self,
        chat_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        reply_to_message_id: str | None = None,
    ) -> str | None:
        """Optional placeholder/progress message that can later be edited."""
        return None

    async def edit_progress(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
    ) -> bool:
        """Optional in-place edit of a progress message. Returns True if edited."""
        return False

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Optional message deletion/recall."""
        return False

    async def send_approval(
        self,
        chat_id: str,
        approval: ApprovalRequest,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
    ) -> str | None:
        """Send a human approval prompt card/message to the user."""
        choices_text = " / ".join(f"`{c.id}` ({c.label})" for c in approval.choices) or "yes / no"
        body = (
            f"[Muse 人工审批请求]\n"
            f"标题：{approval.title}\n"
            f"{approval.description}\n"
            f"审批 ID：{approval.approval_id}\n"
            f"可回复：/approve {approval.approval_id} yes 或 no（选项：{choices_text}）"
        )
        return await self.send(
            OutboundMessage(channel=self.channel_type, chat_id=chat_id, scope=scope, text=body)
        )

    @abstractmethod
    def status(self) -> ChannelStatus:
        """Return live channel status for health/dashboard."""


class ChannelRegistry:
    """Registry managing all active IM channel adapters."""

    def __init__(self) -> None:
        self._adapters: dict[ChannelType, ChannelAdapter] = {}

    def register(self, adapter: ChannelAdapter) -> None:
        self._adapters[adapter.channel_type] = adapter

    def get(self, channel_type: ChannelType) -> ChannelAdapter | None:
        return self._adapters.get(channel_type)

    def all(self) -> list[ChannelAdapter]:
        return list(self._adapters.values())

    def statuses(self) -> list[ChannelStatus]:
        return [adapter.status() for adapter in self._adapters.values()]
