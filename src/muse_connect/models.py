"""Shared domain models for MuseConnect."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class ChannelType(StrEnum):
    QQ = "qq"
    QQ_BOT = "qq_bot"
    TELEGRAM = "telegram"
    FEISHU = "feishu"
    DINGTALK = "dingtalk"
    DISCORD = "discord"
    WECOM = "wecom"
    SLACK = "slack"
    MATRIX = "matrix"
    WHATSAPP = "whatsapp"
    LINE = "line"
    WEB = "web"


IM_CHANNELS: tuple[ChannelType, ...] = (
    ChannelType.QQ,
    ChannelType.QQ_BOT,
    ChannelType.TELEGRAM,
    ChannelType.FEISHU,
    ChannelType.DINGTALK,
    ChannelType.DISCORD,
    ChannelType.WECOM,
    ChannelType.SLACK,
    ChannelType.MATRIX,
    ChannelType.WHATSAPP,
    ChannelType.LINE,
)


class ChatScope(StrEnum):
    PRIVATE = "private"
    GROUP = "group"


class AttachmentKind(StrEnum):
    IMAGE = "image"
    FILE = "file"
    VOICE = "voice"
    AUDIO = "audio"
    VIDEO = "video"


class VoiceMode(StrEnum):
    AUTO = "auto"  # Reply with voice only when user sent voice
    ON = "on"  # Always attach voice reply
    OFF = "off"  # Never send voice reply


class Attachment(BaseModel):
    kind: AttachmentKind
    filename: str = "attachment"
    mime_type: str = "application/octet-stream"
    local_path: str | None = None
    url: str | None = None
    data_b64: str | None = None
    size_bytes: int | None = None
    duration_sec: float | None = None
    source_ref: str | None = None  # e.g. sandbox:// path or platform file_id


class InboundMessage(BaseModel):
    channel: ChannelType
    chat_id: str  # QQ user_id/group_id, TG chat_id, or "web"
    user_id: str  # Sender platform ID
    user_name: str = ""
    scope: ChatScope = ChatScope.PRIVATE
    thread_id: str | None = None  # Telegram Forum Topic message_thread_id
    message_id: str = ""
    text: str = ""
    reply_to_message_id: str | None = None
    reply_to_text: str = ""
    reply_to_sender: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    mentioned_bot: bool = False
    is_voice_input: bool = False
    raw: dict[str, Any] = Field(default_factory=dict)
    received_at: datetime = Field(default_factory=utc_now)


class ReactionEvent(BaseModel):
    channel: ChannelType
    chat_id: str
    user_id: str
    scope: ChatScope = ChatScope.PRIVATE
    thread_id: str | None = None
    message_id: str
    added_emojis: list[str] = Field(default_factory=list)
    removed_emojis: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class OutboundMessage(BaseModel):
    channel: ChannelType
    chat_id: str
    scope: ChatScope = ChatScope.PRIVATE
    thread_id: str | None = None
    text: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    buttons: list[list[dict[str, str]]] = Field(default_factory=list)
    reply_to_message_id: str | None = None
    progress_message_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MuseSession(BaseModel):
    session_id: str | None = None  # None represents Main Chat
    title: str = "Main Chat"
    is_main: bool = False
    updated_at_ms: int = 0
    pinned: bool = False
    archived: bool = False


class MuseChoiceGroup(BaseModel):
    widget_id: str = ""
    options: list[str] = Field(default_factory=list)
    selected: str | None = None


CredentialCardKind = Literal["browser_credentials", "verification_code", "api_key", "password"]
CredentialCaptureMode = Literal["sign_in", "verification_code", "create_password"]
CredentialAuthMethod = Literal["login", "email", "otp"]


class CredentialPasswordRules(BaseModel):
    recipe: str | None = None
    min_length: int | None = None
    max_length: int | None = None
    use_special: str | None = None


class MuseCredentialCard(BaseModel):
    card_id: str = ""
    host_message_id: str | None = None
    kind: CredentialCardKind
    capture_mode: CredentialCaptureMode | None = None
    title: str = ""
    subtitle: str = ""
    page_url: str | None = None
    origin: str | None = None
    service_name: str | None = None
    connector_id: str | None = None
    username_label: str | None = None
    password_label: str | None = None
    verification_code_label: str | None = None
    display_name_label: str | None = None
    auth_method: CredentialAuthMethod | None = None
    credential_id: str | None = None
    saved_credential_id: str | None = None
    replaces_credential_id: str | None = None
    account_hint: str | None = None
    create_account_available: bool = False
    password_rules: CredentialPasswordRules | None = None
    save_supported: bool = True
    completed: bool = False
    completed_method: str | None = None
    state_version: int = 0
    state_data: dict[str, Any] = Field(default_factory=dict)
    persist_state: bool = False
    capture_authorization: str | None = Field(default=None, repr=False)
    spec: str | None = Field(default=None, repr=False)
    spec_hosts: list[str] = Field(default_factory=list)


class CredentialSubmitRequest(BaseModel):
    kind: CredentialCardKind
    session_id: str | None = None
    card_id: str | None = None
    persist_state: bool = False
    state_version: int = 0
    state_data: dict[str, Any] = Field(default_factory=dict)
    page_url: str | None = None
    service_name: str | None = None
    auth_method: CredentialAuthMethod | None = None
    credential_id: str | None = None
    replaces_credential_id: str | None = None
    new_account: bool = False
    operation: Literal["insert"] | None = None
    approval_id: str | None = None
    save_to_storage: bool = True
    capture_authorization: str | None = Field(default=None, repr=False)
    spec: str | None = Field(default=None, repr=False)
    username: str = Field(default="", repr=False)
    password: str = Field(default="", repr=False)
    verification_code: str = Field(default="", repr=False)
    api_key: str = Field(default="", repr=False)
    display_name: str = Field(default="", repr=False)


class CredentialSubmitResult(BaseModel):
    ok: bool = True
    kind: CredentialCardKind
    credential_id: str | None = None
    target: str = ""
    saved_to_storage: bool = False
    state_persisted: bool = False
    message: str = ""


class MuseMessage(BaseModel):
    seq: int = 0
    message_id: str = ""
    session_id: str | None = None
    role: Literal["user", "assistant", "system"] = "assistant"
    text: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    choices: list[MuseChoiceGroup] = Field(default_factory=list)
    credential_cards: list[MuseCredentialCard] = Field(default_factory=list)
    is_commentary: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    raw: dict[str, Any] = Field(default_factory=dict)


class MuseReply(BaseModel):
    session_id: str | None = None
    text: str = ""
    messages: list[MuseMessage] = Field(default_factory=list)
    attachments: list[Attachment] = Field(default_factory=list)
    choices: list[MuseChoiceGroup] = Field(default_factory=list)
    credential_cards: list[MuseCredentialCard] = Field(default_factory=list)
    commentaries: list[str] = Field(default_factory=list)
    commentary_messages: list[MuseMessage] = Field(default_factory=list, exclude=True)
    last_seq: int = 0
    timed_out: bool = False
    interjected: bool = False


class ApprovalChoice(BaseModel):
    id: str
    label: str
    style: Literal["primary", "danger", "default"] = "default"


class ApprovalCredentialCandidate(BaseModel):
    credential_id: str
    label: str
    decision_options: list[str] = Field(default_factory=list)


class ApprovalCredentialSelection(BaseModel):
    origin: str | None = None
    required: bool = False
    optional: bool = False
    candidates: list[ApprovalCredentialCandidate] = Field(default_factory=list)


class ApprovalRequest(BaseModel):
    approval_id: str
    title: str
    description: str = ""
    category: str = "action"
    status: Literal["pending", "approved", "denied", "expired"] = "pending"
    choices: list[ApprovalChoice] = Field(default_factory=list)
    credential_selection: ApprovalCredentialSelection | None = None
    session_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    decided_at: datetime | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ChannelStatus(BaseModel):
    channel: ChannelType
    enabled: bool = False
    connected: bool = False
    detail: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class GatewayStatus(BaseModel):
    connected: bool = False
    authenticated: bool = False
    mock_mode: bool = False
    vm_id: str = ""
    identity: str = ""
    last_error: str | None = None
    cookie_present: bool = False
    last_checked_at: datetime | None = None
    connected_at: datetime | None = None
    last_reconnect_at: datetime | None = None
    reconnect_count: int = 0


class ActivityEvent(BaseModel):
    id: int | None = None
    level: Literal["info", "warn", "error", "success"] = "info"
    kind: str = "system"  # system | message | push | approval | auth | channel | media
    title: str
    detail: str = ""
    channel: str | None = None
    session_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SessionBinding(BaseModel):
    conversation_key: str  # e.g. "qq:private:12345" or "qq:group:67890"
    channel: ChannelType
    chat_id: str
    scope: ChatScope
    muse_session_id: str | None = None  # None => Main Chat
    muse_session_title: str = "Main Chat"
    voice_mode: VoiceMode = VoiceMode.AUTO
    updated_at: datetime = Field(default_factory=utc_now)


class MuseOverviewInfo(BaseModel):
    vm_id: str = ""
    identity: str = ""
    session_count: int = 0
    unread_count: int = 0
    pending_approvals_count: int = 0
    active_voice: str = ""


class MuseTaskInfo(BaseModel):
    task_id: str
    title: str
    schedule: str = ""
    enabled: bool = True
    paused: bool = False
    next_run_at: str = ""
    last_status: str = ""


class MuseGoalInfo(BaseModel):
    goal_id: str
    title: str
    status: str = ""
    summary: str = ""


class MuseMailThreadInfo(BaseModel):
    thread_id: str
    subject: str
    sender: str = ""
    snippet: str = ""
    updated_at: str = ""
    unread: bool = False


class MuseMailInfo(BaseModel):
    available: bool = True
    address: str = ""
    note: str = ""
    threads: list[MuseMailThreadInfo] = Field(default_factory=list)


class MuseConnectorInfo(BaseModel):
    connector_id: str
    name: str
    state: str = "disconnected"
    description: str = ""


class MuseActivityInfo(BaseModel):
    activity_id: str = ""
    title: str
    status: str = ""
    detail: str = ""
    created_at: str = ""


class MuseSearchHit(BaseModel):
    session_id: str | None = None
    session_title: str = ""
    seq: int = 0
    role: str = ""
    snippet: str = ""
    created_at: str = ""


class MuseFileInfo(BaseModel):
    filename: str
    kind: AttachmentKind = AttachmentKind.FILE
    mime_type: str = "application/octet-stream"
    source_ref: str = ""
    seq: int = 0
    url: str | None = None


class AcpRemoteThread(BaseModel):
    session_id: str
    title: str = "ACP Session"
    created_at: datetime = Field(default_factory=utc_now)
    last_used_at: datetime = Field(default_factory=utc_now)
    turn_count: int = 0


class AcpBridgeStatus(BaseModel):
    enabled: bool = True
    default_mode: str = "local_coding"
    approval_mode: str = "ask"
    allow_outside_cwd: bool = False
    persist_sessions: bool = True
    warm_pool_size: int = 1
    compact_threshold_chars: int = 240000
    gateway_authenticated: bool = False
    mock_mode: bool = False
    active_remote_threads: list[AcpRemoteThread] = Field(default_factory=list)


ProactiveForwardMode = Literal["all_unhandled", "proactive_only"]


class PushRoute(BaseModel):
    route_id: str
    channel: ChannelType
    chat_id: str
    scope: ChatScope = ChatScope.PRIVATE
    thread_id: str | None = None
    label: str = ""
    enabled: bool = True


class ProactivePushConfig(BaseModel):
    enabled: bool = True
    channels: list[str] = Field(default_factory=lambda: [c.value for c in IM_CHANNELS])
    routes: list[PushRoute] = Field(default_factory=list)
    include_admins: bool = True
    fallback_to_allowed: bool = True
    forward_mode: ProactiveForwardMode = "all_unhandled"
    watch_bound_sessions: bool = True
    include_source_prefix: bool = False


class PushDeliveryItem(BaseModel):
    channel: str
    scope: str
    chat_id: str
    thread_id: str | None = None
    label: str = ""
    source: str = "admin"
    ok: bool = True
    error: str | None = None


class PollEventsResult(BaseModel):
    messages: list[MuseMessage] = Field(default_factory=list)
    safe_cursor: int = 0
    has_in_flight: bool = False
    skipped_stale_drafts: int = 0
    truncated_history: bool = False


DeployMode = Literal["docker", "git_source", "pip"]
UpdateChannel = Literal["stable", "prerelease"]
UpdateWebhookMode = Literal["watchtower", "custom_post"]
UpdateStrategy = Literal["webhook", "git_self", "pip_self", "docker_self", "manual"]


class ReleaseAsset(BaseModel):
    name: str
    size: int = 0
    download_url: str = ""


class UpdateCheckResult(BaseModel):
    current_version: str
    latest_version: str | None = None
    has_update: bool = False
    release_url: str = ""
    release_name: str = ""
    published_at: str | None = None
    release_notes: str = ""
    checked_at: datetime = Field(default_factory=utc_now)
    error: str | None = None
    channel: UpdateChannel = "stable"
    deploy_mode: DeployMode = "git_source"
    webhook_configured: bool = False
    webhook_mode: UpdateWebhookMode = "watchtower"
    can_update: bool = False
    update_strategy: UpdateStrategy = "manual"
    upgrade_command: str = ""
    assets: list[ReleaseAsset] = Field(default_factory=list)


class BackupInfo(BaseModel):
    backup_id: str
    filename: str
    version: str
    size_bytes: int
    created_at: datetime
    note: str = ""
    include_secrets: bool = True


class UpdateJobStatus(BaseModel):
    state: Literal[
        "idle",
        "preflight",
        "backing_up",
        "triggering",
        "waiting_restart",
        "completed",
        "failed",
    ] = "idle"
    deploy_mode: DeployMode = "git_source"
    target_version: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    backup_id: str | None = None
    message: str = ""
    error: str | None = None
    logs: list[str] = Field(default_factory=list)


class AboutInfo(BaseModel):
    name: str = "MuseConnect"
    version: str
    description: str = ""
    license: str = "MIT"
    repo_url: str = "https://github.com/znc15/MuseConnect"
    releases_url: str = "https://github.com/znc15/MuseConnect/releases"
    python_version: str = ""
    muse_cli_version: str = ""
    ffmpeg_available: bool = False
    mock_mode: bool = False
    uptime_seconds: int = 0
    started_at: datetime = Field(default_factory=utc_now)
    enabled_channels: list[str] = Field(default_factory=list)
    connected_channels: list[str] = Field(default_factory=list)
    deploy_mode: DeployMode = "git_source"
    update_channel: UpdateChannel = "stable"
    webhook_configured: bool = False
    can_update: bool = False
    update_strategy: UpdateStrategy = "manual"
