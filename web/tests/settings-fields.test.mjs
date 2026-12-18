import test from "node:test";
import assert from "node:assert/strict";
import {
  formatNumberInput, isSettingFieldVisible, isSettingsSection, numberFieldBounds,
  settingField, settingsPatch, settingsSectionLabel, ttsFieldsFor, ttsPreviewVoice,
} from "../src/lib/settings-fields.ts";

const view = {
  channels: {
    qq: {
      mode: "reverse",
      forward_ws_url: "",
      access_token: "",
      has_access_token: true,
      group_trigger_mode: "mention_or_keyword",
      group_trigger_keywords: "",
      group_context_messages: 12,
    },
    qq_bot: {
      group_trigger_mode: "mention_or_keyword",
      group_trigger_keywords: "",
      group_context_messages: 12,
    },
    telegram: { reactions_enabled: true, reaction_approvals: true },
    feishu: {}, dingtalk: {}, discord: {},
    wecom: {}, slack: {}, matrix: {}, whatsapp: {}, line: {},
  },
  voice: {
    tts_provider: "openai", tts_api_base_url: "", tts_api_key: "", has_tts_api_key: true,
    tts_model: "", tts_language: "", tts_voice: "", tts_rate: "+0%",
  },
  muse: { yolo_mode: false },
  browser: {
    login_mode: "auto", allow_remote_http: false, driver_url: "", vnc_address: "",
    vnc_password: "", has_vnc_password: false,
  },
  acp: { remote_url: "", remote_token: "", has_remote_token: false },
  media: { retention_hours: 72, upload_max_file_bytes: 52428800, upload_max_files: 10 },
  logging: { level: "INFO", format: "text" },
  update: { repo: "a/b", channel: "stable", github_token: "", has_github_token: false, check_interval_hours: 6,
    webhook_mode: "watchtower", webhook_url: "", webhook_secret: "", has_webhook_secret: false, backup_keep: 5 },
  api: {
    files_enabled: true, file_max_bytes: 2097152, file_total_bytes: 20971520,
    tools_enabled: true, tool_repeat_limit: 3, tool_nudge: true,
  },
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

test("shows only the browser fields the mode can use", () => {
  assert.equal(isSettingsSection("browser"), true);
  assert.equal(settingsSectionLabel("browser"), "网页登录");
  const driver = settingField("browser", "driver_url");
  const address = settingField("browser", "vnc_address");
  const password = settingField("browser", "vnc_password");
  for (const mode of ["auto", "embedded", "docker"]) {
    assert.equal(isSettingFieldVisible(driver, { login_mode: mode }), true, mode);
  }
  assert.equal(isSettingFieldVisible(driver, { login_mode: "cdp" }), false);
  assert.equal(isSettingFieldVisible(address, { login_mode: "docker" }), false);
  assert.equal(isSettingFieldVisible(address, { login_mode: "embedded" }), true);
  assert.equal(isSettingFieldVisible(password, { login_mode: "chrome" }), false);
  assert.equal(isSettingFieldVisible(password, { login_mode: "auto" }), true);
});

test("builds browser patches, masks addresses and clears the VNC password", () => {
  const mode = settingsPatch(view, { browser: { login_mode: "cdp", allow_remote_http: true } });
  assert.deepEqual(mode.patch, { browser: { login_mode: "cdp", allow_remote_http: true } });
  assert.equal(mode.issue, undefined);

  const clear = settingsPatch(view, { browser: { vnc_password: "" } });
  assert.deepEqual(clear.patch, { browser: { clear_vnc_password: true } });
  assert.equal(clear.changes[0].after, "清除");

  const address = settingsPatch(view, { browser: { vnc_address: "vnc.internal:5900" } });
  assert.deepEqual(address.patch, { browser: { vnc_address: "vnc.internal:5900" } });
  assert.deepEqual(
    { before: address.changes[0].before, after: address.changes[0].after },
    { before: "未填写", after: "新增" },
  );
  assert.equal(JSON.stringify(address.changes).includes("vnc.internal"), false);

  const hidden = settingsPatch(view, { browser: { login_mode: "chrome", vnc_address: "ignored:5900" } });
  assert.deepEqual(hidden.patch, { browser: { login_mode: "chrome" } });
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

test("evaluates QQ OneBot and Official QQ Bot group trigger fields and bounds", () => {
  for (const section of ["qq", "qq_bot"]) {
    const keywords = settingField(section, "group_trigger_keywords");
    assert.equal(
      isSettingFieldVisible(keywords, { group_trigger_mode: "mention_or_keyword" }),
      true,
      section,
    );
    assert.equal(
      isSettingFieldVisible(keywords, { group_trigger_mode: "all" }),
      false,
      section,
    );

    const ignored = settingsPatch(view, {
      [section]: { group_trigger_mode: "all", group_trigger_keywords: "muse" },
    });
    assert.deepEqual(ignored.patch, { channels: { [section]: { group_trigger_mode: "all" } } });
    assert.equal(ignored.issue, undefined);

    const tooMany = settingsPatch(view, { [section]: { group_context_messages: "51" } });
    assert.equal(tooMany.issue?.key, "group_context_messages");
    assert.deepEqual(tooMany.patch, {});

    const ok = settingsPatch(view, {
      [section]: { group_trigger_keywords: "muse,助手", group_context_messages: "20" },
    });
    assert.deepEqual(ok.patch, {
      channels: { [section]: { group_trigger_keywords: "muse,助手", group_context_messages: 20 } },
    });
    assert.equal(ok.issue, undefined);
  }
});

test("offers Edge TTS Chinese voices and speed choices", () => {
  const edge = ttsFieldsFor("edge");
  const voice = edge.find((field) => field.key === "tts_voice");
  assert.equal(voice?.kind, "select");
  assert.deepEqual(voice?.options.slice(0, 6).map(([value]) => value), [
    "zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural", "zh-CN-YunxiNeural",
    "zh-CN-YunjianNeural", "zh-CN-YunyangNeural", "zh-CN-YunxiaNeural",
  ]);
  assert.equal(voice?.options.some(([value]) => value === "zh-HK-WanLungNeural"), true);

  const rate = edge.find((field) => field.key === "tts_rate");
  assert.equal(rate?.kind, "select");
  assert.deepEqual(rate?.options.map(([value]) => value), [
    "-50%", "-25%", "+0%", "+25%", "+50%", "+100%",
  ]);
  assert.equal(isSettingFieldVisible(rate, { tts_provider: "edge" }), true);
  assert.equal(isSettingFieldVisible(rate, { tts_provider: "cartesia" }), false);
  assert.equal(ttsFieldsFor("openai").find((field) => field.key === "tts_voice")?.kind, "text");
});

test("recognizes media, logging, acp remote fields and boolean visibility", () => {
  assert.equal(isSettingsSection("media"), true);
  assert.equal(isSettingsSection("logging"), true);
  assert.equal(settingsSectionLabel("media"), "媒体与存储");
  assert.equal(settingsSectionLabel("logging"), "运行日志");
  assert.equal(settingField("acp", "remote_url")?.kind, "text");
  assert.equal(settingField("acp", "remote_token")?.kind, "secret");

  const fileMax = settingField("api", "file_max_bytes");
  const repeatLimit = settingField("api", "tool_repeat_limit");
  const reactionApprovals = settingField("telegram", "reaction_approvals");
  assert.equal(isSettingFieldVisible(fileMax, { files_enabled: true }), true);
  assert.equal(isSettingFieldVisible(fileMax, { files_enabled: false }), false);
  assert.equal(isSettingFieldVisible(repeatLimit, { tools_enabled: true }, { tools_enabled: false }), false);
  assert.equal(isSettingFieldVisible(reactionApprovals, { reactions_enabled: false }), false);

  const collapsed = settingsPatch(view, {
    api: { files_enabled: false, file_max_bytes: "999" },
    telegram: { reactions_enabled: false, reaction_approvals: false },
  });
  assert.deepEqual(collapsed.patch, {
    api: { files_enabled: false },
    channels: { telegram: { reactions_enabled: false } },
  });
  assert.equal(collapsed.issue, undefined);
});

test("converts MB inputs to bytes, formats diffs, and validates bounds", () => {
  const apiFileMax = settingField("api", "file_max_bytes");
  const mediaUploadMax = settingField("media", "upload_max_file_bytes");
  assert.equal(formatNumberInput(apiFileMax, 2097152), "2");
  assert.equal(formatNumberInput(mediaUploadMax, 52428800), "50");
  assert.deepEqual(numberFieldBounds(mediaUploadMax), { min: 1, max: 512, step: 1 });

  const unchanged = settingsPatch(view, { api: { file_max_bytes: "2" } });
  assert.deepEqual(unchanged.patch, {});
  assert.equal(unchanged.changes.length, 0);

  const updated = settingsPatch(view, {
    api: { file_max_bytes: "5" },
    media: { upload_max_file_bytes: "100", retention_hours: "168" },
    logging: { level: "DEBUG", format: "json" },
    acp: { remote_url: "https://bridge.example.com" },
  });
  assert.equal(updated.issue, undefined);
  assert.deepEqual(updated.patch, {
    api: { file_max_bytes: 5242880 },
    media: { upload_max_file_bytes: 104857600, retention_hours: 168 },
    logging: { level: "DEBUG", format: "json" },
    acp: { remote_url: "https://bridge.example.com" },
  });
  const apiChange = updated.changes.find((c) => c.field.key === "file_max_bytes");
  assert.deepEqual({ before: apiChange?.before, after: apiChange?.after }, { before: "2 MB", after: "5 MB" });
  const remoteChange = updated.changes.find((c) => c.field.key === "remote_url");
  assert.deepEqual({ before: remoteChange?.before, after: remoteChange?.after }, { before: "未填写", after: "新增" });

  const outOfRange = settingsPatch(view, { media: { upload_max_file_bytes: "600" } });
  assert.equal(outOfRange.issue?.key, "upload_max_file_bytes");
  assert.match(outOfRange.issue?.message ?? "", /MB/);
  assert.deepEqual(outOfRange.patch, {});
});
