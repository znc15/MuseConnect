import test from "node:test";
import assert from "node:assert/strict";
import {
  channelLabel, cookieStatus, fileSize, proxyEndpoint, proxyHasCredentials, sessionTitle, topupText, versionLabel,
} from "../src/lib/presentation.ts";

test("formats versions and session titles", () => {
  assert.equal(versionLabel("v0.11.1"), "v0.11.1");
  assert.equal(versionLabel("V1.2.0"), "v1.2.0");
  assert.equal(sessionTitle({ is_main: true, title: "ignored" }), "主对话");
  assert.equal(sessionTitle({ is_main: false, title: "项目甲" }), "项目甲");
  assert.equal(sessionTitle({ is_main: false, title: "" }), "未命名对话");
});

test("describes gateway cookie states", () => {
  assert.deepEqual(cookieStatus(undefined), { label: "待获取", tone: "neutral" });
  assert.deepEqual(cookieStatus({ cookie_present: false, authenticated: false }), { label: "未配置", tone: "warning" });
  assert.deepEqual(cookieStatus({ cookie_present: true, authenticated: true }), { label: "验证通过", tone: "success" });
  assert.deepEqual(cookieStatus({ cookie_present: true, authenticated: false, last_error: "Cookie expired" }),
    { label: "已过期或失效", tone: "error" });
  assert.deepEqual(cookieStatus({ cookie_present: true, authenticated: false, last_error: "HTTP 401" }),
    { label: "验证失败", tone: "error" });
  assert.deepEqual(cookieStatus({ cookie_present: true, authenticated: false, last_error: "timeout" }),
    { label: "已配置，待验证", tone: "warning" });
});

test("shows the top-up as a ratio with Muse's own token wording", () => {
  // 1.22e9 units that Muse words as 30B tokens: the raw number must never be shown as tokens.
  assert.deepEqual(
    topupText({ topup_balance: 1222907195, topup_total: 1240000000, topup_label: "1% used (30B tokens left)" }),
    { value: "剩余 98.6%", detail: "1% used (30B tokens left)" },
  );
  // A sample saved before the label was read.
  assert.deepEqual(topupText({ topup_balance: 5000, topup_total: 10000 }), { value: "剩余 50%", detail: "" });
  assert.deepEqual(topupText({ topup_balance: 0, topup_total: 10000, topup_label: "" }), { value: "剩余 0%", detail: "" });
  assert.deepEqual(topupText({ topup_balance: 1, topup_total: 10000000 }), { value: "剩余 <0.1%", detail: "" });
  assert.deepEqual(topupText({ topup_balance: 12, topup_total: 10 }), { value: "剩余 100%", detail: "" });
  assert.deepEqual(topupText({ topup_balance: null, topup_total: null, topup_label: " 30B tokens left " }),
    { value: "30B tokens left", detail: "" });
  assert.deepEqual(topupText({ topup_balance: 1234567, topup_total: null }), { value: "1,234,567", detail: "原始值" });
  assert.deepEqual(topupText({ topup_balance: 5, topup_total: 0 }), { value: "5", detail: "原始值" });
  assert.equal(topupText({ topup_balance: null, topup_total: null }), null);
});

test("reads an account exit without exposing its credentials", () => {
  assert.equal(proxyHasCredentials(" exit.example:1080:user:p@ss:word "), true);
  assert.equal(proxyHasCredentials("exit.example:1080:user"), true);
  assert.equal(proxyHasCredentials("exit.example:1080"), false);
  assert.equal(proxyHasCredentials("[2001:db8::1]:1080"), false);
  assert.equal(proxyHasCredentials("[2001:db8::1]:1080:user:pw"), true);
  assert.equal(proxyHasCredentials("socks5://user:pw@exit.example:1080"), true);
  assert.equal(proxyHasCredentials("socks5://exit.example:1080"), false);
  assert.equal(proxyHasCredentials(""), false);
  assert.equal(proxyEndpoint("exit.example:1080:user:***"), "exit.example:1080");
  assert.equal(proxyEndpoint(" [2001:db8::1]:1080:user:*** "), "[2001:db8::1]:1080");
  assert.equal(proxyEndpoint("exit.example:1080"), "exit.example:1080");
  assert.equal(proxyEndpoint(""), "");
});

test("formats file sizes and falls back for invalid dates", () => {
  assert.equal(fileSize(512), "512 B");
  assert.equal(fileSize(1536), "1.5 KB");
  assert.equal(fileSize(1024 * 1024 * 2), "2.0 MB");
  assert.equal(channelLabel("slack"), "Slack");
});
