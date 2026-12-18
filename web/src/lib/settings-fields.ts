import { imPlatforms, isImChannel } from "./channels";
import type { CompatMode, ImChannel, SettingsView, TtsProvider } from "./contracts";

type SettingsSections = SettingsView["channels"] &
  Pick<SettingsView, "voice" | "muse" | "browser" | "acp" | "media" | "logging" | "update" | "api">;
export type SettingsSection = keyof SettingsSections;
export type SettingValue = string | boolean;
export type SettingsEdits = Partial<Record<SettingsSection, Record<string, SettingValue>>>;
type SettingValues = Record<string, string | boolean | number>;

const BYTES_PER_MB = 1024 * 1024;

export type SettingWhen =
  | "forward"
  | "webhook"
  | { field: string; values: readonly string[] }
  | { field: string; value: boolean };

export type SettingField<Key extends string = string> = {
  key: Key;
  label: string;
  hint?: string;
  wide?: boolean;
  when?: SettingWhen;
} & (
  | { kind: "text"; placeholder?: string; presets?: readonly string[] }
  | { kind: "textarea"; placeholder?: string }
  | { kind: "secret"; multiple?: boolean }
  | { kind: "switch" }
  | { kind: "select"; options: ReadonlyArray<readonly [value: string, label: string]> }
  | { kind: "number"; min: number; max: number; integer?: boolean; unit?: "mb" }
);

export const enabledField = { key: "enabled", label: "启用此平台", kind: "switch" } as const;
export const accessFields = [
  { key: "admin_users", label: "管理员 ID", kind: "text", placeholder: "逗号分隔" },
  { key: "allowed_users", label: "允许的用户 ID", kind: "text", placeholder: "逗号分隔" },
  { key: "allowed_groups", label: "允许的群组 ID", kind: "text", placeholder: "逗号分隔" },
] as const;

export const ttsProviderLabels = {
  edge: "Edge TTS",
  cartesia: "Cartesia",
  openai: "OpenAI 兼容",
  elevenlabs: "ElevenLabs",
  custom: "自定义 TTS",
} satisfies Record<TtsProvider, string>;

export const edgeVoiceOptions = [
  ["zh-CN-XiaoxiaoNeural", "晓晓（女声，默认）"],
  ["zh-CN-XiaoyiNeural", "晓伊（女声）"],
  ["zh-CN-YunxiNeural", "云希（男声）"],
  ["zh-CN-YunjianNeural", "云健（男声）"],
  ["zh-CN-YunyangNeural", "云扬（男声，新闻）"],
  ["zh-CN-YunxiaNeural", "云夏（男声，少年）"],
  ["zh-CN-liaoning-XiaobeiNeural", "晓北（东北话）"],
  ["zh-CN-shaanxi-XiaoniNeural", "晓妮（陕西话）"],
  ["zh-HK-HiuGaaiNeural", "晓佳（粤语女声）"],
  ["zh-HK-HiuMaanNeural", "晓曼（粤语女声）"],
  ["zh-HK-WanLungNeural", "云龙（粤语男声）"],
  ["zh-TW-HsiaoChenNeural", "晓臻（台湾女声）"],
  ["zh-TW-YunJheNeural", "云哲（台湾男声）"],
  ["zh-TW-HsiaoYuNeural", "晓雨（台湾女声）"],
] as const satisfies ReadonlyArray<readonly [string, string]>;

export const ttsRateOptions = [
  ["-50%", "0.5 倍"],
  ["-25%", "0.75 倍"],
  ["+0%", "1 倍（默认）"],
  ["+25%", "1.25 倍"],
  ["+50%", "1.5 倍"],
  ["+100%", "2 倍"],
] as const satisfies ReadonlyArray<readonly [string, string]>;

export const compatModeLabels = {
  side: "旁支对话",
  main: "主对话",
  ephemeral: "临时对话",
} satisfies Record<CompatMode, string>;

