import { useRef, useState, type FormEvent } from "react";
import { Activity, CircleCheck, KeyRound, RefreshCw, ShieldCheck, Zap } from "lucide-react";
import { ApprovalCard, type ApprovalCardStatus } from "@/components/agents/approval-card";
import { Button } from "@/components/motion/button/base";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { Badge, Busy, EmptyState, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import type { Resource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import type { ActivityEvent, ApprovalChoice, ApprovalRequest } from "@/lib/contracts";
import { stampLabel } from "@/lib/presentation";

const statuses = {
  pending: "pending", approved: "approved", denied: "rejected", expired: "expired",
} as const satisfies Record<ApprovalRequest["status"], ApprovalCardStatus>;
const categories: Record<string, string> = { action: "操作", tool: "工具", email: "邮件", permission: "权限", mock: "模拟" };
const labels = { inputRequired: "待处理", submitting: "提交中", approved: "已批准", rejected: "已拒绝", expired: "已过期" };
const filters = [
  { id: "all", name: "全部" }, { id: "pending", name: "待处理" }, { id: "done", name: "已处理" },
] as const;
type ApprovalFilter = typeof filters[number]["id"];

const defaultChoices: ApprovalChoice[] = [
  { id: "approve", label: "批准", style: "primary" }, { id: "deny", label: "拒绝", style: "danger" },
];

function choiceLabel(choice: ApprovalChoice) {
  if (/^approve$/i.test(choice.label)) return "批准";
  if (/^deny$|^reject$/i.test(choice.label)) return "拒绝";
  return choice.label;
}

function isAllowChoice(choice: ApprovalChoice) {
  const kind = choice.id.split(":")[0].split("@")[0].toLowerCase();
  return choice.style === "primary" || kind.startsWith("allow") || kind === "approve" || kind === "yes";
}

function ApprovalCredentialBox({
  approval,
  api,
  notify,
  disabled,
  selectedCredId,
  onSelectCred,
  onCapturedAndApprove,
}: {
  approval: ApprovalRequest;
  api: ConsoleApi;
  notify: Notify;
  disabled: boolean;
  selectedCredId: string;
  onSelectCred: (credentialId: string) => void;
  onCapturedAndApprove: (credentialId: string) => Promise<void>;
}) {
  const selection = approval.credential_selection;
  const [adding, setAdding] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  if (!selection || approval.status !== "pending") return null;

  async function submitNew(event: FormEvent) {
    event.preventDefault();
    if (!selection?.origin || saving || disabled) return;
    if (!username) {
      setError("请输入用户名或邮箱。");
      return;
    }
    if (!password) {
      setError("请输入密码。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      const result = await api.submitCredential({
        kind: "browser_credentials",
        session_id: approval.session_id,
        page_url: selection.origin,
        operation: "insert",
        approval_id: approval.approval_id,
        save_to_storage: true,
        username,
        password,
      });
      setUsername("");
      setPassword("");
      setAdding(false);
      if (result.credential_id) {
        onSelectCred(result.credential_id);
        await onCapturedAndApprove(result.credential_id);
      } else {
        notify({ title: "安全凭据已保存", status: "success" });
      }
    } catch (err) {
      setError(errorText(err, "保存账号凭据失败，请重试。"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="approval-cred-box">
      <div className="approval-cred-head">
        <strong>{selection.origin || "选择登录凭据"}</strong>
        {selection.origin && !adding && (
          <Button type="button" size="sm" variant="ghost" disabled={disabled}
            onClick={() => { setAdding(true); setError(""); }}>
            <KeyRound size={13} aria-hidden="true" />输入其他账号
          </Button>
        )}
      </div>
      {!!selection.candidates.length && !adding && (
        <div className="approval-cred-list" role="radiogroup" aria-label="可用登录凭据">
          {selection.candidates.map((cand) => {
            const checked = selectedCredId === cand.credential_id;
            return (
              <label key={cand.credential_id} className={`approval-cred-option${checked ? " is-selected" : ""}`}>
                <input
                  type="radio"
                  name={`cred-${approval.approval_id}`}
                  checked={checked}
                  disabled={disabled}
                  onChange={() => onSelectCred(cand.credential_id)}
                />
                <span>{cand.label}</span>
              </label>
            );
          })}
        </div>
      )}
      {adding && selection.origin && (
        <form className="approval-cred-new" onSubmit={(e) => void submitNew(e)} noValidate>
          <input
            type="text"
            dir="ltr"
            autoComplete="off"
            placeholder="用户名或邮箱"
            disabled={saving || disabled}
            value={username}
            onChange={(e) => { setUsername(e.target.value); if (error) setError(""); }}
          />
          <input
            type="password"
            dir="ltr"
            autoComplete="new-password"
            placeholder="密码"
            disabled={saving || disabled}
            value={password}
            onChange={(e) => { setPassword(e.target.value); if (error) setError(""); }}
          />
          {error && <span className="cred-error" role="alert">{error}</span>}
          <div className="approval-cred-new-actions">
            <Button type="button" size="sm" variant="ghost" disabled={saving}
              onClick={() => { setAdding(false); setUsername(""); setPassword(""); setError(""); }}>
              取消
            </Button>
            <Button type="submit" size="sm" variant="primary" disabled={saving || disabled}>
              {saving ? "提交中…" : "保存并允许一次"}
            </Button>
          </div>
        </form>
      )}
    </div>
  );
}

export function ApprovalsPage({ approvals, api, notify, onDecided, yoloMode, events, readFailures, showLogs, onModeChange }: {
  approvals: Resource<ApprovalRequest[]>;
  api: ConsoleApi;
  notify: Notify;
  yoloMode: boolean;
  readFailures: number;
  events: ActivityEvent[];
  showLogs: () => void;
  onModeChange: (enabled: boolean) => void;
  onDecided: (saved: ApprovalRequest) => void;
}) {
  const [filter, setFilter] = useState<ApprovalFilter>("all");
  const [processing, setProcessing] = useState<Record<string, string>>({});
  const [selectedCreds, setSelectedCreds] = useState<Record<string, string>>({});
  const [togglingYolo, setTogglingYolo] = useState(false);
  const locked = useRef(new Set<string>());
  const yoloEnabled = yoloMode;
  const automated = events.filter((event) => event.kind === "approval" && event.metadata?.code?.startsWith("YOLO_")).slice(0, 20);
  const entries = approvals.data ?? [];
  const pending = entries.filter(({ status }) => status === "pending").length;
  const shown = entries
    .filter(({ status }) => filter === "all" || (status === "pending") === (filter === "pending"))
    .sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending")
      || Date.parse(b.created_at) - Date.parse(a.created_at));

  async function decide(
    approval: ApprovalRequest,
    choice: ApprovalChoice,
    extra?: { credential_id?: string; captured_credential?: boolean },
  ) {
    const id = approval.approval_id;
    if (locked.current.has(id)) return;
    locked.current.add(id);
    setProcessing((current) => ({ ...current, [id]: choice.id }));
    try {
      const { approval: saved } = await api.decide(id, choice.id, extra);
      onDecided(saved);
      notify({
        title: saved.status === "approved" ? "审批已批准" : saved.status === "denied" ? "审批已拒绝" : "决定已提交",
        description: saved.title,
        status: "success",
      });
    } catch (error) {
      notify({ title: "提交决定失败", description: errorText(error), status: "error" });
      if (error instanceof ApiError && [404, 409].includes(error.status)) void approvals.refresh();
    } finally {
      locked.current.delete(id);
      setProcessing((current) => {
        const next = { ...current };
        delete next[id];
        return next;
      });
    }
  }

  async function toggleYolo() {
    if (togglingYolo) return;
    const next = !yoloEnabled;
    setTogglingYolo(true);
    try {
      await api.accountAction(api.accountId, "yolo", { enabled: next });
      onModeChange(next);
      notify({
        title: next ? "YOLO 自动审批已开启" : "YOLO 自动审批已关闭",
        description: next ? "当前账号的全部审批请求将自动放行。" : "当前账号已恢复人工审批。",
        status: "success",
      });
      setFilter("all");
    } catch (error) {
      notify({ title: "切换 YOLO 模式失败", description: errorText(error), status: "error" });
    } finally {
      setTogglingYolo(false);
    }
  }

  return (
    <div className="page approvals-page">
      <PageHeading title="审批管理">
        {yoloEnabled && <Badge tone="warning">YOLO 已开启</Badge>}
        <Button variant={yoloEnabled ? "primary" : "outline"} size="sm" className="action-button"
          onClick={() => void toggleYolo()} disabled={togglingYolo} aria-pressed={yoloEnabled}>
          <Zap size={15} aria-hidden="true" />{yoloEnabled ? "关闭 YOLO" : "开启 YOLO"}
        </Button>
        {yoloEnabled ? <Button variant="outline" size="sm" className="action-button" onClick={showLogs}>
          <Activity size={15} />查看日志
        </Button> : <Button variant="outline" size="sm" className="action-button" onClick={() => void approvals.refresh()} disabled={approvals.loading}>
          <RefreshCw size={15} className={approvals.loading ? "motion-safe:animate-spin" : ""} />刷新
        </Button>}
      </PageHeading>
      {yoloEnabled ? <>
        {readFailures > 0 && <div className="approval-retrying" role="status">
          <RefreshCw size={16} />审批服务暂未响应，YOLO 将自动重试。
        </div>}
        {automated.length ? <section className="panel auto-approvals">
          <h2>最近自动审批</h2>
          {automated.map((event) => <article key={event.id}>
            <div><strong>{event.title}</strong>{event.detail && <p>{event.detail}</p>}</div>
            <time dateTime={event.created_at}>{stampLabel(event.created_at)}</time>
          </article>)}
        </section> : !readFailures && <EmptyState icon={<ShieldCheck size={23} />} title="暂无自动审批记录" />}
      </> : <Tabs value={filter} onValueChange={setFilter} variant="segment" className="view-tabs">
        <TabsList aria-label="审批状态" wrapperClassName="filter-tabs">
          {filters.map(({ id, name }) => <TabsTrigger value={id} key={id}>
            {name}{id === "pending" && approvals.data ? <span className="filter-count">{pending}</span> : null}
          </TabsTrigger>)}
        </TabsList>
        <TabsContent value={filter} className="tab-body">
          {!!approvals.error && <Trouble retry={() => void approvals.refresh()}>{errorText(approvals.error, "读取审批失败。")}</Trouble>}
          {!approvals.data && approvals.loading && <Busy>正在读取审批</Busy>}
          {!approvals.error && approvals.data && !shown.length && <EmptyState icon={filter === "done" ? <ShieldCheck size={23} /> : <CircleCheck size={23} />}
            title={filter === "done" ? "暂无已处理审批" : filter === "pending" ? "没有待处理审批" : "暂无审批请求"} />}
          <div className="approval-list">
            {shown.map((approval) => {
              const selected = processing[approval.approval_id];
              const busy = selected !== undefined;
              const choices = approval.choices.length ? approval.choices : defaultChoices;
              const credSel = approval.credential_selection;
              const activeCredId = selectedCreds[approval.approval_id]
                ?? credSel?.candidates[0]?.credential_id
                ?? "";
              const allowOnceChoice = choices.find((choice) => isAllowChoice(choice)) ?? choices[0];
              return (
                <ApprovalCard key={approval.approval_id} className="approval-panel"
                  title={approval.title} description={approval.description} status={busy ? "submitting" : statuses[approval.status]}
                  labels={labels} metadata={
                    <div className="approval-meta">
                      <span>{categories[approval.category] ?? approval.category}</span>
                      <time dateTime={approval.created_at}>{stampLabel(approval.created_at)}</time>
                    </div>
                  } result={approval.description || <></>}
                  decisionActions={<>
                    <ApprovalCredentialBox
                      approval={approval}
                      api={api}
                      notify={notify}
                      disabled={busy || !!approvals.error || togglingYolo}
                      selectedCredId={activeCredId}
                      onSelectCred={(cid) => setSelectedCreds((prev) => ({ ...prev, [approval.approval_id]: cid }))}
                      onCapturedAndApprove={async (cid) => {
                        if (allowOnceChoice) {
                          await decide(approval, allowOnceChoice, { credential_id: cid, captured_credential: true });
                        }
                      }}
                    />
                    <div className="approval-actions">
                      {choices.map((choice) => {
                        const allow = isAllowChoice(choice);
                        const missingRequiredCred = Boolean(credSel?.required && allow && !activeCredId);
                        return (
                          <Button key={choice.id} size="sm" className="action-button"
                            variant={choice.style === "primary" ? "primary" : "outline"}
                            data-danger={choice.style === "danger" || undefined}
                            disabled={busy || !!approvals.error || togglingYolo || missingRequiredCred}
                            onClick={() => void decide(
                              approval,
                              choice,
                              allow && activeCredId ? { credential_id: activeCredId } : undefined,
                            )}>
                            {selected === choice.id ? "正在提交…" : choiceLabel(choice)}
                          </Button>
                        );
                      })}
                    </div>
                  </>} />
              );
            })}
          </div>
        </TabsContent>
      </Tabs>}
    </div>
  );
}
