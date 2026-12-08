import { useState, type ClipboardEvent, type FormEvent } from "react";
import { ArrowUpRight, Braces, Chrome, KeyRound, LoaderCircle, ShieldCheck } from "lucide-react";
import { BouncyAccordion } from "@/components/motion/bouncy-accordion";
import { Button } from "@/components/motion/button/base";
import { Badge, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import type { Resource } from "@/hooks/use-resource";
import { ApiError, type ConsoleApi } from "@/lib/api";
import type { GatewayStatus, Status } from "@/lib/contracts";
import { cookieStatus, stampLabel } from "@/lib/presentation";

function Steps({ firefox }: { firefox?: boolean }) {
  return (
    <ol className="cookie-steps">
      <li>登录 <a href="https://muse.ai" target="_blank" rel="noreferrer">muse.ai <ArrowUpRight size={13} /></a>，按 <kbd>F12</kbd> 打开开发者工具。</li>
      <li>{firefox ? <>进入「存储」→「Cookie」，选择 <code>https://muse.ai</code>。</>
        : <>进入「应用」→「存储」→「Cookie」，选择 <code>https://muse.ai</code>。</>}</li>
      <li>找到 <code>hatch_sess</code>，复制「值」列并粘贴到凭证输入框。</li>
    </ol>
  );
}

function validationError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 400 && /网络|network|proxy/i.test(error.message)) return "连接 Muse 失败，请检查网络或代理后重试。";
    if (error.status === 400 || error.status === 422) return "请检查凭证格式，或重新复制 hatch_sess。";
    if (error.status === 401) return "Muse 未通过验证，请登录 muse.ai 并重新复制 hatch_sess。";
    if (error.status === 0) return "连接服务失败，请稍后重试。";
    return `验证失败（HTTP ${error.status}），请重试。`;
  }
  return "验证失败，请重试。";
}

export function CookiePage({ status, api, notify, onUpdated }: {
  status: Resource<Status>; api: ConsoleApi; notify: Notify; onUpdated?: () => void;
}) {
  const [cookie, setCookie] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [validated, setValidated] = useState<GatewayStatus>();
  const gateway = status.data?.gateway ?? validated;
  const state = cookieStatus(gateway);
  const maskTextarea = CSS.supports("-webkit-text-security", "disc");

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!cookie.trim() || saving) return;
    setSaving(true);
    setError("");
    try {
      const result = await api.updateCookie(cookie.trim());
      if (!result.ok) throw new Error("Cookie validation failed");
      setCookie("");
      setValidated(result.gateway);
      if (status.data) status.update((current) => current && ({ ...current, gateway: result.gateway }));
      else void status.refresh();
      onUpdated?.();
      notify(result.gateway.authenticated
        ? { title: "Cookie 已验证并保存", status: "success" }
        : { title: "Cookie 已更新", description: "当前网关尚未完成认证。", status: "info" });
    } catch (failure) {
      const message = validationError(failure);
      setError(message);
      notify({ title: "Cookie 验证失败", description: message, status: "error" });
    } finally {
      setSaving(false);
    }
  }

  function capturePasswordPaste(event: ClipboardEvent<HTMLInputElement>) {
    const pasted = event.clipboardData.getData("text");
    if (!/[\r\n]/.test(pasted)) return;
    // Native password fields strip line breaks; keep the pasted Netscape or
    // formatted JSON value in form state on browsers without textarea masking.
    event.preventDefault();
    setCookie(pasted);
    setError("");
  }

  const field = {
    id: "cookie-input",
    value: cookie,
    readOnly: saving,
    autoComplete: "off",
    autoCapitalize: "off",
    spellCheck: false,
    "aria-invalid": !!error,
    "aria-describedby": error ? "cookie-error" : undefined,
    placeholder: "粘贴 hatch_sess 或 Cookie 内容",
  };

  return (
    <div className="page cookie-page">
      <PageHeading title="Cookie 凭证" />
      {!!status.error && <Trouble retry={() => void status.refresh()}>读取 Cookie 状态失败。</Trouble>}
      <div className="credential-status panel">
        <span className="icon-tile"><ShieldCheck size={21} aria-hidden="true" /></span>
        <div><h2>Muse 凭证状态</h2>
          {gateway?.last_checked_at && <p>检查于 <time dateTime={gateway.last_checked_at}>{stampLabel(gateway.last_checked_at)}</time></p>}
        </div>
        <Badge tone={state.tone === "error" ? "danger" : state.tone}>
          {!gateway && status.loading ? "正在读取" : state.label}
        </Badge>
      </div>
      <div className="cookie-grid">
        <form className="panel cookie-form" onSubmit={save}>
          <div className="section-heading"><KeyRound size={18} /><h2><label htmlFor="cookie-input">更新 Cookie</label></h2></div>
          {maskTextarea ? (
            <textarea {...field} className="cookie-input" rows={5}
              onChange={(event) => { setCookie(event.target.value); setError(""); }} />
          ) : (
            <input {...field} className="cookie-input" type="password" onPaste={capturePasswordPaste}
              onChange={(event) => { setCookie(event.target.value); setError(""); }} />
          )}
          {error && <p id="cookie-error" className="field-error" role="alert">{error}</p>}
          <div className="cookie-action">
            <Button type="submit" disabled={saving || !cookie.trim()} className="action-button">
              {saving && <LoaderCircle size={16} className="motion-safe:animate-spin" />}
              {saving ? "正在验证…" : "验证并保存"}
            </Button>
          </div>
        </form>
        <section className="panel cookie-guide" aria-labelledby="cookie-guide-title">
          <h2 id="cookie-guide-title">从浏览器复制 Cookie</h2>
          <BouncyAccordion classNames={{ item: "cookie-guide-item", trigger: "cookie-guide-trigger" }} items={[
            { id: "chromium", title: "Chrome / Edge", icon: <Chrome size={17} />, description: <Steps /> },
            { id: "firefox", title: "Firefox", icon: <Braces size={17} />, description: <Steps firefox /> },
          ]} />
        </section>
      </div>
    </div>
  );
}