const whenFilesEnabled = { field: "files_enabled", value: true } as const;
const whenToolsEnabled = { field: "tools_enabled", value: true } as const;

export const apiSettingsFields = {
  enabled: { key: "enabled", label: "启用 /v1 兼容接口", kind: "switch" },
  keys: {
    key: "keys",
    label: "API 密钥",
    kind: "secret",
    multiple: true,
    wide: true,
    hint: "留空时仅 ADMIN_TOKEN 可用",
  },
  basics: [
    {
      key: "default_mode",
      label: "默认会话模式",
      kind: "select",
      options: [
        ["side", `${compatModeLabels.side}（推荐）`],
        ["main", `${compatModeLabels.main}（与 IM 共享）`],
        ["ephemeral", `${compatModeLabels.ephemeral}（用后即删）`],
      ],
    },
    { key: "max_prompt_chars", label: "最大提示词长度（字符）", kind: "number", min: 4000, max: 2000000, integer: true },
  ],
  files: [
    { key: "files_enabled", label: "启用文件上传", kind: "switch" },
    { key: "file_max_bytes", label: "单文件上限（MB）", kind: "number", min: 1024, max: 33554432, unit: "mb", when: whenFilesEnabled },
    { key: "file_total_bytes", label: "单密钥总容量（MB）", kind: "number", min: 1024, max: 536870912, unit: "mb", when: whenFilesEnabled },
    { key: "file_ttl_hours", label: "文件保留时长（小时）", kind: "number", min: 1, max: 720, integer: true, when: whenFilesEnabled },
  ],
  tools: [
    { key: "tools_enabled", label: "启用工具调用", kind: "switch" },
    { key: "tool_validation", label: "校验工具参数", kind: "switch", when: whenToolsEnabled },
    { key: "tool_nudge", label: "工具调用提醒", kind: "switch", when: whenToolsEnabled },
    { key: "tool_repair_retries", label: "参数修复重试次数", kind: "number", min: 0, max: 3, integer: true, when: whenToolsEnabled },
    { key: "tool_repeat_limit", label: "重复调用上限（0 不限）", kind: "number", min: 0, max: 20, integer: true, when: whenToolsEnabled },
  ],
  sessions: [
    { key: "conversations_enabled", label: "启用 conversation_id 会话延续", kind: "switch" },
    { key: "lock_timeout_sec", label: "会话锁等待（秒）", kind: "number", min: 1, max: 900, integer: true },
    { key: "rate_limit_per_min", label: "每分钟限速（0 不限）", kind: "number", min: 0, max: 6000, integer: true },
    { key: "max_concurrency", label: "最大并发请求数", kind: "number", min: 1, max: 64, integer: true },
    { key: "retry_max", label: "上游失败重试次数", kind: "number", min: 0, max: 5, integer: true },
    { key: "side_idle_hours", label: "空闲旁支清理（小时，0 关闭）", kind: "number", min: 0, max: 8760, integer: true },
  ],
} as const;

const ttsProviderOptions = [
  ["edge", "Edge TTS（免费内置）"],
  ["cartesia", "Cartesia（Sonic）"],
  ["openai", "OpenAI 兼容（Kokoro / CosyVoice / NewAPI）"],
  ["elevenlabs", "ElevenLabs"],
  ["custom", "自定义 HTTP TTS"],
] as const satisfies ReadonlyArray<readonly [TtsProvider, string]>;

