import { imPlatforms, isImChannel } from "./channels";
import type { ImChannel, SettingsView } from "./contracts";

type SettingsSections = SettingsView["channels"] & Pick<SettingsView, "voice" | "muse" | "acp" | "update">;
export type SettingsSection = keyof SettingsSections;
export type SettingValue = string | boolean;
export type SettingsEdits = Partial<Record<SettingsSection, Record<string, SettingValue>>>;

export type SettingField<Key extends string = string> = {
  key: Key;
  label: string;
  hint?: string;
  when?: "forward" | "webhook";
} & (
  | { kind: "text"; placeholder?: string; presets?: readonly string[] }
  | { kind: "secret" | "switch" }
  | { kind: "select"; options: ReadonlyArray<readonly [value: string, label: string]> }
  | { kind: "number"; min: number; max: number; integer?: boolean }
);

export const accessFields = [
  { key: "admin_users", label: "管理员 ID", kind: "text" },
  { key: "allowed_users", label: "允许的用户 ID", kind: "text" },
  { key: "allowed_groups", label: "允许的群组 ID", kind: "text" },
] as const;

export const settingsFields = {
  qq: [
    { key: "mode", label: "连接方式", kind: "select", options: [["reverse", "反向 WebSocket"], ["forward", "正向 WebSocket"]] },
    { key: "forward_ws_url", label: "正向 WebSocket 地址", kind: "text", when: "forward", placeholder: "ws://127.0.0.1:3001" },
    { key: "access_token", label: "Access Token", kind: "secret" },
  ],
  qq_bot: [
    { key: "mode", label: "连接方式", kind: "select", options: [["websocket", "WebSocket"], ["webhook", "Webhook"]] },
    { key: "app_id", label: "App ID", kind: "text" },
    { key: "client_secret", label: "Client Secret", kind: "secret" },
    { key: "sandbox", label: "沙箱模式", kind: "switch" },
  ],
  telegram: [
    { key: "bot_token", label: "Bot Token", kind: "secret" },
    { key: "parse_mode", label: "消息格式", kind: "select", options: [["HTML", "HTML"], ["PLAIN", "纯文本（PLAIN）"]] },
    { key: "sync_commands", label: "自动同步 Bot 命令", kind: "switch" },
    { key: "reactions_enabled", label: "启用消息回应", kind: "switch" },
    { key: "reaction_approvals", label: "用消息回应处理审批", kind: "switch" },
  ],
  feishu: [
    { key: "mode", label: "连接方式", kind: "select", options: [["long_connection", "长连接（推荐 · 免公网域名）"], ["webhook", "Webhook"]] },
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
  discord: [{ key: "bot_token", label: "Bot Token", kind: "secret" }],
  voice: [
    { key: "stt_api_base_url", label: "STT API 地址", kind: "text", placeholder: "https://api.example.com/v1" },
    { key: "stt_api_key", label: "STT API Key", kind: "secret" },
    { key: "stt_model", label: "识别模型", kind: "text" },
    { key: "stt_language", label: "识别语言", kind: "text", placeholder: "zh" },
    { key: "tts_voice", label: "音色", kind: "text", presets: ["zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural", "en-US-JennyNeural"] },
    { key: "tts_rate", label: "语速", kind: "text", placeholder: "+0%" },
    { key: "tts_default_mode", label: "默认回复方式", kind: "select", options: [["auto", "跟随语音输入"], ["on", "始终发送语音"], ["off", "仅发送文字"]] },
  ],
  muse: [
    { key: "watch_interval_sec", label: "轮询间隔（秒）", kind: "number", min: 0.5, max: 60, hint: "每隔多久检查一次 Muse 主动消息。" },
    { key: "reply_timeout_sec", label: "回复超时（秒）", kind: "number", min: 10, max: 900, hint: "发出消息后，等待 Muse 回复的最长时间。" },
    { key: "reply_quiet_sec", label: "文本静默窗口（秒）", kind: "number", min: 0.2, max: 30, hint: "文本停止更新多久后，将当前回复视为完整。" },
    { key: "media_quiet_sec", label: "媒体静默窗口（秒）", kind: "number", min: 1, max: 120, hint: "合并同一条回复中陆续生成的媒体时，等待下一项媒体的时间。" },
  ],
  acp: [
    { key: "enabled", label: "启用 ACP", kind: "switch" },
    { key: "default_mode", label: "默认工作模式", kind: "select", options: [["local_coding", "本地编码（local_coding）"], ["cloud_muse", "云端 Muse（cloud_muse）"]] },
    { key: "approval_mode", label: "审批策略", kind: "select", options: [["ask", "逐次确认（ask）"], ["read_only", "仅只读（read_only）"], ["auto", "自动批准（auto）"]] },
    { key: "allow_outside_cwd", label: "允许访问工作区外的文件", kind: "switch" },
    { key: "project_instructions", label: "读取项目指令（AGENTS.md）", kind: "switch" },
    { key: "persist_sessions", label: "持久化会话", kind: "switch" },
    { key: "compact_threshold_chars", label: "上下文压缩阈值（字符）", kind: "number", min: 20000, max: 2000000, integer: true },
    { key: "warm_pool_size", label: "预热会话数", kind: "number", min: 0, max: 10, integer: true },
  ],
  update: [{ key: "repo", label: "GitHub 更新仓库", kind: "text", placeholder: "znc15/MuseConnect", hint: "填写 owner/repo，例如 znc15/MuseConnect。" }],
} as const satisfies { [S in SettingsSection]: readonly SettingField<keyof SettingsSections[S] & string>[] };

const sectionLabels = { voice: "语音与多模态", muse: "Muse 行为", acp: "ACP", update: "更新检查" };

export function isSettingsSection(section: string): section is SettingsSection {
  return isImChannel(section) || Object.hasOwn(sectionLabels, section);
}

export function settingsSectionLabel(section: string) {
  if (isImChannel(section)) return imPlatforms[section].label;
  return Object.hasOwn(sectionLabels, section) ? sectionLabels[section as keyof typeof sectionLabels] : section;
}

export function readSection(view: SettingsView, section: SettingsSection): Record<string, string | boolean | number> {
  return isImChannel(section) ? view.channels[section] : view[section];
}

export interface SettingIssue {
  section: SettingsSection;
  key: string;
  message: string;
}

export function settingsPatch(edits: SettingsEdits): { patch: Record<string, unknown>; issue?: SettingIssue } {
  const patch: Record<string, unknown> = {};
  const channels: Partial<Record<ImChannel, object>> = {};
  for (const section of Object.keys(edits) as SettingsSection[]) {
    const delta: Record<string, string | boolean | number> = {};
    for (const [key, value] of Object.entries(edits[section] ?? {})) {
      const field: SettingField | undefined = settingsFields[section].find((candidate) => candidate.key === key);
      if (field?.kind === "number") {
        const number = value === "" ? NaN : Number(value);
        if (!Number.isFinite(number) || number < field.min || number > field.max || field.integer && !Number.isInteger(number)) {
          return { patch, issue: { section, key, message: `请输入 ${field.min} 至 ${field.max} 之间的${field.integer ? "整数" : "数值"}。` } };
        }
        delta[key] = number;
      } else delta[key] = value;
    }
    if (isImChannel(section)) channels[section] = delta;
    else patch[section] = delta;
  }
  if (Object.keys(channels).length) patch.channels = channels;
  return { patch };
}
