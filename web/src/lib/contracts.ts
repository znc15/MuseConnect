export type Channel = "qq" | "telegram" | "web";
export type SessionId = string | null;

export interface Health {
  ok: boolean;
  auth_required: boolean;
  mock_mode: boolean;
  version: string;
}

export interface GatewayStatus {
  connected: boolean;
  authenticated: boolean;
  mock_mode: boolean;
  vm_id: string;
  identity: string;
  last_error: string | null;
  cookie_present: boolean;
  last_checked_at: string | null;
}

export interface ChannelStatus {
  channel: Channel;
  enabled: boolean;
  connected: boolean;
  detail: string;
  extra: Record<string, unknown>;
}

export interface TelegramSyncCommandsResponse {
  ok: boolean;
  synced: boolean;
  detail: string;
  scopes?: string[];
}

export type ProactiveForwardMode = "all_unhandled" | "proactive_only";

export interface PushRoute {
  route_id: string;
  channel: "qq" | "telegram";
  chat_id: string;
  scope: "private" | "group";
  thread_id: string | null;
  label: string;
  enabled: boolean;
}

export interface ProactivePushConfig {
  enabled: boolean;
  channels: string[];
  routes: PushRoute[];
  include_admins: boolean;
  fallback_to_allowed: boolean;
  forward_mode: ProactiveForwardMode;
  watch_bound_sessions: boolean;
  include_source_prefix: boolean;
}

export interface PushChannelDiagnostic {
  channel: string;
  enabled: boolean;
  connected: boolean;
  push_enabled: boolean;
  resolved_targets_count: number;
  admin_count: number;
  route_count: number;
  warning: string | null;
}

export interface PushResolvedTarget {
  channel: string;
  scope: string;
  chat_id: string;
  thread_id: string | null;
  label: string;
  source: string;
}

export interface PushWatcherStats {
  poll_interval_sec: number;
  last_poll_at: string | null;
  last_error: string | null;
  watched_sessions: number;
  forwarded_count: number;
}

export interface PushConfigResponse {
  config: ProactivePushConfig;
  channels: PushChannelDiagnostic[];
  resolved_targets: PushResolvedTarget[];
  watcher: PushWatcherStats;
  persisted: boolean;
}

export interface PushDeliveryItem {
  channel: string;
  scope: string;
  chat_id: string;
  thread_id: string | null;
  label: string;
  source: string;
  ok: boolean;
  error: string | null;
}

export interface PushSendRequest {
  text: string;
  channels?: string[] | null;
  route_ids?: string[] | null;
  include_prefix?: boolean;
  target?: {
    channel: "qq" | "telegram";
    scope: "private" | "group";
    chat_id: string;
    thread_id?: string | null;
  } | null;
}

export interface PushSendResponse {
  ok: boolean;
  sent_count: number;
  failed_count: number;
  deliveries: PushDeliveryItem[];
}

export interface PushPollNowResponse {
  ok: boolean;
  forwarded: number;
  watched_sessions: number;
  last_poll_at: string | null;
  error: string | null;
}

export interface AcpRemoteThread {
  session_id: string;
  title: string;
  created_at: string;
  last_used_at: string;
  turn_count: number;
}

export interface AcpStatusResponse {
  enabled: boolean;
  default_mode: string;
  approval_mode: string;
  allow_outside_cwd: boolean;
  persist_sessions: boolean;
  warm_pool_size: number;
  compact_threshold_chars: number;
  gateway_authenticated: boolean;
  mock_mode: boolean;
  active_remote_threads: AcpRemoteThread[];
  local_cli_command: string;
  remote_bridge_endpoint: string;
}

export interface AcpCleanupResponse {
  ok: boolean;
  removed: number;
}

export type ProxyScope = "muse" | "telegram" | "stt" | "tts" | "onebot_media";
export type ProxyRouteMode = "default" | "direct" | "custom";

export interface ProxyServiceRuleView {
  mode: ProxyRouteMode;
  url_masked: string;
  has_auth: boolean;
  effective_action: "proxy" | "direct" | "blocked";
  effective_proxy_masked: string;
  note: string;
}

export interface ProxyStatusSummary {
  enabled: boolean;
  proxy_only: boolean;
  default_proxy_masked: string;
  source: "env" | "runtime";
}

export interface ProxyConfigView extends ProxyStatusSummary {
  default_has_auth: boolean;
  no_proxy: string;
  services: Record<ProxyScope, ProxyServiceRuleView>;
}

export interface ProxyServiceUpdate {
  mode?: ProxyRouteMode;
  url?: string;
}