const remoteTts = {
  field: "tts_provider",
  values: ttsProviderOptions.filter(([provider]) => provider !== "edge").map(([provider]) => provider),
};
const customTts = { field: "tts_provider", values: ["custom"] } as const;
const ttsFields = [
  { key: "tts_provider", label: "提供方", kind: "select", options: ttsProviderOptions, wide: true },
  { key: "tts_api_base_url", label: "TTS API 地址", kind: "text", when: remoteTts, wide: true },
  { key: "tts_api_key", label: "TTS API Key", kind: "secret", when: remoteTts, wide: true },
  { key: "tts_model", label: "合成模型", kind: "text", when: remoteTts },
  { key: "tts_voice", label: "音色", kind: "text" },
  {
    key: "tts_language",
    label: "合成语言",
    kind: "text",
    when: { field: "tts_provider", values: ["cartesia", "elevenlabs", "custom"] },
    placeholder: "zh / en / ja",
  },
  {
    key: "tts_cartesia_version",
    label: "Cartesia API 版本",
    kind: "text",
    when: { field: "tts_provider", values: ["cartesia"] },
    placeholder: "2026-08-14",
  },
  {
    key: "tts_default_mode",
    label: "默认回复方式",
    kind: "select",
    options: [
      ["auto", "跟随语音输入"],
      ["on", "始终发送语音"],
      ["off", "仅发送文字"],
    ],
  },
  {
    key: "tts_rate",
    label: "语速",
    kind: "select",
    options: ttsRateOptions,
    when: { field: "tts_provider", values: ["edge", "openai", "custom"] },
  },
  {
    key: "tts_custom_headers",
    label: "自定义请求头（JSON）",
    kind: "textarea",
    when: customTts,
    placeholder: '{"X-API-Key": "{{api_key}}"}',
  },
  {
    key: "tts_custom_body",
    label: "自定义请求体模板（JSON）",
    kind: "textarea",
    when: customTts,
    placeholder: '{"text": "{{text}}", "voice": "{{voice}}", "format": "mp3"}',
    hint: "支持 {{text}} {{voice}} {{model}} {{language}} {{rate}} {{speed}} {{api_key}}",
  },
] as const satisfies readonly SettingField<keyof SettingsView["voice"]>[];

type TtsFieldPresentation = {
  label?: string;
  hint?: string;
  placeholder?: string;
  presets?: readonly string[];
  wide?: boolean;
  kind?: "select";
  options?: ReadonlyArray<readonly [string, string]>;
};
const ttsFieldOverrides: Record<TtsProvider, Partial<Record<typeof ttsFields[number]["key"], TtsFieldPresentation>>> = {
  edge: {
    tts_voice: { kind: "select", options: edgeVoiceOptions, wide: true },
  },
  cartesia: {
    tts_api_base_url: { placeholder: "https://api.cartesia.ai（留空走官方）" },
    tts_api_key: { hint: "留空时回退至免费 Edge TTS" },
    tts_model: { placeholder: "sonic-3.6", presets: ["sonic-3.6", "sonic-3.5", "sonic-2"] },
    tts_voice: { label: "音色 ID（Voice ID）", placeholder: "db6b0ed5-d5d3-463d-ae85-518a07d3c2b4", wide: true },
  },
  openai: {
    tts_api_base_url: { placeholder: "https://api.openai.com/v1" },
    tts_model: { placeholder: "tts-1", presets: ["tts-1", "tts-1-hd", "gpt-4o-mini-tts"] },
    tts_voice: { presets: ["alloy", "nova", "shimmer", "coral", "sage"] },
  },
  elevenlabs: {
    tts_api_base_url: { placeholder: "https://api.elevenlabs.io（留空走官方）" },
    tts_model: { placeholder: "eleven_multilingual_v2", presets: ["eleven_multilingual_v2", "eleven_flash_v2_5"] },
    tts_voice: { label: "音色 ID（Voice ID）" },
  },
  custom: {
    tts_api_base_url: { placeholder: "https://api.fish.audio/v1/tts" },
    tts_model: { placeholder: "可选" },
    tts_voice: { label: "音色 / 参考 ID" },
  },
};

export function ttsFieldsFor(provider: TtsProvider): readonly SettingField[] {
  return ttsFields.map((field) => ({ ...field, ...ttsFieldOverrides[provider][field.key] }) as SettingField);
}

