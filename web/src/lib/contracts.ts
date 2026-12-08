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