export interface ProxyUpdateRequest {
  enabled: boolean;
  proxy_only?: boolean;
  default_proxy?: string;
  no_proxy?: string;
  services?: Partial<Record<ProxyScope, ProxyServiceUpdate>>;
}

export interface ProxyProbeResult {
  scope: string;
  label: string;
  target_url: string;
  ok: boolean;
  via_proxy: boolean;
  proxy_masked: string;
  status_code: number | null;
  latency_ms: number | null;
  exit_ip: string | null;
  detail: string;
}

export interface ProxyTestResponse {
  ok: boolean;
  proxy_only: boolean;
  exit_ip: string | null;
  results: ProxyProbeResult[];
}

export interface Status {
  version: string;
  mock_mode: boolean;
  gateway: GatewayStatus;
  channels: ChannelStatus[];
  media: {
    stt_configured: boolean;
    stt_model: string;
    tts_voice: string;
    tts_default_mode: "auto" | "on" | "off";
    ffmpeg_available: boolean;
  };
  push_targets: Channel[];
  proxy_configured: boolean;
  proxy?: ProxyStatusSummary;
  pending_approvals_count: number;
  active_bindings_count: number;
}

export interface MuseSession {
  session_id: SessionId;
  title: string;
  is_main: boolean;
  updated_at_ms: number;
  pinned: boolean;
  archived: boolean;
}

export interface Attachment {
  kind: "image" | "file" | "voice" | "audio" | "video";
  filename: string;
  mime_type: string;
  url?: string | null;
  size_bytes?: number | null;
}

export interface MuseOverviewInfo {
  vm_id: string;
  identity: string;
  session_count: number;
  unread_count: number;
  pending_approvals_count: number;
  active_voice: string;
}

export interface MuseTaskInfo {
  task_id: string;
  title: string;
  schedule: string;
  enabled: boolean;
  paused: boolean;
  next_run_at: string;
  last_status: string;
}

export interface MuseGoalInfo {
  goal_id: string;
  title: string;
  status: string;
  summary: string;
}

export interface MuseMailThreadInfo {
  thread_id: string;
  subject: string;
  sender: string;
  snippet: string;
  updated_at: string;
  unread: boolean;
}

export interface MuseMailInfo {
  available: boolean;
  address: string;
  note: string;
  threads: MuseMailThreadInfo[];
}

export interface MuseConnectorInfo {
  connector_id: string;
  name: string;
  state: string;
  description: string;
}

export interface MuseActivityInfo {
  activity_id: string;
  title: string;
  status: string;
  detail: string;
  created_at: string;
}

export interface MuseSearchHit {
  session_id: SessionId;
  session_title: string;
  seq: number;
  role: string;
  snippet: string;
  created_at: string;
}

export interface MuseFileInfo {
  filename: string;
  kind: Attachment["kind"];
  mime_type: string;
  source_ref: string;
  seq: number;
  url: string | null;
}

export interface SessionBinding {
  conversation_key: string;
  channel: Channel;
  chat_id: string;
  scope: "private" | "group";
  muse_session_id: SessionId;
  muse_session_title: string;
  voice_mode: Status["media"]["tts_default_mode"];
  updated_at: string;
}

export interface InfoOverview {
  version: string;
  mock_mode: boolean;
  started_at: string;
  uptime_sec: number;
  gateway: GatewayStatus;
  muse: MuseOverviewInfo;
  channels: ChannelStatus[];
  proxy: ProxyStatusSummary;
  media: Status["media"];
  active_bindings_count: number;
  bindings: SessionBinding[];
}

export interface MuseMessage {
  seq: number;
  message_id: string;
  session_id: SessionId;
  role: "user" | "assistant" | "system";
  text: string;
  attachments: Attachment[];
  is_commentary: boolean;
  created_at: string;
}

export interface MuseReply {
  session_id: SessionId;
  text: string;
  messages: MuseMessage[];
  attachments: Attachment[];
  commentaries: string[];
  last_seq: number;
  timed_out: boolean;
}

export interface ApprovalChoice {
  id: string;
  label: string;
  style: "primary" | "danger" | "default";
}

export interface ApprovalRequest {
  approval_id: string;
  title: string;
  description: string;
  category: string;
  status: "pending" | "approved" | "denied" | "expired";
  choices: ApprovalChoice[];
  session_id: SessionId;
  created_at: string;
  decided_at: string | null;
}

export interface ActivityEvent {
  id: number | null;
  level: "info" | "warn" | "error" | "success";
  kind: string;
  title: string;
  detail: string;
  channel: string | null;
  session_id: SessionId;
  created_at: string;
}