const qqGroupTriggerFields = [
  {
    key: "group_trigger_mode",
    label: "群消息触发方式",
    kind: "select",
    options: [
      ["mention_or_keyword", "仅 @ 或关键词触发（保留上下文）"],
      ["all", "群内全部消息均触发"],
    ],
  },
  {
    key: "group_trigger_keywords",
    label: "群触发关键词",
    kind: "text",
    placeholder: "muse,助手",
    when: { field: "group_trigger_mode", values: ["mention_or_keyword"] },
  },
  {
    key: "group_context_messages",
    label: "群聊上下文条数（0–50）",
    kind: "number",
    min: 0,
    max: 50,
    integer: true,
  },
] as const;

export const settingsFields = {
  qq: [
    { key: "mode", label: "连接方式", kind: "select", options: [["reverse", "反向 WebSocket"], ["forward", "正向 WebSocket"]] },
    { key: "forward_ws_url", label: "正向 WebSocket 地址", kind: "text", when: "forward", placeholder: "ws://127.0.0.1:3001" },
    { key: "access_token", label: "Access Token", kind: "secret" },
    ...qqGroupTriggerFields,
  ],
  qq_bot: [
    { key: "mode", label: "连接方式", kind: "select", options: [["websocket", "WebSocket"], ["webhook", "Webhook"]] },
    { key: "app_id", label: "App ID", kind: "text" },
    { key: "client_secret", label: "Client Secret", kind: "secret" },
    { key: "sandbox", label: "沙箱模式", kind: "switch" },
    ...qqGroupTriggerFields,
  ],
  telegram: [
    { key: "bot_token", label: "Bot Token", kind: "secret", wide: true },
    { key: "parse_mode", label: "消息格式", kind: "select", options: [["HTML", "HTML"], ["PLAIN", "纯文本（PLAIN）"]] },
    { key: "sync_commands", label: "启动时自动同步命令菜单", kind: "switch" },
    { key: "reactions_enabled", label: "启用消息回应", kind: "switch" },
    {
      key: "reaction_approvals",
      label: "通过消息回应处理审批",
      kind: "switch",
      when: { field: "reactions_enabled", value: true },
    },
  ],
  feishu: [
    { key: "mode", label: "连接方式", kind: "select", options: [["long_connection", "长连接（免公网域名）"], ["webhook", "Webhook"]] },
    { key: "domain", label: "平台域名", kind: "select", options: [["feishu", "飞书"], ["lark", "Lark"]] },
    { key: "app_id", label: "App ID", kind: "text" },
    { key: "app_secret", label: "App Secret", kind: "secret" },
    { key: "verification_token", label: "Verification Token", kind: "secret", when: "webhook" },
    { key: "encrypt_key", label: "Encrypt Key", kind: "secret", when: "webhook" },
  ],
  dingtalk: [
    { key: "client_id", label: "Client ID", kind: "text" },
    { key: "client_secret", label: "Client Secret", kind: "secret" },
    { key: "robot_code", label: "Robot Code", kind: "text" },
  ],
  discord: [{ key: "bot_token", label: "Bot Token", kind: "secret", wide: true }],
  wecom: [
    { key: "corp_id", label: "企业 CorpID", kind: "text" },
    { key: "agent_id", label: "应用 AgentId", kind: "text" },
    { key: "secret", label: "应用 Secret", kind: "secret" },
    { key: "token", label: "回调 Token", kind: "secret" },
    { key: "encoding_aes_key", label: "EncodingAESKey", kind: "secret", wide: true },
  ],
  slack: [
    { key: "bot_token", label: "Bot Token（xoxb-）", kind: "secret" },
    { key: "app_token", label: "App Token（xapp-）", kind: "secret" },
  ],
  matrix: [
    { key: "homeserver", label: "Homeserver 地址", kind: "text", placeholder: "https://matrix.org", wide: true },
    { key: "user_id", label: "机器人 User ID", kind: "text", placeholder: "@musebot:matrix.org" },
    { key: "access_token", label: "Access Token", kind: "secret" },
    { key: "auto_join", label: "自动加入白名单房间邀请", kind: "switch" },
  ],
  whatsapp: [
    { key: "phone_number_id", label: "Phone Number ID", kind: "text" },
    { key: "api_version", label: "Graph API 版本", kind: "text", placeholder: "v21.0" },
    { key: "access_token", label: "Access Token", kind: "secret" },
    { key: "verify_token", label: "Webhook Verify Token", kind: "secret" },
    { key: "app_secret", label: "App Secret（可选验签）", kind: "secret", wide: true },
  ],
  line: [
    { key: "channel_access_token", label: "Channel Access Token", kind: "secret", wide: true },
    { key: "channel_secret", label: "Channel Secret", kind: "secret", wide: true },
  ],
  voice: [
    { key: "stt_api_base_url", label: "STT API 地址", kind: "text", placeholder: "https://api.example.com/v1" },
    { key: "stt_api_key", label: "STT API Key", kind: "secret" },
    { key: "stt_model", label: "识别模型", kind: "text", placeholder: "whisper-1" },
    { key: "stt_language", label: "识别语言", kind: "text", placeholder: "zh" },
    ...ttsFields,
  ],
  muse: [
    { key: "interject_enabled", label: "允许回复中插话", kind: "switch" },
    { key: "yolo_mode", label: "初始账号 YOLO 自动审批", kind: "switch" },
    { key: "watch_interval_sec", label: "轮询间隔（秒）", kind: "number", min: 0.5, max: 60 },
    { key: "reply_timeout_sec", label: "回复超时（秒）", kind: "number", min: 10, max: 900 },
    { key: "reply_quiet_sec", label: "文本静默窗口（秒）", kind: "number", min: 0.2, max: 30 },
    { key: "media_quiet_sec", label: "媒体静默窗口（秒）", kind: "number", min: 1, max: 120 },
  ],
  browser: [
    {
      key: "login_mode",
      label: "登录方式",
      kind: "select",
      options: [
        ["auto", "自动选择"],
        ["cdp", "内置无头浏览器"],
        ["embedded", "远程 Selenium 与 VNC"],
        ["chrome", "本机 Chrome"],
        ["edge", "本机 Edge"],
        ["docker", "独立容器桌面"],
        ["off", "关闭网页登录"],
      ],
    },
    { key: "allow_remote_http", label: "允许内网 HTTP 远程登录", kind: "switch" },
    {
      key: "driver_url",
      label: "远程 WebDriver 地址",
      kind: "text",
      placeholder: "http://muse-browser:4444",
      when: { field: "login_mode", values: ["auto", "embedded", "docker"] },
    },
    {
      key: "vnc_address",
      label: "VNC 地址",
      kind: "text",
      placeholder: "muse-browser:5900",
      when: { field: "login_mode", values: ["auto", "embedded"] },
    },
    {
      key: "vnc_password",
      label: "VNC 密码",
      kind: "secret",
      when: { field: "login_mode", values: ["auto", "embedded"] },
    },
  ],
  acp: [
    { key: "enabled", label: "启用 ACP 协议服务", kind: "switch" },
    { key: "allow_outside_cwd", label: "允许访问工作区外的文件", kind: "switch" },
    { key: "project_instructions", label: "读取项目指令（AGENTS.md）", kind: "switch" },
    { key: "persist_sessions", label: "持久化 ACP 会话", kind: "switch" },
    {
      key: "default_mode",
      label: "默认工作模式",
      kind: "select",
      options: [
        ["local_coding", "本地编码（local_coding）"],
        ["cloud_muse", "云端 Muse（cloud_muse）"],
      ],
    },
    {
      key: "approval_mode",
      label: "审批策略",
      kind: "select",
      options: [
        ["ask", "逐次确认（ask）"],
        ["read_only", "仅只读（read_only）"],
        ["auto", "自动批准（auto）"],
      ],
    },
    { key: "compact_threshold_chars", label: "上下文压缩阈值（字符）", kind: "number", min: 20000, max: 2000000, integer: true },
    { key: "warm_pool_size", label: "预热会话数", kind: "number", min: 0, max: 10, integer: true },
    { key: "remote_url", label: "远程桥接地址", kind: "text", placeholder: "https://muse.example.com", wide: true },
    { key: "remote_token", label: "远程桥接令牌", kind: "secret", wide: true },
  ],
  media: [
    { key: "retention_hours", label: "媒体缓存保留时长（小时，0 不自动清理）", kind: "number", min: 0, max: 8760, integer: true },
    { key: "upload_max_file_bytes", label: "单文件上传上限（MB）", kind: "number", min: 1048576, max: 536870912, unit: "mb" },
    { key: "upload_max_files", label: "单次上传文件数上限", kind: "number", min: 1, max: 50, integer: true },
  ],
  logging: [
    {
      key: "level",
      label: "日志级别",
      kind: "select",
      options: [
        ["DEBUG", "DEBUG（详细排障）"],
        ["INFO", "INFO（默认）"],
        ["WARNING", "WARNING（仅告警与错误）"],
        ["ERROR", "ERROR（仅错误）"],
      ],
    },
    {
      key: "format",
      label: "日志输出格式",
      kind: "select",
      options: [
        ["text", "纯文本（UTC 时间戳）"],
        ["json", "结构化 JSON"],
      ],
    },
  ],
  update: [
    { key: "repo", label: "GitHub 更新仓库", kind: "text", placeholder: "znc15/MuseConnect" },
    { key: "channel", label: "更新通道", kind: "select", options: [["stable", "正式版"], ["prerelease", "预览版"]] },
    { key: "check_interval_hours", label: "自动检查间隔（小时，0 仅手动）", kind: "number", min: 0, max: 168, integer: true },
    { key: "backup_keep", label: "更新前备份保留份数", kind: "number", min: 1, max: 30, integer: true },
    { key: "github_token", label: "GitHub Token（可选）", kind: "secret", wide: true },
    {
      key: "webhook_mode",
      label: "在线更新方式",
      kind: "select",
      options: [
        ["watchtower", "Watchtower API"],
        ["custom_post", "自定义 Webhook"],
      ],
    },
    { key: "webhook_url", label: "更新 Webhook 地址", kind: "text", placeholder: "http://watchtower:8080/v1/update" },
    { key: "webhook_secret", label: "Webhook 密钥", kind: "secret", wide: true },
  ],
  api: [
    apiSettingsFields.enabled,
    apiSettingsFields.keys,
    ...apiSettingsFields.basics,
    ...apiSettingsFields.files,
    ...apiSettingsFields.tools,
    ...apiSettingsFields.sessions,
  ],
} as const satisfies { [S in SettingsSection]: readonly SettingField<keyof SettingsSections[S] & string>[] };

