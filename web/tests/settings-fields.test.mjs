import test from "node:test";
import assert from "node:assert/strict";
import {
  isSettingFieldVisible, isSettingsSection, settingField, settingsPatch,
  settingsSectionLabel, ttsFieldsFor, ttsPreviewVoice,
} from "../src/lib/settings-fields.ts";

const view = {
  channels: {
    qq: { mode: "reverse", forward_ws_url: "", access_token: "", has_access_token: true },
    qq_bot: {}, telegram: {}, feishu: {}, dingtalk: {}, discord: {},
    wecom: {}, slack: {}, matrix: {}, whatsapp: {}, line: {},
  },
  voice: {
    tts_provider: "openai", tts_api_base_url: "", tts_api_key: "", has_tts_api_key: true,
    tts_model: "", tts_language: "", tts_voice: "", tts_rate: "+0%",
  },
  muse: { yolo_mode: false },
  acp: {},
  update: { repo: "a/b", channel: "stable", github_token: "", has_github_token: false, check_interval_hours: 6,
    webhook_mode: "watchtower", webhook_url: "", webhook_secret: "", has_webhook_secret: false, backup_keep: 5 },
  api: { tool_repeat_limit: 3, tool_nudge: true },
};

test("recognizes sections and labels", () => {
  assert.equal(isSettingsSection("telegram"), true);
  assert.equal(isSettingsSection("voice"), true);
  assert.equal(isSettingsSection("unknown"), false);
  assert.equal(settingsSectionLabel("line"), "LINE");
  assert.equal(settingsSectionLabel("voice"), "语音与多模态");
  assert.equal(settingsSectionLabel("other"), "other");
});

test("resolves channel and core fields", () => {
  assert.equal(settingField("qq", "enabled")?.kind, "switch");
  assert.equal(settingField("discord", "admin_users")?.label, "管理员 ID");
  assert.equal(settingField("api", "tool_repeat_limit")?.kind, "number");
  assert.equal(settingField("api", "missing"), undefined);
});

test("evaluates conditional field visibility", () => {
  const forwardUrl = settingField("qq", "forward_ws_url");
  assert.equal(isSettingFieldVisible(forwardUrl, { mode: "reverse" }), false);
  assert.equal(isSettingFieldVisible(forwardUrl, { mode: "forward" }), true);
  assert.equal(isSettingFieldVisible(forwardUrl, { mode: "reverse" }, { mode: "forward" }), true);
  const language = ttsFieldsFor("custom").find((field) => field.key === "tts_language");
  assert.equal(isSettingFieldVisible(language, { tts_provider: "custom" }), true);
  assert.equal(isSettingFieldVisible(language, { tts_provider: "openai" }), false);
});

test("builds TTS preview without untouched secrets", () => {
  const preview = ttsPreviewVoice(view, { tts_api_key: "new-key" });
  assert.equal(preview.tts_provider, "openai");
  assert.equal(preview.tts_api_key, "new-key");
  const untouched = ttsPreviewVoice(view);
  assert.equal(Object.hasOwn(untouched, "tts_api_key"), false);
});

test("builds patches, ignores hidden fields, clears secrets and validates numbers", () => {
  const hidden = settingsPatch(view, { qq: { forward_ws_url: "ws://ignored" } });
  assert.deepEqual(hidden.patch, {});
  assert.equal(hidden.changes.length, 0);

  const secret = settingsPatch(view, { voice: { tts_api_key: "" } });
  assert.deepEqual(secret.patch, { voice: { clear_tts_api_key: true } });
  assert.equal(secret.changes[0].before, "已配置");
  assert.equal(secret.changes[0].after, "清除");

  const invalid = settingsPatch(view, { api: { tool_repeat_limit: "99" } });
  assert.equal(invalid.issue?.key, "tool_repeat_limit");
  assert.deepEqual(invalid.patch, {});

  const valid = settingsPatch(view, { qq: { mode: "forward", forward_ws_url: "ws://127.0.0.1:3001" }, api: { tool_nudge: false } });
  assert.deepEqual(valid.patch, {
    channels: { qq: { mode: "forward", forward_ws_url: "ws://127.0.0.1:3001" } },
    api: { tool_nudge: false },
  });
  assert.equal(valid.issue, undefined);
});
