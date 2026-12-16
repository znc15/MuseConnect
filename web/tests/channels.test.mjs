import test from "node:test";
import assert from "node:assert/strict";
import { channelLabel, channelState, imChannels, imPlatforms, isImChannel } from "../src/lib/channels.ts";

test("declares all eleven IM channels", () => {
  assert.equal(imChannels.length, 11);
  assert.deepEqual(new Set(imChannels), new Set([
    "qq", "qq_bot", "telegram", "feishu", "dingtalk", "discord",
    "wecom", "slack", "matrix", "whatsapp", "line",
  ]));
  assert.ok(Object.values(imPlatforms).every((item) => item.label && item.tag && item.protocol && item.icon));
});

test("validates and labels channels", () => {
  assert.equal(isImChannel("telegram"), true);
  assert.equal(isImChannel("web"), false);
  assert.equal(isImChannel("toString"), false);
  assert.equal(channelLabel("matrix"), "Matrix");
  assert.equal(channelLabel("web"), "网页");
  assert.equal(channelLabel("custom"), "custom");
});

test("maps channel status to state label and tone", () => {
  assert.deepEqual(channelState(undefined), { id: "unknown", label: "未报告", tone: "neutral" });
  assert.deepEqual(channelState({ enabled: false, connected: true }), { id: "disabled", label: "未启用", tone: "neutral" });
  assert.deepEqual(channelState({ enabled: true, connected: true }), { id: "connected", label: "已连接", tone: "success" });
  assert.deepEqual(channelState({ enabled: true, connected: false }), { id: "waiting", label: "已启用未连接", tone: "warning" });
});