const sectionLabels = {
  voice: "语音与多模态",
  muse: "Muse 行为",
  browser: "网页登录",
  acp: "ACP 接入",
  media: "媒体与存储",
  logging: "运行日志",
  update: "更新检查",
  api: "API 兼容",
};

export function isSettingsSection(section: string): section is SettingsSection {
  return isImChannel(section) || Object.hasOwn(sectionLabels, section);
}

export function settingsSectionLabel(section: string) {
  if (isImChannel(section)) return imPlatforms[section].label;
  return Object.hasOwn(sectionLabels, section) ? sectionLabels[section as keyof typeof sectionLabels] : section;
}

const sectionDefaults: Partial<Record<SettingsSection, SettingValues>> = {
  qq: {
    group_trigger_mode: "mention_or_keyword",
    group_trigger_keywords: "",
    group_context_messages: 12,
  },
  qq_bot: {
    group_trigger_mode: "mention_or_keyword",
    group_trigger_keywords: "",
    group_context_messages: 12,
  },
  browser: {
    login_mode: "auto",
    allow_remote_http: false,
    driver_url: "",
    vnc_address: "",
    vnc_password: "",
    has_vnc_password: false,
  },
  acp: {
    remote_url: "",
    remote_token: "",
    has_remote_token: false,
  },
  media: {
    retention_hours: 72,
    upload_max_file_bytes: 52428800,
    upload_max_files: 10,
  },
  logging: {
    level: "INFO",
    format: "text",
  },
  update: {
    repo: "",
    channel: "stable",
    github_token: "",
    check_interval_hours: 6,
    webhook_mode: "watchtower",
    webhook_url: "",
    webhook_secret: "",
    backup_keep: 5,
  },
  api: { tool_repeat_limit: 3, tool_nudge: true },
};

