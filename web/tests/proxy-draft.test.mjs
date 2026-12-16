import test from "node:test";
import assert from "node:assert/strict";
import { proxyDraft, proxyFieldErrors, proxyPayload, proxyRoutePreview } from "../src/lib/proxy-draft.ts";

const rule = (overrides = {}) => ({
  mode: "inherit", url: "", url_masked: "", effective_action: "direct",
  effective_proxy_masked: "", note: "", ...overrides,
});

const view = {
  enabled: true,
  proxy_only: false,
  default_proxy_masked: "http://user:***@proxy:8080",
  default_has_auth: true,
  no_proxy: "localhost",
  source: "runtime",
  services: {
    muse: rule({ mode: "inherit", effective_action: "proxy", effective_proxy_masked: "http://user:***@proxy:8080" }),
    telegram: rule({ mode: "direct" }),
    stt: rule({ mode: "custom", url_masked: "http://127.0.0.1:7890" }),
    tts: rule({ mode: "inherit" }),
    onebot_media: rule({ mode: "inherit" }),
  },
};

test("converts a config view into an editable draft and payload", () => {
  const draft = proxyDraft(view);
  assert.equal(draft.default_proxy, "http://user:***@proxy:8080");
  assert.equal(draft.services.stt.url, "http://127.0.0.1:7890");
  assert.equal(draft.services.muse.mode, "inherit");

  const payload = proxyPayload({
    ...draft,
    enabled: false,
    default_proxy: "  http://proxy:8080  ",
    no_proxy: " localhost ",
    services: { ...draft.services, muse: { mode: "custom", url: " http://custom:1 " }, tts: { mode: "direct", url: "ignored" } },
  });
  assert.equal(payload.default_proxy, "http://proxy:8080");
  assert.equal(payload.no_proxy, "localhost");
  assert.deepEqual(payload.services.muse, { mode: "custom", url: "http://custom:1" });
  assert.deepEqual(payload.services.tts, { mode: "direct", url: "" });
});

test("validates proxy addresses and password replacement", () => {
  const draft = proxyPayload(proxyDraft(view));
  assert.deepEqual(proxyFieldErrors(draft, view), {});

  const bad = proxyPayload({
    ...draft,
    default_proxy: "ftp://proxy:21",
    services: { ...draft.services, stt: { mode: "custom", url: "" } },
  });
  const errors = proxyFieldErrors(bad, view);
  assert.ok(errors.default_proxy);
  assert.equal(errors.stt, "请填写自定义代理地址。");

  const changedPassword = proxyPayload({ ...draft, default_proxy: "http://user:***@proxy:8080" });
  assert.equal(proxyFieldErrors(changedPassword, view).default_proxy, undefined);
  const editedUser = proxyPayload({ ...draft, default_proxy: "http://other:***@proxy:8080" });
  assert.match(proxyFieldErrors(editedUser, view).default_proxy, /密码/);
});

test("previews saved and dirty routes with proxy-only blocking", () => {
  const draft = proxyPayload(proxyDraft(view));
  assert.equal(proxyRoutePreview(view, draft, "muse", false).label, "经由代理");
  assert.equal(proxyRoutePreview(view, draft, "telegram", false).label, "直连");

  const forced = proxyPayload({ ...draft, proxy_only: true, services: { ...draft.services, telegram: { mode: "direct", url: "" } } });
  assert.equal(proxyRoutePreview(view, forced, "telegram", true).label, "仅走代理强制接管");
  const blocked = proxyPayload({ ...forced, default_proxy: "", services: { ...draft.services, telegram: { mode: "direct", url: "" } } });
  assert.equal(proxyRoutePreview(view, blocked, "telegram", true).label, "已拦截：缺少代理");

  const invalid = proxyPayload({ ...draft, services: { ...draft.services, tts: { mode: "custom", url: "bad" } } });
  assert.equal(proxyRoutePreview(view, invalid, "tts", true).label, "代理地址无效");
});
