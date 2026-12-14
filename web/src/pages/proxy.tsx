import { useEffect, useRef, useState, type FormEvent, type ReactElement, type ReactNode } from "react";
import {
  Activity, AudioLines, CircleCheck, CircleX, Eye, EyeOff, Image, KeyRound, LoaderCircle,
  LockKeyhole, RefreshCw, RotateCcw, Save, Send, Server, ShieldAlert, ShieldCheck, Volume2, Waypoints,
} from "lucide-react";
import { AnimatePresence, motion, useIsPresent, useReducedMotion } from "motion/react";
import { AlertDialog } from "radix-ui";
import { Badge, Busy, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { Button } from "@/components/motion/button/base";
import { Input } from "@/components/motion/input";
import { Tabs, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { useResource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import type { ProxyScope, ProxyServiceRuleView, ProxyTestResponse } from "@/lib/contracts";
import {
  defaultNoProxy, proxyDraft, proxyFieldErrors, proxyPayload, proxyRoutePreview, proxyScopes,
  type ProxyDraft, type ProxyDraftRule,
} from "@/lib/proxy-draft";

const services = {
  muse: { label: "Muse.ai 上游网关", detail: "Noise-XX WebSocket 与媒体下载", icon: Server },
  telegram: { label: "Telegram Bot API", detail: "长轮询与文件收发", icon: Send },
  stt: { label: "语音识别 (STT)", detail: "OpenAI 兼容语音转文字", icon: AudioLines },
  tts: { label: "语音合成 (edge-tts)", detail: "微软在线语音合成", icon: Volume2 },
  onebot_media: { label: "QQ 媒体下载", detail: "下载 OneBot 图片/语音 URL", icon: Image },
} satisfies Record<ProxyScope, { label: string; detail: string; icon: typeof Server }>;

const modes = [
  { id: "default", label: "跟随全局" }, { id: "direct", label: "直连" }, { id: "custom", label: "自定义" },
] as const;
const fieldClasses = { label: "proxy-field-label", field: "proxy-input-surface", input: "proxy-input-text" };
const urlPlaceholder = "http://127.0.0.1:7890 或 socks5://user:pass@host:1080";
const errorTitles = { save: "保存代理配置失败", reset: "恢复默认失败", test: "连通性检测失败" };
type Operation = keyof typeof errorTitles;

function fieldId(field: "default_proxy" | ProxyScope) {
  return `proxy-address-${field}`;
}

function ConfirmAction({ trigger, title, description, action, onConfirm }: {
  trigger: ReactElement; title: string; description: string; action: string; onConfirm: () => void;
}) {
  return (
    <AlertDialog.Root>
      <AlertDialog.Trigger asChild>{trigger}</AlertDialog.Trigger>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="proxy-dialog-overlay" />
        <AlertDialog.Content className="panel proxy-dialog">
          <AlertDialog.Title>{title}</AlertDialog.Title>
          <AlertDialog.Description>{description}</AlertDialog.Description>
          <div className="proxy-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline" className="action-button">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild><Button className="action-button" onClick={onConfirm}>{action}</Button></AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  );
}

function Reveal({ children }: { children: ReactNode }) {
  const present = useIsPresent();
  const reduce = useReducedMotion();
  return (
    <motion.div inert={!present}
      initial={reduce ? false : { opacity: 0, height: 0, overflow: "hidden" }}
      animate={{ opacity: 1, height: "auto", transitionEnd: { overflow: "visible" } }}
      exit={{ opacity: 0, height: 0, overflow: "hidden" }}
      transition={{ duration: reduce ? 0 : 0.25, ease: "easeOut" }}>
      {children}
    </motion.div>
  );
}

function ProxyToggle({ label, checked, disabled, locked, describedBy, onChange }: {
  label: string; checked: boolean; disabled: boolean; locked?: boolean; describedBy?: string;
  onChange: (checked: boolean) => void;
}) {
  return (
    <Button role="switch" variant="ghost" className="proxy-toggle-row"
      aria-checked={checked} aria-disabled={locked || undefined} aria-describedby={describedBy}
      title={locked ? "关闭仅走代理后可停用" : undefined}
      disabled={disabled} onClick={() => { if (!locked) onChange(!checked); }}>
      <span>{label}</span>
      <span className="proxy-toggle-control" aria-hidden="true">
        {locked && <LockKeyhole size={14} />}
        <span className="proxy-toggle-track"><span /></span>
      </span>
    </Button>
  );
}

function ProxyUrlField({ id, label, value, masked, hasAuth, busy, error, onChange }: {
  id: string; label: string; value: string; masked: string; hasAuth: boolean; busy: boolean; error?: string;
  onChange: (value: string) => void;
}) {
  const editing = value !== masked;
  const showAuth = !editing && hasAuth;
  const [revealed, setRevealed] = useState(false);
  useEffect(() => { if (!editing) setRevealed(false); }, [editing]);
  const VisibilityIcon = revealed ? EyeOff : Eye;
  const visibilityLabel = `${revealed ? "隐藏" : "显示"}${label}`;

  return (
    <div className="proxy-address">
      <Input id={id} label={label} type={editing && !revealed ? "password" : "text"}
        value={value} onChange={onChange} placeholder={urlPlaceholder} readOnly={busy}
        autoComplete="off" autoCapitalize="off" spellCheck={false} error={error}
        aria-describedby={error ? `${id}-error` : showAuth ? `${id}-auth` : undefined}
        classNames={fieldClasses}
        rightIcon={editing && value ? (
          <Button variant="ghost" size="icon" className="proxy-visibility" disabled={busy}
            aria-label={visibilityLabel} title={visibilityLabel} onClick={() => setRevealed(!revealed)}>
            <VisibilityIcon size={16} aria-hidden="true" />
          </Button>
        ) : undefined} />
      {showAuth && <p className="proxy-auth-note" id={`${id}-auth`}>
        <KeyRound size={13} aria-hidden="true" /><span>已含账号密码（留作掩码提交将自动保留原密码）</span>
      </p>}
    </div>
  );
}

function ServiceRule({ scope, rule, saved, preview, busy, error, onChange }: {
  scope: ProxyScope; rule: ProxyDraftRule; saved: ProxyServiceRuleView;
  preview: ReturnType<typeof proxyRoutePreview>; busy: boolean; error?: string;
  onChange: (rule: ProxyDraftRule) => void;
}) {
  const { label, detail, icon: Icon } = services[scope];
  return (
    <li>
      <div className="service-rule-row">
        <div className="service-rule-identity">
          <span className="icon-tile service-rule-icon"><Icon size={16} strokeWidth={1.75} aria-hidden="true" /></span>
          <div><h3>{label}</h3><p>{detail}</p></div>
        </div>
        <Tabs value={rule.mode} onValueChange={(mode) => { if (mode !== rule.mode) onChange({ ...rule, mode }); }} variant="segment"
          className="service-rule-tabs" labels={{ scrollLeft: "向左浏览路由方式", scrollRight: "向右浏览路由方式" }}>
          <TabsList className="service-segments" aria-label={`${label}路由方式`}>
            {modes.map(({ id, label }) => (
              <TabsTrigger key={id} value={id} className="service-segment" disabled={busy}>{label}</TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        <span className="service-rule-preview" title={preview.title}><Badge tone={preview.tone}>{preview.label}</Badge></span>
      </div>
      <AnimatePresence initial={false}>
        {rule.mode === "custom" && <Reveal key="custom">
          <div className="service-rule-address">
            <ProxyUrlField id={fieldId(scope)} label="自定义代理地址" value={rule.url}
              masked={saved.url_masked} hasAuth={saved.has_auth} busy={busy} error={error}
              onChange={(url) => onChange({ ...rule, url })} />
          </div>
        </Reveal>}
      </AnimatePresence>
    </li>
  );
}

function ProbeResults({ result, draft }: { result: ProxyTestResponse; draft: boolean }) {
  const reduce = useReducedMotion();
  const summary = useRef<HTMLDivElement>(null);
  const ipProbe = result.results.find((probe) => probe.exit_ip && probe.exit_ip === result.exit_ip);
  const outcome = result.ok ? "上游连通" : result.results.some((probe) => probe.ok) ? "部分探测失败" : "探测失败";
  useEffect(() => {
    summary.current?.scrollIntoView({ block: "nearest", behavior: reduce ? "auto" : "smooth" });
  }, [result, reduce]);

  return (
    <motion.section className="panel proxy-panel proxy-results" aria-label="连通性检测结果"
      initial={reduce ? false : { opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}
      transition={{ duration: reduce ? 0 : 0.25, ease: "easeOut" }}>
      <div className="probe-summary" ref={summary} role="status">
        <Badge tone={result.ok ? "success" : "danger"}>{outcome}</Badge>
        <span className="probe-source">{draft ? "草稿检测" : "生效配置检测"}</span>
        {result.exit_ip && <span className="probe-exit">
          {ipProbe?.via_proxy === false ? "直连出口 IP" : "代理出口 IP"} <code>{result.exit_ip}</code>
        </span>}
      </div>
      <ul className="probe-list" aria-label="探测明细">
        {result.results.map((probe) => {
          const Icon = probe.ok ? CircleCheck : CircleX;
          // Fail-closed probes return before making a request, with no elapsed time or status.
          const blocked = result.proxy_only && !probe.ok && !probe.via_proxy
            && probe.status_code == null && probe.latency_ms == null;
          const statusPrefix = `HTTP ${probe.status_code}，`;
          // Older gateways use a spaced separator before the detail.
          const message = probe.detail.replace(/^(HTTP \d+) \u00b7 /, "$1，");
          const detail = probe.status_code != null && message.startsWith(statusPrefix)
            ? message.slice(statusPrefix.length) : message;
          return (
            <li className="probe-row" key={`${probe.scope}:${probe.target_url}`}>
              <span className="probe-indicator" data-ok={probe.ok}>
                <Icon size={18} aria-hidden="true" /><span className="sr-only">{probe.ok ? "连通" : "失败"}</span>
              </span>
              <div className="probe-identity"><h3>{probe.label}</h3>{detail && <p>{detail}</p>}</div>
              <div className="probe-route" title={probe.proxy_masked || undefined}>
                <Badge tone={blocked ? "danger" : probe.via_proxy ? "info" : "neutral"}>
                  {blocked ? "已拦截" : probe.via_proxy ? "经由代理" : "直连"}
                </Badge>
              </div>
              <div className="probe-metrics">
                {probe.status_code != null && <span>HTTP {probe.status_code}</span>}
                {probe.latency_ms != null && <span>{probe.latency_ms} ms</span>}
              </div>
            </li>
          );
        })}
      </ul>
    </motion.section>
  );
}

export function ProxyPage({ api, notify, onUpdated }: { api: ConsoleApi; notify: Notify; onUpdated: () => void }) {
  const resource = useResource(api.proxy);
  const view = resource.data;
  const [edits, setEdits] = useState<ProxyDraft>();
  const [operation, setOperation] = useState<Operation>();
  const [requestError, setRequestError] = useState("");
  const [showValidation, setShowValidation] = useState(false);
  const [result, setResult] = useState<ProxyTestResponse>();
  const saved = view && proxyDraft(view);
  const draft = edits ?? saved;
  const payload = draft && proxyPayload(draft);
  const dirty = !!(payload && saved) && JSON.stringify(payload) !== JSON.stringify(proxyPayload(saved));
  const busy = resource.loading || !!operation;
  const fieldErrors = view && payload ? proxyFieldErrors(payload, view) : {};

  // A failed read keeps the last view and the draft. A new confirmed view replaces both.
  useEffect(() => {
    setEdits(undefined);
    setRequestError("");
    setShowValidation(false);
    setResult(undefined);
  }, [view]);

  function change(changes: Partial<ProxyDraft>) {
    if (!draft || busy) return;
    setEdits({ ...draft, ...changes });
    setRequestError("");
    setResult(undefined);
  }

  async function run(action: Operation) {
    if (busy || !payload || (action === "save" && !dirty)) return;
    setRequestError("");
    const firstInvalid = Object.keys(fieldErrors)[0] as keyof typeof fieldErrors | undefined;
    if (dirty && action !== "reset" && firstInvalid) {
      setShowValidation(true);
      document.getElementById(fieldId(firstInvalid))?.focus();
      if (action === "save") notify({ title: "请检查代理地址", status: "error" });
      return;
    }
    setOperation(action);
    if (action === "test") setResult(undefined);
    try {
      if (action === "test") {
        // Probe the active policy as-is when there are no edits to validate.
        setResult(await api.testProxy(dirty ? payload : undefined));
      } else {
        const response = action === "save" ? await api.updateProxy(payload) : await api.resetProxy();
        if (!response.ok) throw new Error(errorTitles[action]);
        resource.update(() => response.proxy);
        onUpdated();
        notify({ title: action === "save" ? "代理配置已保存并生效" : "已恢复环境变量默认配置", status: "success" });
      }
    } catch (error) {
      const message = errorText(error, `${errorTitles[action]}，请重试。`);
      setRequestError(message);
      if (action !== "test") notify({ title: errorTitles[action], description: message, status: "error" });
    } finally {
      setOperation(undefined);
    }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void run("save");
  }

  const refresh = () => void resource.refresh();
  const refreshButton = (
    <Button variant="outline" size="sm" className="action-button" disabled={busy} onClick={dirty ? undefined : refresh}>
      <RefreshCw size={15} className={resource.loading ? "motion-safe:animate-spin" : ""} aria-hidden="true" />刷新
    </Button>
  );
  const readError = resource.error instanceof ApiError && resource.error.status === 404
    ? "当前服务尚未提供代理配置接口。" : errorText(resource.error, "读取代理配置失败。");

  return (
    <div className="page proxy-page">
      <PageHeading title="网络代理">
        {view && <Badge tone={view.source === "runtime" ? "info" : "neutral"}>{view.source === "runtime" ? "运行时配置" : "环境变量默认"}</Badge>}
        <ConfirmAction title="恢复默认配置？"
          description={`环境变量默认配置将立即生效。${view?.proxy_only ? "是否允许直连将由环境变量决定。" : ""}${dirty ? "未保存的更改将丢弃。" : ""}`}
          action="恢复默认" onConfirm={() => void run("reset")}
          trigger={<Button variant="ghost" size="sm" className="action-button" disabled={!view || busy}>
            <RotateCcw size={15} className={operation === "reset" ? "motion-safe:animate-spin" : ""} aria-hidden="true" />恢复默认
          </Button>} />
        {dirty
          ? <ConfirmAction trigger={refreshButton} title="刷新代理配置？"
            description="重新读取当前生效的配置，并清除未保存的更改。" action="刷新配置" onConfirm={refresh} />
          : refreshButton}
      </PageHeading>
      {!!resource.error && <Trouble retry={dirty ? undefined : refresh}>{readError}</Trouble>}
      {!view && resource.loading && <Busy>正在读取代理配置</Busy>}
      {view && draft && payload && (
        <form className="proxy-form" onSubmit={save}>
          <div className="proxy-grid">
            <section className="panel proxy-panel proxy-policy" aria-labelledby="proxy-policy-title">
              <div className="section-heading"><ShieldCheck size={19} aria-hidden="true" /><h2 id="proxy-policy-title">核心策略</h2></div>
              <div className="proxy-toggles">
                <ProxyToggle label="启用代理" checked={draft.enabled} disabled={busy}
                  locked={draft.proxy_only && draft.enabled} describedBy={draft.proxy_only && draft.enabled ? "proxy-only-note" : undefined}
                  onChange={(enabled) => change({ enabled })} />
                <ProxyToggle label="仅走代理（禁止直连）" checked={draft.proxy_only} disabled={busy}
                  describedBy={draft.proxy_only ? "proxy-only-note" : undefined}
                  onChange={(proxy_only) => change({ proxy_only, enabled: proxy_only || draft.enabled })} />
                <AnimatePresence initial={false}>
                  {draft.proxy_only && <Reveal key="strict">
                    <div className="proxy-callout" id="proxy-only-note">
                      <ShieldAlert size={17} aria-hidden="true" />
                      <p>开启后，除 <code>NO_PROXY</code> 本地/内网地址外，所有外部服务请求均强制经由代理发出；未配置有效代理或代理故障时将直接拦截，<strong>绝不回退直连</strong>，防止暴露本机真实 IP。</p>
                    </div>
                  </Reveal>}
                </AnimatePresence>
              </div>
              <ProxyUrlField id={fieldId("default_proxy")} label="全局默认代理地址" value={draft.default_proxy}
                masked={view.default_proxy_masked} hasAuth={view.default_has_auth} busy={busy}
                error={showValidation ? fieldErrors.default_proxy : undefined} onChange={(default_proxy) => change({ default_proxy })} />
              <div className="proxy-exemptions">
                <Input id="proxy-no-proxy" label="NO_PROXY 本地豁免列表" value={draft.no_proxy} readOnly={busy}
                  placeholder={defaultNoProxy} aria-describedby="proxy-no-proxy-help" classNames={fieldClasses}
                  autoComplete="off" autoCapitalize="off" spellCheck={false} onChange={(no_proxy) => change({ no_proxy })} />
                <p id="proxy-no-proxy-help">用逗号分隔；列表中的本地 NapCat 和回环地址保持直连。</p>
              </div>
            </section>
            <section className="panel proxy-panel proxy-services" aria-labelledby="proxy-services-title">
              <header className="proxy-section-header">
                <div className="section-heading"><Waypoints size={19} aria-hidden="true" /><h2 id="proxy-services-title">分服务路由策略</h2></div>
                <span>{dirty ? "草稿路由预览" : "外部请求预览"}</span>
              </header>
              <ul className="service-rule-list">
                {proxyScopes.map((scope) => (
                  <ServiceRule key={scope} scope={scope} rule={draft.services[scope]} saved={view.services[scope]}
                    preview={proxyRoutePreview(view, payload, scope, dirty)} busy={busy}
                    error={showValidation ? fieldErrors[scope] : undefined}
                    onChange={(rule) => change({ services: { ...draft.services, [scope]: rule } })} />
                ))}
              </ul>
            </section>
          </div>
          <section className="panel proxy-panel proxy-action-bar" aria-labelledby="proxy-diagnostics-title">
            <div className="proxy-action-line">
              <div className="proxy-section-header">
                <div className="section-heading"><Activity size={19} aria-hidden="true" /><h2 id="proxy-diagnostics-title">连通性检测</h2></div>
                <span role="status">{dirty && <Badge tone="warning">未保存更改</Badge>}</span>
              </div>
              <div className="proxy-actions">
                <Button variant="outline" className="action-button proxy-test-button" disabled={busy}
                  title={dirty ? "检测未保存的草稿" : "检测已生效的配置"}
                  aria-busy={operation === "test"} onClick={() => void run("test")}>
                  {operation === "test" ? <><LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden="true" />正在检测…</>
                    : "测试当前配置连通性"}
                </Button>
                <Button type="submit" className="action-button proxy-save-button" disabled={!dirty || busy} aria-busy={operation === "save"}>
                  {operation === "save" ? <><LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden="true" />正在保存…</>
                    : <><Save size={15} aria-hidden="true" />保存并热生效</>}
                </Button>
              </div>
            </div>
            {requestError && <Trouble>{requestError}</Trouble>}
          </section>
          <AnimatePresence>{result && <ProbeResults key="probes" result={result} draft={dirty} />}</AnimatePresence>
        </form>
      )}
    </div>
  );
}