function withDefaults(values: Record<string, unknown>, defaults?: SettingValues): SettingValues {
  const merged: SettingValues = { ...defaults };
  for (const [key, value] of Object.entries(values)) {
    if (value !== undefined && value !== null) merged[key] = value as SettingValues[string];
  }
  return merged;
}

export function readSection(view: SettingsView, section: SettingsSection): SettingValues {
  if (section === "voice" && view.voice.tts_provider === undefined) return { ...view.voice, tts_provider: "edge" };
  const saved = isImChannel(section) ? view.channels[section] : view[section];
  return withDefaults(saved ?? {}, sectionDefaults[section]);
}

export function formatNumberInput(field: Extract<SettingField, { kind: "number" }>, raw: unknown): string {
  if (raw === undefined || raw === null || raw === "") return "";
  const numeric = Number(raw);
  if (!Number.isFinite(numeric)) return String(raw);
  if (field.unit === "mb") {
    const mb = numeric / BYTES_PER_MB;
    return String(Number(mb.toFixed(2)));
  }
  return String(numeric);
}

export function numberFieldBounds(field: Extract<SettingField, { kind: "number" }>) {
  if (field.unit === "mb") {
    return {
      min: Number((field.min / BYTES_PER_MB).toFixed(2)),
      max: Number((field.max / BYTES_PER_MB).toFixed(2)),
      step: field.min >= BYTES_PER_MB ? 1 : 0.1,
    };
  }
  return {
    min: field.min,
    max: field.max,
    step: field.integer ? 1 : ("any" as const),
  };
}

export function isSettingFieldVisible(
  { when }: SettingField,
  saved: SettingValues,
  edits?: Record<string, SettingValue>,
) {
  if (when === undefined) return true;
  if (typeof when === "string") return (edits?.mode ?? saved.mode) === when;
  const value = edits?.[when.field] ?? saved[when.field];
  if ("value" in when) return value === when.value;
  return typeof value === "string" && when.values.includes(value);
}

export function ttsPreviewVoice(view: SettingsView, edits?: SettingsEdits["voice"]): SettingValues {
  const saved = readSection(view, "voice");
  const voice: SettingValues = {};
  for (const field of ttsFields) {
    if (!isSettingFieldVisible(field, saved, edits)) continue;
    // Omitting an untouched secret lets the server use its stored value.
    const value = edits?.[field.key] ?? (field.kind === "secret" ? undefined : saved[field.key]);
    if (value !== undefined) voice[field.key] = value;
  }
  return voice;
}

export interface SettingIssue {
  section: SettingsSection;
  key: string;
  message: string;
}

export interface SettingChange {
  section: SettingsSection;
  field: SettingField;
  before: string;
  after: string;
}

export function settingField(section: SettingsSection, key: string): SettingField | undefined {
  if (isImChannel(section)) {
    if (key === "enabled") return enabledField;
    const access = accessFields.find((field) => field.key === key);
    if (access) return access;
  }
  return settingsFields[section].find((field) => field.key === key);
}

function describeChange(
  section: SettingsSection,
  field: SettingField,
  saved: SettingValues,
  value: SettingValue,
): SettingChange {
  const previous = saved[field.key];
  if (field.kind === "secret") {
    const configured = saved[`has_${field.key}`] === true;
    return {
      section,
      field,
      before: configured ? "已配置" : "未配置",
      after: !value ? "清除" : configured ? "替换" : "新增",
    };
  }
  // URLs, account lists and custom request templates can include private data.
  if (field.kind === "textarea" || (field.kind === "text" && (isImChannel(section) || /_(url|address)$/.test(field.key)))) {
    return {
      section,
      field,
      before: previous ? "已填写" : "未填写",
      after: !value ? "清空" : previous ? "已修改" : "新增",
    };
  }
  if (field.kind === "number" && field.unit === "mb") {
    const beforeMb = formatNumberInput(field, previous);
    const afterMb = String(value).trim();
    return {
      section,
      field,
      before: beforeMb ? `${beforeMb} MB` : "空",
      after: afterMb ? `${afterMb} MB` : "空",
    };
  }
  function label(v: string | boolean | number) {
    if (field.kind === "switch") return v ? "开启" : "关闭";
    if (field.kind === "select") return field.options.find(([key]) => key === v)?.[1] ?? String(v);
    return v === "" || v == null ? "空" : String(v);
  }
  return { section, field, before: label(previous), after: label(value) };
}

export function settingsPatch(view: SettingsView, edits: SettingsEdits) {
  const patch: Record<string, unknown> = {};
  const changes: SettingChange[] = [];
  let issue: SettingIssue | undefined;
  const channels: Partial<Record<ImChannel, object>> = {};
  for (const section of Object.keys(edits) as SettingsSection[]) {
    const saved = readSection(view, section);
    const delta: Record<string, string | boolean | number> = {};
    for (const [key, value] of Object.entries(edits[section] ?? {})) {
      const field = settingField(section, key);
      // Keep inactive drafts for switching back, but never submit hidden fields or secret clears.
      if (!field || !isSettingFieldVisible(field, saved, edits[section])) continue;
      if (field.kind === "number") {
        const rawNumber = value === "" ? NaN : Number(value);
        const converted = field.unit === "mb" ? Math.round(rawNumber * BYTES_PER_MB) : rawNumber;
        if (Number.isFinite(converted) && converted === saved[key]) continue;
        changes.push(describeChange(section, field, saved, value));
        if (
          !Number.isFinite(rawNumber) ||
          converted < field.min ||
          converted > field.max ||
          (field.integer && !Number.isInteger(converted))
        ) {
          if (field.unit === "mb") {
            const bounds = numberFieldBounds(field);
            issue ??= { section, key, message: `请输入 ${bounds.min} 至 ${bounds.max} MB 之间的数值。` };
          } else {
            issue ??= {
              section,
              key,
              message: `请输入 ${field.min} 至 ${field.max} 之间的${field.integer ? "整数" : "数值"}。`,
            };
          }
          continue;
        }
        delta[key] = converted;
      } else {
        changes.push(describeChange(section, field, saved, value));
        if (section === "voice" && key === "tts_api_key" && value === "") {
          delta.clear_tts_api_key = true;
        } else if (section === "update" && key === "github_token" && value === "") {
          delta.clear_github_token = true;
        } else if (section === "update" && key === "webhook_secret" && value === "") {
          delta.clear_webhook_secret = true;
        } else if (section === "browser" && key === "vnc_password" && value === "") {
          delta.clear_vnc_password = true;
        } else {
          delta[key] = value;
        }
      }
    }
    if (!Object.keys(delta).length) continue;
    if (isImChannel(section)) channels[section] = delta;
    else patch[section] = delta;
  }
  if (Object.keys(channels).length) patch.channels = channels;
  return { patch, changes, issue };
}
