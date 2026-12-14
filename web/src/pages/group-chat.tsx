import {
  useCallback, useEffect, useMemo, useRef, useState,
  type ClipboardEvent, type DragEvent, type FormEvent, type KeyboardEvent,
} from "react";
import {
  ArrowUp, AtSign, Bot, Check, ChevronRight, ChevronUp, Copy, Download, FileText, ImageIcon, Link2,
  LoaderCircle, MessageSquare, Paperclip, Plus, Reply, Search, Send, Settings2, Square, Trash2, Upload,
  Users, X,
} from "lucide-react";
import { AlertDialog, Dialog } from "radix-ui";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { accountName, type Accounts } from "@/components/console/accounts";
import { copyText } from "@/components/console/copy";
import { Busy, EmptyState, Trouble, type Notify } from "@/components/console/primitives";
import { Button } from "@/components/motion/button/base";
import { useResource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import { channelLabel, imChannels, imPlatforms } from "@/lib/channels";
import { normalizeChatMarkdown } from "@/lib/chat-markdown";
import type {
  Attachment, GroupChat, GroupDeliveryRecord, GroupMember, GroupMessage, GroupOutputBinding,
  GroupOutputCandidate, GroupStreamEvent, ImChannel, InboundTriggerMode, MemberAccentColor,
  OrchestrationMode, OutputSyncMode, ReplyStrategy,
} from "@/lib/contracts";
import { dayLabel, fileSize, stampLabel, timeLabel } from "@/lib/presentation";
import { cn } from "@/lib/utils";
import "@/styles/group-chat.css";

const PAGE_SIZE = 40;
const accentOptions: ReadonlyArray<readonly [MemberAccentColor, string]> = [
  ["teal", "青绿"], ["indigo", "靛蓝"], ["iris", "鸢尾"], ["amber", "琥珀"], ["crimson", "绯红"], ["jade", "翡翠"],
];
const orchestrationLabels: Record<OrchestrationMode, string> = {
  mention_or_all: "提及或全员", round_robin: "多轮接力", moderator: "主持人",
};
const strategyLabels: Record<ReplyStrategy, string> = { sequential: "顺序接力", parallel: "并行回复" };
const syncLabels: Record<OutputSyncMode, string> = {
  all_bot_replies: "逐条同步", final_summary_only: "仅发总结", manual_push: "手动推送",
};
const triggerLabels: Record<InboundTriggerMode, string> = {
  mention_or_prefix: "仅提及或前缀", always: "全部消息",
};

function mergeMessages(items: GroupMessage[]) {
  const unique = new Map<number, GroupMessage>();
  for (const item of items) unique.set(item.id, item);
  return [...unique.values()].sort((a, b) => a.id - b.id);
}

function nextAccent(count: number): MemberAccentColor {
  return accentOptions[count % accentOptions.length][0];
}

function listTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toDateString() === new Date().toDateString() ? timeLabel(value) : stampLabel(value).slice(0, 10);
}

function quickPreset(group: Pick<GroupChat, "orchestration_mode" | "reply_strategy">) {
  if (group.orchestration_mode === "round_robin") return "round_robin";
  if (group.orchestration_mode === "moderator") return "moderator";
  return group.reply_strategy === "parallel" ? "mention_parallel" : "mention_sequential";
}

function AccentAvatar({ name, color, thinking, size = "md" }: {
  name: string; color: MemberAccentColor | string | null; thinking?: boolean; size?: "sm" | "md";
}) {
  return <span className={cn("gc-avatar", `gc-accent-${color ?? "teal"}`, size === "sm" && "gc-avatar-sm")} aria-hidden="true">
    {thinking ? <LoaderCircle className="gc-spin" size={14} /> : (name.trim().slice(0, 1) || "M")}
  </span>;
}

function Toggle({ checked, onChange, label, disabled }: {
  checked: boolean; onChange: (next: boolean) => void; label: string; disabled?: boolean;
}) {
  return <button type="button" role="switch" aria-checked={checked} className="gc-toggle" disabled={disabled}
    onClick={() => onChange(!checked)}>
    <span>{label}</span>
    <span className="gc-toggle-track" aria-hidden="true"><span /></span>
  </button>;
}

function GroupAttachment({ attachment, api }: { attachment: Attachment; api: ConsoleApi }) {
  const [failed, setFailed] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState(false);
  const url = api.mediaUrl(attachment.url);
  const image = attachment.kind === "image";
  const Icon = image ? ImageIcon : FileText;
  return <div className="gc-attachment">
    {image && url && !failed && <a className="gc-preview" href={url} target="_blank" rel="noreferrer"
      aria-label={`预览 ${attachment.filename}`}>
      <img src={url} alt={attachment.filename} referrerPolicy="no-referrer" onError={() => setFailed(true)} />
    </a>}
    {url ? <button type="button" className="gc-file-chip" disabled={downloading}
      onClick={() => {
        setDownloading(true);
        setDownloadError(false);
        void api.downloadMedia(url, attachment.filename)
          .catch(() => setDownloadError(true))
          .finally(() => setDownloading(false));
      }}>
      <Icon size={14} aria-hidden="true" />
      <span>{attachment.filename}</span>
      {attachment.size_bytes != null && <small>{fileSize(attachment.size_bytes)}</small>}
      <Download size={12} aria-hidden="true" />
    </button> : <span className="gc-file-chip">
      <Icon size={14} aria-hidden="true" /><span>{attachment.filename}</span>
    </span>}
    {downloadError && <span className="gc-download-error" role="alert">下载失败</span>}
  </div>;
}

function DeliveryPills({ deliveries }: { deliveries?: GroupDeliveryRecord[] | null }) {
  if (!deliveries?.length) return null;
  return <div className="gc-deliveries" aria-label="推送结果">
    {deliveries.map((delivery) => <span className="gc-delivery" key={delivery.delivery_id}
      data-ok={delivery.ok} title={delivery.error ?? undefined}>
      {delivery.ok ? <Check size={11} aria-hidden="true" /> : <X size={11} aria-hidden="true" />}
      {delivery.label || channelLabel(delivery.channel)}
    </span>)}
  </div>;
}

function GroupMessageRow({ message, api, group, pushing, onCopy, onQuote, onPush }: {
  message: GroupMessage; api: ConsoleApi; group: GroupChat; pushing: boolean;
  onCopy: (text: string) => void; onQuote: (text: string) => void; onPush: (message: GroupMessage) => void;
}) {
  const mediaUrl = api.mediaUrl;
  const own = message.sender_type === "user";
  const bot = message.sender_type === "bot";
  const im = message.sender_type === "im_user";
  const member = bot ? group.members.find((item) => item.member_id === message.member_id) : undefined;
  const color = message.accent_color ?? member?.accent_color ?? "teal";
  const ImIcon = im && message.source_channel && message.source_channel in imPlatforms
    ? imPlatforms[message.source_channel as ImChannel].icon : undefined;
  if (message.sender_type === "system") {
    return <div className="gc-system"><span>{message.text}</span></div>;
  }
  return <article className={cn("gc-message", own && "gc-message-own", im && "gc-message-im")}>
    {!own && <AccentAvatar name={message.sender_name} color={color} />}
    <div className="gc-message-main">
      <div className="gc-message-meta">
        {!own && <span className="gc-sender">{message.sender_name}</span>}
        {im && <span className="gc-channel-badge">
          {ImIcon && <ImIcon size={12} aria-hidden="true" />}
          {channelLabel(message.source_channel ?? "")}
        </span>}
        {message.is_summary && <span className="gc-summary-badge">总结</span>}
        <time dateTime={message.created_at} title={stampLabel(message.created_at)}>{timeLabel(message.created_at)}</time>
        <div className="gc-message-actions">
          <button type="button" aria-label="复制消息" title="复制消息" onClick={() => onCopy(message.text)}>
            <Copy size={13} />
          </button>
          <button type="button" aria-label="引用回复" title="引用回复" onClick={() => onQuote(message.text)}>
            <Reply size={13} />
          </button>
          <button type="button" aria-label="推送到绑定目标" title="推送到绑定目标" disabled={pushing || !group.outputs.length}
            onClick={() => onPush(message)}>
            {pushing ? <LoaderCircle className="gc-spin" size={13} /> : <Send size={13} />}
          </button>
        </div>
      </div>
      <div className="gc-bubble">
        {message.text && <div className="markdown gc-markdown">
          <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
            a({ href, children }) {
              return <a href={mediaUrl(href) ?? href} target="_blank" rel="noreferrer">{children}</a>;
            },
            img({ src, alt }) {
              const url = mediaUrl(typeof src === "string" ? src : undefined);
              return url ? <img src={url} alt={alt || "图片"} referrerPolicy="no-referrer" /> : alt || null;
            },
            pre({ children }) { return <pre tabIndex={0}>{children}</pre>; },
            table({ children }) { return <div className="markdown-table" tabIndex={0}><table>{children}</table></div>; },
          }}>{normalizeChatMarkdown(message.text)}</Markdown>
        </div>}
        {!!message.attachments.length && <div className="gc-attachments">
          {message.attachments.map((attachment, index) => <GroupAttachment
            key={`${attachment.url ?? attachment.filename}-${index}`} attachment={attachment} api={api} />)}
        </div>}
        <DeliveryPills deliveries={message.deliveries} />
      </div>
    </div>
  </article>;
}

function MembersTab({ api, group, accounts, notify, reload }: {
  api: ConsoleApi; group: GroupChat; accounts: Accounts; notify: Notify; reload: () => Promise<GroupChat | undefined>;
}) {
  const [drafts, setDrafts] = useState<Record<string, { display_name: string; role_prompt: string }>>({});
  const [busy, setBusy] = useState("");
  const [addAccount, setAddAccount] = useState("");
  const [removing, setRemoving] = useState<GroupMember>();
  const signature = group.members.map((member) =>
    `${member.member_id}:${member.display_name}:${member.role_prompt}`).join("|");
  useEffect(() => {
    setDrafts(Object.fromEntries(group.members.map((member) => [
      member.member_id, { display_name: member.display_name, role_prompt: member.role_prompt },
    ])));
  }, [signature]);
  const available = useMemo(() => (accounts.data ?? []).filter((account) =>
    !group.members.some((member) => member.account_id === account.id)), [accounts.data, group.members]);
  useEffect(() => {
    if (!available.some((account) => account.id === addAccount)) setAddAccount(available[0]?.id ?? "");
  }, [available, addAccount]);

  async function saveMember(member: GroupMember) {
    const draft = drafts[member.member_id];
    if (!draft || draft.display_name === member.display_name && draft.role_prompt === member.role_prompt) return;
    setBusy(member.member_id);
    try {
      await api.updateGroupMember(group.group_id, member.member_id, {
        display_name: draft.display_name.trim() || member.display_name,
        role_prompt: draft.role_prompt,
      });
      await reload();
      notify({ title: "成员设置已保存", status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "保存成员设置失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function patchMember(member: GroupMember, patch: { accent_color?: MemberAccentColor; auto_reply?: boolean; enabled?: boolean }) {
    setBusy(member.member_id);
    try {
      await api.updateGroupMember(group.group_id, member.member_id, patch);
      await reload();
    } catch (error) {
      notify({ title: errorText(error, "更新成员失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function addMember() {
    const account = available.find((item) => item.id === addAccount);
    if (!account) return;
    setBusy("add");
    try {
      await api.addGroupMember(group.group_id, {
        account_id: account.id, display_name: accountName(account), role_prompt: "",
        accent_color: nextAccent(group.members.length), auto_reply: true,
      });
      await reload();
      notify({ title: "已添加 Muse 机器人", description: accountName(account), status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "添加成员失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function removeMember(member: GroupMember) {
    setBusy(member.member_id);
    try {
      await api.removeGroupMember(group.group_id, member.member_id);
      setRemoving(undefined);
      await reload();
      notify({ title: "已移除成员", description: member.display_name, status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "移除成员失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  return <div className="gc-tab-body">
    {!group.members.length && <p className="gc-hint">群聊还没有 Muse 机器人。</p>}
    <ul className="gc-member-list">
      {group.members.map((member) => {
        const draft = drafts[member.member_id] ?? { display_name: member.display_name, role_prompt: member.role_prompt };
        const dirty = draft.display_name !== member.display_name || draft.role_prompt !== member.role_prompt;
        return <li className="gc-member-card" key={member.member_id}>
          <div className="gc-member-head">
            <AccentAvatar name={member.display_name} color={member.accent_color} />
            <div className="gc-member-identity">
              <input className="gc-input gc-member-name" aria-label="成员显示名" value={draft.display_name}
                onChange={(event) => setDrafts((current) => ({
                  ...current, [member.member_id]: { ...draft, display_name: event.target.value },
                }))} />
              <span className="gc-member-account">{member.account_id}</span>
            </div>
            <button type="button" className="gc-icon-button" aria-label={`移除 ${member.display_name}`} title="移除成员"
              disabled={busy === member.member_id} onClick={() => setRemoving(member)}>
              <Trash2 size={14} />
            </button>
          </div>
          <textarea className="gc-input gc-member-prompt" rows={2} aria-label={`${member.display_name} 的人设指令`}
            placeholder="人设与分工指令" value={draft.role_prompt}
            onChange={(event) => setDrafts((current) => ({
              ...current, [member.member_id]: { ...draft, role_prompt: event.target.value },
            }))} />
          <div className="gc-accent-row" role="group" aria-label="成员颜色">
            {accentOptions.map(([value, label]) => <button type="button" key={value} title={label}
              aria-label={`${label}${member.accent_color === value ? "，已选择" : ""}`}
              aria-pressed={member.accent_color === value} className={`gc-swatch gc-accent-${value}`}
              onClick={() => void patchMember(member, { accent_color: value })} />)}
          </div>
          <div className="gc-member-foot">
            <Toggle checked={member.auto_reply} label="自动回复" disabled={busy === member.member_id}
              onChange={(next) => void patchMember(member, { auto_reply: next })} />
            <Toggle checked={member.enabled} label="参与群聊" disabled={busy === member.member_id}
              onChange={(next) => void patchMember(member, { enabled: next })} />
            {dirty && <Button size="sm" variant="outline" className="action-button"
              disabled={busy === member.member_id} onClick={() => void saveMember(member)}>
              {busy === member.member_id ? <LoaderCircle className="gc-spin" size={14} /> : <Check size={14} />}保存
            </Button>}
          </div>
        </li>;
      })}
    </ul>
    <div className="gc-add-member">
      <label htmlFor="gc-add-account">添加 Muse 机器人</label>
      {available.length ? <div className="gc-inline-form">
        <select id="gc-add-account" className="gc-select" value={addAccount}
          onChange={(event) => setAddAccount(event.target.value)}>
          {available.map((account) => <option key={account.id} value={account.id}>{accountName(account)}</option>)}
        </select>
        <Button size="sm" className="action-button" disabled={busy === "add" || !addAccount}
          onClick={() => void addMember()}>
          {busy === "add" ? <LoaderCircle className="gc-spin" size={14} /> : <Plus size={14} />}添加
        </Button>
      </div> : <p className="gc-hint">所有 Muse 账号都已加入。</p>}
    </div>
    <AlertDialog.Root open={!!removing} onOpenChange={(open) => { if (!open) setRemoving(undefined); }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="proxy-dialog-overlay" />
        <AlertDialog.Content className="panel proxy-dialog gc-dialog">
          <AlertDialog.Title>移除成员？</AlertDialog.Title>
          <AlertDialog.Description>{removing?.display_name} 将不再参与这个群聊。</AlertDialog.Description>
          <div className="proxy-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <Button disabled={!!busy} onClick={() => { if (removing) void removeMember(removing); }}>移除</Button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  </div>;
}

function StrategyTab({ api, group, notify, reload, onDeleted }: {
  api: ConsoleApi; group: GroupChat; notify: Notify;
  reload: () => Promise<GroupChat | undefined>; onDeleted: () => void;
}) {
  const [form, setForm] = useState({
    name: group.name, description: group.description, mode: group.orchestration_mode,
    strategy: group.reply_strategy, rounds: group.max_auto_rounds, moderator: group.moderator_member_id ?? "",
  });
  const [saving, setSaving] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const signature = [group.name, group.description, group.orchestration_mode, group.reply_strategy,
    group.max_auto_rounds, group.moderator_member_id].join("|");
  useEffect(() => {
    setForm({
      name: group.name, description: group.description, mode: group.orchestration_mode,
      strategy: group.reply_strategy, rounds: group.max_auto_rounds, moderator: group.moderator_member_id ?? "",
    });
  }, [signature]);

  async function save() {
    setSaving(true);
    try {
      await api.updateGroup(group.group_id, {
        name: form.name.trim() || group.name,
        description: form.description,
        orchestration_mode: form.mode,
        reply_strategy: form.strategy,
        max_auto_rounds: form.rounds,
        moderator_member_id: form.mode === "moderator" ? form.moderator || null : null,
      });
      await reload();
      notify({ title: "群聊策略已保存", status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "保存群聊策略失败。"), status: "error" });
    } finally {
      setSaving(false);
    }
  }

  const moderatorMissing = form.mode === "moderator" && !form.moderator;

  async function removeGroup() {
    setSaving(true);
    try {
      await api.deleteGroup(group.group_id);
      setConfirming(false);
      notify({ title: "群聊已删除", description: group.name, status: "success" });
      onDeleted();
    } catch (error) {
      notify({ title: errorText(error, "删除群聊失败。"), status: "error" });
    } finally {
      setSaving(false);
    }
  }

  return <div className="gc-tab-body">
    <div className="gc-field">
      <label htmlFor="gc-group-name">群聊名称</label>
      <input id="gc-group-name" className="gc-input" value={form.name}
        onChange={(event) => setForm({ ...form, name: event.target.value })} />
    </div>
    <div className="gc-field">
      <label htmlFor="gc-group-desc">说明</label>
      <textarea id="gc-group-desc" className="gc-input" rows={2} value={form.description}
        placeholder="这个群聊负责什么" onChange={(event) => setForm({ ...form, description: event.target.value })} />
    </div>
    <div className="gc-field">
      <label htmlFor="gc-mode">发言模式</label>
      <select id="gc-mode" className="gc-select" value={form.mode}
        onChange={(event) => setForm({ ...form, mode: event.target.value as OrchestrationMode })}>
        <option value="mention_or_all">提及或全员</option>
        <option value="round_robin">多轮接力</option>
        <option value="moderator">主持人</option>
      </select>
    </div>
    <div className="gc-field">
      <label htmlFor="gc-strategy">回复策略</label>
      <select id="gc-strategy" className="gc-select" value={form.strategy}
        onChange={(event) => setForm({ ...form, strategy: event.target.value as ReplyStrategy })}>
        <option value="sequential">顺序接力</option>
        <option value="parallel">并行回复</option>
      </select>
    </div>
    {form.mode === "round_robin" && <div className="gc-field">
      <label htmlFor="gc-rounds">自动轮数</label>
      <input id="gc-rounds" className="gc-input" type="number" min={1} max={5} value={form.rounds}
        onChange={(event) => setForm({ ...form, rounds: Math.min(5, Math.max(1, Number(event.target.value) || 1)) })} />
    </div>}
    {form.mode === "moderator" && <div className="gc-field">
      <label htmlFor="gc-moderator">主持人</label>
      <select id="gc-moderator" className="gc-select" value={form.moderator}
        onChange={(event) => setForm({ ...form, moderator: event.target.value })}>
        <option value="">选择成员</option>
        {group.members.map((member) => <option key={member.member_id} value={member.member_id}>
          {member.display_name}
        </option>)}
      </select>
    </div>}
    {moderatorMissing && <p className="gc-hint">选择主持人后才能保存。</p>}
    <Button className="action-button gc-save" disabled={saving || moderatorMissing} onClick={() => void save()}>
      {saving ? <LoaderCircle className="gc-spin" size={15} /> : <Check size={15} />}保存策略
    </Button>
    <div className="gc-danger-zone">
      <div><strong>删除群聊</strong><p>消息与绑定会一并删除。</p></div>
      <Button variant="outline" size="sm" className="action-button gc-danger" disabled={saving}
        onClick={() => setConfirming(true)}><Trash2 size={14} />删除</Button>
    </div>
    <AlertDialog.Root open={confirming} onOpenChange={setConfirming}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="proxy-dialog-overlay" />
        <AlertDialog.Content className="panel proxy-dialog gc-dialog">
          <AlertDialog.Title>删除群聊？</AlertDialog.Title>
          <AlertDialog.Description>{group.name} 的消息记录和输出绑定将无法恢复。</AlertDialog.Description>
          <div className="proxy-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <Button disabled={saving} onClick={() => void removeGroup()}>删除</Button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  </div>;
}

type OutputForm = {
  candidate: string; channel: ImChannel; scope: "group" | "private"; chat_id: string; thread_id: string; label: string;
  sync_mode: OutputSyncMode; include_user_messages: boolean; include_attachments: boolean;
  inbound_enabled: boolean; inbound_trigger: InboundTriggerMode; inbound_prefix: string;
};

const emptyOutput: OutputForm = {
  candidate: "", channel: "telegram", scope: "group", chat_id: "", thread_id: "", label: "",
  sync_mode: "all_bot_replies", include_user_messages: true, include_attachments: true,
  inbound_enabled: true, inbound_trigger: "mention_or_prefix", inbound_prefix: "",
};

function candidateKey(candidate: GroupOutputCandidate) {
  return [candidate.source, candidate.channel, candidate.scope, candidate.chat_id, candidate.thread_id ?? ""].join(":");
}

function OutputsTab({ api, group, notify, reload }: {
  api: ConsoleApi; group: GroupChat; notify: Notify; reload: () => Promise<GroupChat | undefined>;
}) {
  const [form, setForm] = useState<OutputForm>(emptyOutput);
  const [busy, setBusy] = useState("");
  const [removing, setRemoving] = useState<GroupOutputBinding>();
  const [showForm, setShowForm] = useState(!group.outputs.length);
  const candidates = useResource(useCallback((signal: AbortSignal) =>
    api.groupOutputCandidates(group.group_id, signal), [api, group.group_id]));
  const selected = candidates.data?.find((candidate) => candidateKey(candidate) === form.candidate);

  function chooseCandidate(key: string) {
    const candidate = candidates.data?.find((item) => candidateKey(item) === key);
    if (!candidate) {
      setForm({ ...form, candidate: key });
      return;
    }
    setForm({
      ...form, candidate: key, channel: candidate.channel, scope: candidate.scope, chat_id: candidate.chat_id,
      thread_id: candidate.thread_id ?? "", label: candidate.label,
    });
  }

  async function addBinding(event: FormEvent) {
    event.preventDefault();
    if (!form.chat_id.trim()) return;
    setBusy("add");
    try {
      await api.addGroupOutput(group.group_id, {
        channel: form.channel, scope: form.scope, chat_id: form.chat_id.trim(),
        thread_id: form.thread_id.trim() || null, label: form.label.trim() || form.chat_id.trim(),
        sync_mode: form.sync_mode, include_user_messages: form.include_user_messages,
        include_attachments: form.include_attachments, inbound_enabled: form.inbound_enabled,
        inbound_trigger: form.inbound_trigger, inbound_prefix: form.inbound_prefix.trim(),
      });
      await reload();
      setForm(emptyOutput);
      setShowForm(false);
      notify({ title: "已添加输出绑定", status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "添加输出绑定失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function patchBinding(binding: GroupOutputBinding, patch: Partial<GroupOutputBinding>) {
    setBusy(binding.binding_id);
    try {
      await api.updateGroupOutput(group.group_id, binding.binding_id, patch);
      await reload();
    } catch (error) {
      notify({ title: errorText(error, "更新绑定失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function removeBinding(binding: GroupOutputBinding) {
    setBusy(binding.binding_id);
    try {
      await api.removeGroupOutput(group.group_id, binding.binding_id);
      setRemoving(undefined);
      await reload();
      notify({ title: "已删除输出绑定", status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "删除绑定失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function testBinding(binding: GroupOutputBinding) {
    setBusy(binding.binding_id);
    try {
      const result = await api.testGroupOutput(group.group_id, binding.binding_id);
      notify(result.ok
        ? { title: "测试消息已发送", description: binding.label, status: "success" }
        : { title: "测试发送失败", description: result.error ?? "请检查绑定配置。", status: "error" });
    } catch (error) {
      notify({ title: errorText(error, "测试发送失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  const scopeLabel = (scope: string) => scope === "group" ? "群聊" : "私聊";

  return <div className="gc-tab-body">
    <div className="gc-output-head">
      <span>{group.outputs.length} 个绑定</span>
      <Button size="sm" variant="outline" className="action-button" onClick={() => setShowForm(!showForm)}>
        <Plus size={14} />添加绑定
      </Button>
    </div>
    {!group.outputs.length && <p className="gc-hint">绑定 IM 后，机器人回复可以同步到群聊或私聊。</p>}
    <ul className="gc-output-list">
      {group.outputs.map((binding) => <li className="gc-output-card" key={binding.binding_id}>
        <div className="gc-output-head">
          <div className="gc-output-identity">
            <strong>{binding.label || channelLabel(binding.channel)}</strong>
            <span>{channelLabel(binding.channel)} / {scopeLabel(binding.scope)} / {binding.chat_id}</span>
            {binding.thread_id && <span>话题 {binding.thread_id}</span>}
          </div>
          <div className="gc-output-actions">
            <button type="button" className="gc-icon-button" title="测试发送" aria-label="测试发送"
              disabled={busy === binding.binding_id} onClick={() => void testBinding(binding)}>
              {busy === binding.binding_id ? <LoaderCircle className="gc-spin" size={14} /> : <Send size={14} />}
            </button>
            <button type="button" className="gc-icon-button" title="删除绑定" aria-label="删除绑定"
              disabled={busy === binding.binding_id} onClick={() => setRemoving(binding)}><Trash2 size={14} /></button>
          </div>
        </div>
        <div className="gc-field-row">
          <label>同步方式
            <select className="gc-select" value={binding.sync_mode}
              onChange={(event) => void patchBinding(binding, { sync_mode: event.target.value as OutputSyncMode })}>
              {Object.entries(syncLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <label>回流触发
            <select className="gc-select" value={binding.inbound_trigger}
              disabled={!binding.inbound_enabled}
              onChange={(event) => void patchBinding(binding, {
                inbound_trigger: event.target.value as InboundTriggerMode,
              })}>
              {Object.entries(triggerLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
        </div>
        {binding.inbound_enabled && binding.inbound_trigger === "mention_or_prefix" && <div className="gc-field">
          <label htmlFor={`gc-prefix-${binding.binding_id}`}>回流前缀</label>
          <input id={`gc-prefix-${binding.binding_id}`} className="gc-input" defaultValue={binding.inbound_prefix}
            placeholder="例如 !群" onBlur={(event) => {
              if (event.target.value !== binding.inbound_prefix) {
                void patchBinding(binding, { inbound_prefix: event.target.value });
              }
            }} />
        </div>}
        <div className="gc-toggle-grid">
          <Toggle checked={binding.enabled} label="启用"
            onChange={(next) => void patchBinding(binding, { enabled: next })} />
          <Toggle checked={binding.include_user_messages} label="同步用户消息"
            onChange={(next) => void patchBinding(binding, { include_user_messages: next })} />
          <Toggle checked={binding.include_attachments} label="同步附件"
            onChange={(next) => void patchBinding(binding, { include_attachments: next })} />
          <Toggle checked={binding.inbound_enabled} label="双向回流"
            onChange={(next) => void patchBinding(binding, { inbound_enabled: next })} />
        </div>
      </li>)}
    </ul>
    {showForm && <form className="gc-output-form" onSubmit={(event) => void addBinding(event)}>
      <div className="gc-form-title"><Link2 size={15} />新增输出绑定</div>
      {!!candidates.data?.length && <div className="gc-field">
        <label htmlFor="gc-candidate">从现有路由或会话选择</label>
        <select id="gc-candidate" className="gc-select" value={form.candidate}
          onChange={(event) => chooseCandidate(event.target.value)}>
          <option value="">手动填写</option>
          {candidates.data.map((candidate) => <option key={candidateKey(candidate)} value={candidateKey(candidate)}>
            {channelLabel(candidate.channel)} / {scopeLabel(candidate.scope)} / {candidate.label}
          </option>)}
        </select>
      </div>}
      <div className="gc-field-row">
        <label>平台
          <select className="gc-select" value={form.channel}
            onChange={(event) => setForm({ ...form, channel: event.target.value as ImChannel })}>
            {imChannels.map((channel) => <option key={channel} value={channel}>{channelLabel(channel)}</option>)}
          </select>
        </label>
        <label>范围
          <select className="gc-select" value={form.scope}
            onChange={(event) => setForm({ ...form, scope: event.target.value as "group" | "private" })}>
            <option value="group">群聊</option>
            <option value="private">私聊</option>
          </select>
        </label>
      </div>
      <div className="gc-field">
        <label htmlFor="gc-chat-id">Chat ID</label>
        <input id="gc-chat-id" className="gc-input" required value={form.chat_id}
          placeholder={selected?.chat_id ?? "会话或群组 ID"}
          onChange={(event) => setForm({ ...form, chat_id: event.target.value })} />
      </div>
      {(form.channel === "telegram" || form.channel === "feishu" || form.channel === "slack") && form.scope === "group" && <div className="gc-field">
        <label htmlFor="gc-thread-id">话题 ID</label>
        <input id="gc-thread-id" className="gc-input" value={form.thread_id}
          placeholder="可选" onChange={(event) => setForm({ ...form, thread_id: event.target.value })} />
      </div>}
      <div className="gc-field">
        <label htmlFor="gc-output-label">显示名称</label>
        <input id="gc-output-label" className="gc-input" value={form.label}
          placeholder={form.chat_id || "例如 产品群"} onChange={(event) => setForm({ ...form, label: event.target.value })} />
      </div>
      <div className="gc-field">
        <label htmlFor="gc-sync-mode">同步方式</label>
        <select id="gc-sync-mode" className="gc-select" value={form.sync_mode}
          onChange={(event) => setForm({ ...form, sync_mode: event.target.value as OutputSyncMode })}>
          {Object.entries(syncLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </div>
      <div className="gc-toggle-grid">
        <Toggle checked={form.include_user_messages} label="同步用户消息"
          onChange={(next) => setForm({ ...form, include_user_messages: next })} />
        <Toggle checked={form.include_attachments} label="同步附件"
          onChange={(next) => setForm({ ...form, include_attachments: next })} />
        <Toggle checked={form.inbound_enabled} label="双向回流"
          onChange={(next) => setForm({ ...form, inbound_enabled: next })} />
      </div>
      {form.inbound_enabled && <div className="gc-field-row">
        <label>回流触发
          <select className="gc-select" value={form.inbound_trigger}
            onChange={(event) => setForm({ ...form, inbound_trigger: event.target.value as InboundTriggerMode })}>
            {Object.entries(triggerLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
        <label>回流前缀
          <input className="gc-input" value={form.inbound_prefix} placeholder="可选"
            onChange={(event) => setForm({ ...form, inbound_prefix: event.target.value })} />
        </label>
      </div>}
      <div className="gc-form-actions">
        <Button type="button" variant="ghost" onClick={() => setShowForm(false)}>取消</Button>
        <Button type="submit" className="action-button" disabled={busy === "add" || !form.chat_id.trim()}>
          {busy === "add" ? <LoaderCircle className="gc-spin" size={15} /> : <Link2 size={15} />}添加绑定
        </Button>
      </div>
    </form>}
    <AlertDialog.Root open={!!removing} onOpenChange={(open) => { if (!open) setRemoving(undefined); }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="proxy-dialog-overlay" />
        <AlertDialog.Content className="panel proxy-dialog gc-dialog">
          <AlertDialog.Title>删除输出绑定？</AlertDialog.Title>
          <AlertDialog.Description>{removing?.label || removing?.chat_id} 将不再同步消息。</AlertDialog.Description>
          <div className="proxy-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <Button disabled={!!busy} onClick={() => { if (removing) void removeBinding(removing); }}>删除</Button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  </div>;
}

function Composer({ group, text, files, disabled, sending, mentionOpen, mentionMembers, mentionIndex,
  onText, onFiles, onSend, onStop, onMentionIndex, onMentionClose,
}: {
  group: GroupChat; text: string; files: File[]; disabled: boolean; sending: boolean;
  mentionOpen: boolean; mentionMembers: GroupMember[]; mentionIndex: number;
  onText: (value: string, caret: number) => void; onFiles: (files: File[]) => void;
  onSend: () => void; onStop: () => void; onMentionIndex: (index: number) => void; onMentionClose: () => void;
}) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);

  function pickMention(member: GroupMember) {
    const input = inputRef.current;
    const caret = input?.selectionStart ?? text.length;
    const at = text.lastIndexOf("@", caret - 1);
    const before = text.slice(0, at < 0 ? caret : at);
    onText(`${before}@${member.display_name} `, before.length + member.display_name.length + 2);
    requestAnimationFrame(() => {
      const node = inputRef.current;
      if (!node) return;
      node.focus({ preventScroll: true });
      const position = before.length + member.display_name.length + 2;
      node.setSelectionRange(position, position);
    });
  }

  function handleKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (mentionOpen && mentionMembers.length) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        onMentionIndex((mentionIndex + 1) % mentionMembers.length);
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        onMentionIndex((mentionIndex - 1 + mentionMembers.length) % mentionMembers.length);
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        pickMention(mentionMembers[Math.min(mentionIndex, mentionMembers.length - 1)]);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        onMentionClose();
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      onSend();
    }
  }

  function handlePaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    if (disabled) return;
    const pasted: File[] = [];
    for (const item of Array.from(event.clipboardData?.items ?? [])) {
      if (item.kind === "file") {
        const file = item.getAsFile();
        if (file) pasted.push(file);
      }
    }
    if (pasted.length) {
      onFiles([...files, ...pasted]);
      if (!event.clipboardData?.getData("text/plain")) event.preventDefault();
    }
  }

  return <div className="gc-composer">
    {mentionOpen && mentionMembers.length > 0 && <div className="gc-mention-popover" role="listbox" aria-label="提及成员">
      <span className="gc-mention-title"><AtSign size={13} />选择成员</span>
      {mentionMembers.map((member, index) => <button type="button" key={member.member_id} role="option"
        aria-selected={index === mentionIndex} className="gc-mention-option"
        onMouseEnter={() => onMentionIndex(index)}
        onClick={() => pickMention(member)}>
        <AccentAvatar name={member.display_name} color={member.accent_color} size="sm" />
        <span>{member.display_name}</span>
        {member.role_prompt && <small>{member.role_prompt.slice(0, 24)}</small>}
      </button>)}
    </div>}
    {!!files.length && <ul className="gc-draft-files" aria-label="待发送附件">
      {files.map((file, index) => <li className="gc-file-chip" key={`${file.name}-${file.lastModified}-${index}`}>
        {file.type.startsWith("image/") ? <ImageIcon size={13} /> : <FileText size={13} />}
        <span>{file.name}</span><small>{fileSize(file.size)}</small>
        <button type="button" aria-label={`移除 ${file.name}`}
          onClick={() => onFiles(files.filter((_, position) => position !== index))}><X size={12} /></button>
      </li>)}
    </ul>}
    <div className="gc-composer-box">
      <input ref={picker} type="file" multiple hidden aria-label="选择附件"
        onChange={(event) => {
          const picked = Array.from(event.currentTarget.files ?? []);
          if (picked.length) onFiles([...files, ...picked]);
          event.currentTarget.value = "";
        }} />
      <button type="button" className="gc-icon-button" aria-label="上传附件" title="上传附件"
        disabled={disabled} onClick={() => picker.current?.click()}><Paperclip size={16} /></button>
      <textarea ref={inputRef} className="gc-composer-input" rows={1} value={text} disabled={disabled}
        placeholder={`发送消息，输入 @ 提及成员`} aria-label="群聊消息"
        onChange={(event) => onText(event.target.value, event.target.selectionStart ?? event.target.value.length)}
        onKeyDown={handleKey} onPaste={handlePaste} />
      {group.running
        ? <Button size="icon" variant="outline" className="gc-send gc-stop" aria-label="停止本轮回复"
          title="停止本轮回复" onClick={onStop}><Square size={15} /></Button>
        : <Button size="icon" className="gc-send" aria-label="发送消息" title="发送消息"
          disabled={disabled || sending || (!text.trim() && !files.length)} onClick={onSend}>
          {sending ? <LoaderCircle className="gc-spin" size={16} /> : <ArrowUp size={17} />}
        </Button>}
    </div>
    <p className="gc-composer-note">Enter 发送，Shift + Enter 换行。{group.running ? "机器人正在回复。" : ""}</p>
  </div>;
}

export function GroupChatPage({ api, accounts, notify }: {
  api: ConsoleApi; accounts: Accounts; notify: Notify;
}) {
  const groups = useResource(useCallback((signal: AbortSignal) => api.groups(false, signal), [api]));
  const refreshGroups = groups.refresh;
  const [selectedId, setSelectedId] = useState<string>();
  const [group, setGroup] = useState<GroupChat>();
  const [groupLoading, setGroupLoading] = useState(false);
  const [groupError, setGroupError] = useState("");
  const [groupRevision, setGroupRevision] = useState(0);
  const [messages, setMessages] = useState<GroupMessage[]>([]);
  const [messagesLoading, setMessagesLoading] = useState(false);
  const [messagesError, setMessagesError] = useState("");
  const [messageRevision, setMessageRevision] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const [thinking, setThinking] = useState<string[]>([]);
  const [running, setRunning] = useState(false);
  const [streamState, setStreamState] = useState<"connecting" | "live" | "reconnecting">("connecting");
  const [streamError, setStreamError] = useState("");
  const [reconnectRevision, setReconnectRevision] = useState(0);
  const [settingsOpen, setSettingsOpen] = useState(() => window.matchMedia("(min-width: 1241px)").matches);
  const [groupsOpen, setGroupsOpen] = useState(false);
  const [tab, setTab] = useState<"members" | "strategy" | "outputs">("members");
  const [filter, setFilter] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState("");
  const [createName, setCreateName] = useState("");
  const [createDesc, setCreateDesc] = useState("");
  const [createMemberIds, setCreateMemberIds] = useState<string[]>([]);
  const [createMode, setCreateMode] = useState<OrchestrationMode>("mention_or_all");
  const [createStrategy, setCreateStrategy] = useState<ReplyStrategy>("sequential");
  const [text, setText] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [sending, setSending] = useState(false);
  const [pushing, setPushing] = useState<number>();
  const [dragging, setDragging] = useState(false);
  const [mention, setMention] = useState<{ query: string; index: number }>();
  const follow = useRef(true);
  const dragDepth = useRef(0);
  const viewport = useRef<HTMLDivElement>(null);
  const loadedFor = useRef<string | undefined>(undefined);
  const activeGroup = useRef<string | undefined>(undefined);
  activeGroup.current = selectedId;

  useEffect(() => {
    const loaded = groups.data;
    if (!loaded) return;
    if (!loaded.length) {
      if (selectedId) setSelectedId(undefined);
      return;
    }
    if (!selectedId || !loaded.some((item) => item.group_id === selectedId)) setSelectedId(loaded[0].group_id);
  }, [groups.data, selectedId]);

  useEffect(() => {
    if (!selectedId) {
      setGroup(undefined);
      setMessages([]);
      setHasMore(false);
      return;
    }
    if (loadedFor.current !== selectedId) {
      loadedFor.current = selectedId;
      setGroup(undefined);
      setMessages([]);
      setHasMore(false);
      setText("");
      setFiles([]);
      setMention(undefined);
      setSending(false);
      setPushing(undefined);
      setStreamError("");
      follow.current = true;
    }
    const controller = new AbortController();
    setGroupLoading(true);
    setGroupError("");
    void api.getGroup(selectedId, controller.signal).then(
      (value) => {
        if (controller.signal.aborted) return;
        setGroup(value);
        setThinking(value.thinking_member_ids);
        setRunning(value.running);
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setGroupError(errorText(error, "读取群聊失败。"));
      },
    ).finally(() => { if (!controller.signal.aborted) setGroupLoading(false); });
    return () => controller.abort();
  }, [api, selectedId, groupRevision]);

  useEffect(() => {
    if (!selectedId) return;
    const controller = new AbortController();
    setMessagesLoading(true);
    setMessagesError("");
    setMessages([]);
    setHasMore(false);
    follow.current = true;
    void api.groupMessages(selectedId, controller.signal, { limit: PAGE_SIZE }).then(
      (result) => {
        if (controller.signal.aborted) return;
        setMessages(result.messages);
        setHasMore(result.has_more);
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setMessagesError(errorText(error, "读取群聊消息失败。"));
      },
    ).finally(() => { if (!controller.signal.aborted) setMessagesLoading(false); });
    return () => controller.abort();
  }, [api, selectedId, messageRevision]);

  useEffect(() => {
    if (!selectedId || !reconnectRevision) return;
    let cancelled = false;
    void api.groupMessages(selectedId, undefined, { limit: PAGE_SIZE }).then((result) => {
      if (!cancelled) setMessages((previous) => mergeMessages([...previous, ...result.messages]));
    }, () => undefined);
    return () => { cancelled = true; };
  }, [api, selectedId, reconnectRevision]);

  useEffect(() => {
    if (!selectedId) return;
    let source: EventSource | undefined;
    let timer: number | undefined;
    let disposed = false;
    let opened = false;
    let delay = 2000;
    const accept = (raw: string) => {
      let event: GroupStreamEvent;
      try {
        event = JSON.parse(raw) as GroupStreamEvent;
      } catch {
        return;
      }
      if (!event || event.group_id && event.group_id !== selectedId) return;
      if (event.type === "message" && event.message) {
        const incoming = event.message;
        setMessages((previous) => mergeMessages([...previous, incoming]));
      } else if (event.type === "member_thinking") {
        setThinking((previous) => event.thinking_member_ids
          ?? (event.member_id && !previous.includes(event.member_id) ? [...previous, event.member_id] : previous));
        if (event.running !== undefined) setRunning(event.running);
        else setRunning(true);
      } else if (event.type === "member_done" || event.type === "member_error") {
        setThinking((previous) => event.thinking_member_ids
          ?? previous.filter((id) => id !== event.member_id));
        setStreamError(event.type === "member_error" ? event.error || "成员回复失败。" : "");
      } else if (event.type === "round_started") {
        setRunning(true);
        setStreamError("");
        if (event.thinking_member_ids) setThinking(event.thinking_member_ids);
      } else if (event.type === "round_finished") {
        setRunning(false);
        setThinking([]);
        setStreamError("");
        setGroupRevision((revision) => revision + 1);
      } else if (event.type === "delivery" && (event.deliveries || event.delivery)) {
        const messageId = event.message_id ?? event.message?.id;
        setMessages((previous) => {
          const target = messageId != null
            ? previous.findIndex((item) => item.id === messageId)
            : previous.length - 1;
          if (target < 0) return previous;
          const next = [...previous];
          const updatedDeliveries = event.deliveries
            ?? (event.delivery ? [...next[target].deliveries, event.delivery] : next[target].deliveries);
          next[target] = { ...next[target], deliveries: updatedDeliveries };
          return next;
        });
      } else if (event.type === "group_updated") {
        if (event.thinking_member_ids) setThinking(event.thinking_member_ids);
        if (event.running !== undefined) setRunning(event.running);
        setGroupRevision((revision) => revision + 1);
        void refreshGroups();
      }
    };
    const connect = () => {
      if (disposed) return;
      source = new EventSource(api.groupEventsUrl(selectedId));
      const listener = (message: MessageEvent) => {
        if (typeof message.data === "string") accept(message.data);
      };
      source.onmessage = listener;
      source.addEventListener("group_event", listener as EventListener);
      source.onopen = () => {
        setStreamState("live");
        delay = 2000;
        if (opened) {
          setReconnectRevision((revision) => revision + 1);
          setGroupRevision((revision) => revision + 1);
        }
        opened = true;
      };
      source.onerror = () => {
        setStreamState("reconnecting");
        if (source?.readyState === EventSource.CLOSED) {
          window.clearTimeout(timer);
          timer = window.setTimeout(connect, delay);
          delay = Math.min(delay * 2, 30_000);
        }
      };
    };
    setStreamState("connecting");
    connect();
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      source?.close();
    };
  }, [api, selectedId, refreshGroups]);

  useEffect(() => {
    const node = viewport.current;
    if (!node || !follow.current) return;
    node.scrollTop = node.scrollHeight;
  }, [messages, thinking, messagesLoading]);

  useEffect(() => {
    const wide = window.matchMedia("(min-width: 1241px)");
    const sync = () => { if (wide.matches) setSettingsOpen(true); };
    wide.addEventListener("change", sync);
    return () => wide.removeEventListener("change", sync);
  }, []);

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setGroupsOpen(false);
      if (!window.matchMedia("(min-width: 1241px)").matches) setSettingsOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const reload = useCallback(async () => {
    if (!selectedId) return undefined;
    const groupId = selectedId;
    try {
      const value = await api.getGroup(groupId);
      if (activeGroup.current !== groupId) return value;
      setGroup(value);
      setThinking(value.thinking_member_ids);
      setRunning(value.running);
      void refreshGroups();
      return value;
    } catch (error) {
      notify({ title: errorText(error, "刷新群聊失败。"), status: "error" });
      return undefined;
    }
  }, [api, selectedId, refreshGroups, notify]);

  const mentionMembers = useMemo(() => {
    if (!mention || !group) return [];
    const query = mention.query.toLocaleLowerCase();
    return group.members.filter((member) => member.enabled
      && member.display_name.toLocaleLowerCase().includes(query));
  }, [mention, group]);

  function updateText(value: string, caret: number) {
    setText(value);
    const slice = value.slice(0, caret);
    const at = slice.lastIndexOf("@");
    if (at < 0) {
      setMention(undefined);
      return;
    }
    const previous = at > 0 ? slice[at - 1] : "";
    const query = slice.slice(at + 1);
    if ((previous && !/\s/.test(previous)) || /\s/.test(query)) {
      setMention(undefined);
      return;
    }
    const matches = (group?.members ?? []).filter((member) => member.enabled
      && member.display_name.toLocaleLowerCase().includes(query.toLocaleLowerCase()));
    if (!matches.length) {
      setMention(undefined);
      return;
    }
    setMention({ query, index: 0 });
  }

  async function send() {
    if (!group || sending || !text.trim() && !files.length) return;
    const groupId = group.group_id;
    const mentionedIds = group.members
      .filter((member) => text.includes(`@${member.display_name}`))
      .map((member) => member.member_id);
    setSending(true);
    try {
      const sent = await api.sendGroupMessage(groupId, text.trim(), mentionedIds, files);
      if (activeGroup.current !== groupId) return;
      setText("");
      setFiles([]);
      setMention(undefined);
      if (sent.triggered_member_ids?.length) setRunning(true);
      const result = await api.groupMessages(groupId, undefined, { limit: PAGE_SIZE });
      if (activeGroup.current !== groupId) return;
      setMessages((previous) => mergeMessages([...previous, ...result.messages]));
    } catch (error) {
      notify({ title: errorText(error, "发送消息失败。"), status: "error" });
    } finally {
      setSending(false);
    }
  }

  async function stop() {
    if (!group) return;
    const groupId = group.group_id;
    try {
      await api.stopGroupRound(groupId);
      if (activeGroup.current !== groupId) return;
      setRunning(false);
      setThinking([]);
      notify({ title: "已请求停止本轮回复", status: "neutral" });
    } catch (error) {
      notify({ title: errorText(error, "停止失败。"), status: "error" });
    }
  }

  async function push(message: GroupMessage) {
    if (!group) return;
    const groupId = group.group_id;
    if (!group.outputs.length) {
      notify({ title: "尚未绑定输出目标", description: "在输出绑定中添加 IM 群聊或私聊。", status: "neutral" });
      return;
    }
    setPushing(message.id);
    try {
      const result = await api.deliverGroupMessage(groupId, message.id);
      if (activeGroup.current !== groupId) return;
      if (result.deliveries?.length) {
        setMessages((previous) => previous.map((item) => item.id === message.id
          ? { ...item, deliveries: result.deliveries ?? item.deliveries } : item));
        const failed = result.deliveries.filter((delivery) => !delivery.ok);
        notify(failed.length
          ? { title: "部分目标推送失败", description: failed[0].error || failed[0].label, status: "error" }
          : { title: "已推送到绑定目标", status: "success" });
      } else {
        notify({ title: "已推送到绑定目标", status: "success" });
      }
    } catch (error) {
      notify({ title: errorText(error, "推送失败。"), status: "error" });
    } finally {
      setPushing(undefined);
    }
  }

  async function loadEarlier() {
    const first = messages[0];
    if (!group || !first || loadingEarlier || !hasMore) return;
    const groupId = group.group_id;
    setLoadingEarlier(true);
    try {
      const result = await api.groupMessages(groupId, undefined, { beforeId: first.id, limit: PAGE_SIZE });
      if (activeGroup.current !== groupId) return;
      const node = viewport.current;
      const previousHeight = node?.scrollHeight ?? 0;
      setMessages((previous) => mergeMessages([...result.messages, ...previous]));
      setHasMore(result.has_more);
      requestAnimationFrame(() => {
        if (node) node.scrollTop = node.scrollHeight - previousHeight;
      });
    } catch (error) {
      notify({ title: errorText(error, "加载更早消息失败。"), status: "error" });
    } finally {
      setLoadingEarlier(false);
    }
  }

  async function updateQuickMode(value: string) {
    if (!group) return;
    const groupId = group.group_id;
    const modes: Record<string, { mode: OrchestrationMode; strategy: ReplyStrategy }> = {
      mention_sequential: { mode: "mention_or_all", strategy: "sequential" },
      mention_parallel: { mode: "mention_or_all", strategy: "parallel" },
      round_robin: { mode: "round_robin", strategy: "sequential" },
      moderator: { mode: "moderator", strategy: "sequential" },
    };
    const next = modes[value];
    if (!next) return;
    try {
      await api.updateGroup(groupId, { orchestration_mode: next.mode, reply_strategy: next.strategy });
      if (activeGroup.current !== groupId) return;
      await reload();
    } catch (error) {
      notify({ title: errorText(error, "切换模式失败。"), status: "error" });
    }
  }

  async function createGroup(event: FormEvent) {
    event.preventDefault();
    const name = createName.trim();
    if (!name || creating) return;
    setCreating(true);
    setCreateError("");
    try {
      const created = await api.createGroup({
        name, description: createDesc.trim(), orchestration_mode: createMode, reply_strategy: createStrategy,
      });
      const selectedAccounts = (accounts.data ?? []).filter((account) => createMemberIds.includes(account.id));
      let index = 0;
      let failedMembers = 0;
      for (const account of selectedAccounts) {
        try {
          await api.addGroupMember(created.group_id, {
            account_id: account.id, display_name: accountName(account), role_prompt: "",
            accent_color: nextAccent(index++), auto_reply: true,
          });
        } catch {
          failedMembers += 1;
        }
      }
      await refreshGroups();
      setSelectedId(created.group_id);
      setCreateOpen(false);
      setCreateName("");
      setCreateDesc("");
      setCreateMemberIds([]);
      notify(failedMembers
        ? { title: "群聊已创建", description: `${failedMembers} 个机器人未加入，可在成员设置中重试。`, status: "neutral" }
        : { title: "群聊已创建", description: name, status: "success" });
    } catch (error) {
      setCreateError(errorText(error, "创建群聊失败。"));
    } finally {
      setCreating(false);
    }
  }

  function toggleCreateMember(id: string) {
    setCreateMemberIds((current) => current.includes(id)
      ? current.filter((item) => item !== id) : [...current, id]);
  }

  function onDragEnter(event: DragEvent<HTMLElement>) {
    if (!Array.from(event.dataTransfer?.types ?? []).includes("Files")) return;
    event.preventDefault();
    dragDepth.current += 1;
    setDragging(true);
  }

  function onDragLeave(event: DragEvent<HTMLElement>) {
    if (!dragging) return;
    event.preventDefault();
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (!dragDepth.current) setDragging(false);
  }

  function onDrop(event: DragEvent<HTMLElement>) {
    event.preventDefault();
    dragDepth.current = 0;
    setDragging(false);
    const dropped = Array.from(event.dataTransfer?.files ?? []);
    if (dropped.length) setFiles((current) => [...current, ...dropped]);
  }

  const keyword = filter.trim().toLocaleLowerCase();
  const visibleGroups = (groups.data ?? []).filter((item) =>
    item.name.toLocaleLowerCase().includes(keyword) || item.description.toLocaleLowerCase().includes(keyword));
  const thinkingMembers = group?.members.filter((member) => thinking.includes(member.member_id)) ?? [];
  const quickValue = group ? quickPreset(group) : "mention_sequential";

  return <div className="group-chat-page" data-settings={settingsOpen} data-groups={groupsOpen}>
    <aside className={cn("gc-groups", groupsOpen && "is-open")} aria-label="群聊列表">
      <div className="gc-rail-head">
        <div className="gc-rail-title"><MessageSquare size={16} /><h2>群聊</h2></div>
        <Button size="icon" variant="ghost" className="gc-icon-button" aria-label="关闭群聊列表"
          onClick={() => setGroupsOpen(false)}><X size={16} /></Button>
      </div>
      <Button className="gc-new-group" onClick={() => {
        setCreateError("");
        setCreateMemberIds(accounts.current ? [accounts.current.id] : []);
        setCreateOpen(true);
      }}><Plus size={16} />新建群聊</Button>
      <div className="gc-search">
        <Search size={14} aria-hidden="true" />
        <input type="search" aria-label="搜索群聊" placeholder="搜索群聊" value={filter}
          onChange={(event) => setFilter(event.target.value)} />
      </div>
      <div className="gc-group-list">
        {!!groups.error && <Trouble retry={() => void refreshGroups()}>{errorText(groups.error, "读取群聊失败。")}</Trouble>}
        {!groups.data && groups.loading && <Busy>正在读取群聊</Busy>}
        {groups.data && !visibleGroups.length && <p className="gc-hint gc-empty-hint">
          {keyword ? "没有匹配的群聊" : "还没有群聊"}
        </p>}
        {visibleGroups.map((item) => <button type="button" key={item.group_id} className="gc-group-item"
          aria-current={item.group_id === selectedId ? "true" : undefined}
          onClick={() => { setSelectedId(item.group_id); setGroupsOpen(false); }}>
          <div className="gc-group-item-head">
            <strong>{item.name}</strong>
            {item.running && <span className="gc-live-dot" title="正在回复" />}
          </div>
          <p className="gc-group-preview">{item.last_message_preview || item.description || "暂无消息"}</p>
          <div className="gc-group-meta">
            <span><Users size={11} />{item.members.length}</span>
            <span><Link2 size={11} />{item.outputs.length}</span>
            {item.last_message_at && <time dateTime={item.last_message_at}>{listTime(item.last_message_at)}</time>}
          </div>
        </button>)}
      </div>
    </aside>
    {groupsOpen && <button type="button" className="gc-scrim gc-scrim-groups" aria-label="关闭群聊列表"
      onClick={() => setGroupsOpen(false)} />}

    <section className={cn("gc-conversation", dragging && "is-dragging")} aria-labelledby="gc-title"
      onDragEnter={onDragEnter} onDragOver={(event) => {
        if (Array.from(event.dataTransfer?.types ?? []).includes("Files")) {
          event.preventDefault();
          event.dataTransfer.dropEffect = "copy";
        }
      }} onDragLeave={onDragLeave} onDrop={onDrop}>
      {dragging && <div className="gc-drop-overlay" aria-hidden="true">
        <div><Upload size={20} /><span>松开即可添加附件</span></div>
      </div>}
      <header className="gc-header">
        <Button size="icon" variant="ghost" className="gc-mobile-groups" aria-label="切换群聊"
          onClick={() => setGroupsOpen(true)}><ChevronRight size={17} /></Button>
        <div className="gc-heading">
          <h1 id="gc-title">{group?.name ?? "多 Muse 群聊"}</h1>
          {group && <div className="gc-member-chips" aria-label="群聊成员">
            {group.members.filter((member) => member.enabled).map((member) => <span key={member.member_id}
              className="gc-member-chip" title={member.display_name}>
              <AccentAvatar name={member.display_name} color={member.accent_color} size="sm"
                thinking={thinking.includes(member.member_id)} />
              <span>{member.display_name}</span>
            </span>)}
          </div>}
        </div>
        <div className="gc-head-actions">
          {group && <label className="gc-quick-mode">
            <span>模式</span>
            <select className="gc-select" value={quickValue} disabled={groupLoading}
              onChange={(event) => void updateQuickMode(event.target.value)} aria-label="快速切换发言模式">
              <option value="mention_sequential">提及或全员</option>
              <option value="mention_parallel">并行回复</option>
              <option value="round_robin">多轮接力</option>
              <option value="moderator">主持人</option>
            </select>
          </label>}
          {group?.running && <Button size="sm" variant="outline" className="action-button gc-stop-button"
            onClick={() => void stop()}><Square size={13} />停止</Button>}
          <Button size="icon" variant="ghost" className="gc-icon-button" aria-label="群聊设置" title="群聊设置"
            onClick={() => setSettingsOpen(!settingsOpen)}><Settings2 size={17} /></Button>
        </div>
      </header>
      {selectedId && <div className="gc-stream-status" data-state={streamState} role="status">
        <span className="gc-stream-dot" />
        {streamState === "live" ? "实时连接" : streamState === "connecting" ? "正在连接" : "正在重连"}
        {streamError && <span className="gc-stream-error">{streamError}</span>}
      </div>}
      {groupError && <div className="gc-error"><Trouble retry={() => setGroupRevision((revision) => revision + 1)}>
        {groupError}
      </Trouble></div>}
      <div ref={viewport} className="gc-viewport" onScroll={(event) => {
        const node = event.currentTarget;
        follow.current = node.scrollHeight - node.clientHeight - node.scrollTop < 90;
      }}>
        <div className="gc-timeline">
          {!selectedId && groups.loading && <Busy>正在载入群聊</Busy>}
          {!selectedId && groups.data && !groups.loading && <EmptyState icon={<MessageSquare size={22} />} title="选择一个群聊">
            或新建一个多 Muse 群聊开始协作。
          </EmptyState>}
          {selectedId && messagesLoading && <Busy>正在载入消息</Busy>}
          {!!messagesError && <Trouble retry={() => setMessageRevision((revision) => revision + 1)}>{messagesError}</Trouble>}
          {selectedId && hasMore && <div className="gc-earlier">
            <Button size="sm" variant="outline" disabled={loadingEarlier}
              onClick={() => void loadEarlier()}>
              {loadingEarlier ? <LoaderCircle className="gc-spin" size={14} /> : <ChevronUp size={14} />}
              {loadingEarlier ? "正在加载" : "加载更早消息"}
            </Button>
          </div>}
          {selectedId && !messagesLoading && !messagesError && !messages.length && <EmptyState
            icon={<Bot size={22} />} title="开始群聊">
            发送第一条消息，或输入 @ 指定机器人。
          </EmptyState>}
          {messages.map((message, index) => {
            const previous = messages[index - 1];
            const divider = !previous || dayLabel(previous.created_at) !== dayLabel(message.created_at);
            return <div className="gc-message-entry" key={message.id}>
              {divider && <div className="gc-date">{dayLabel(message.created_at)}</div>}
              {group && <GroupMessageRow message={message} api={api} group={group} pushing={pushing === message.id}
                onCopy={(value) => void copyText(value, "已复制消息", notify)}
                onQuote={(value) => {
                  setText(`> ${value.replace(/\n/g, "\n> ")}\n\n${text}`);
                  requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>(".gc-composer-input")?.focus());
                }}
                onPush={(item) => void push(item)} />}
            </div>;
          })}
          {!!thinkingMembers.length && <div className="gc-thinking-row" aria-live="polite">
            <LoaderCircle className="gc-spin" size={15} />
            <span>{thinkingMembers.map((member) => member.display_name).join("、")} 正在回复</span>
          </div>}
        </div>
      </div>
      {group ? <Composer group={group} text={text} files={files} disabled={sending}
        sending={sending} mentionOpen={!!mention} mentionMembers={mentionMembers}
        mentionIndex={mention?.index ?? 0}
        onText={(value, caret) => updateText(value, caret)}
        onFiles={(next) => setFiles(next)}
        onSend={() => void send()} onStop={() => void stop()} onMentionClose={() => setMention(undefined)}
        onMentionIndex={(index) => setMention((current) => current ? { ...current, index } : current)} />
        : <div className="gc-composer gc-composer-disabled"><p className="gc-hint">选择群聊后即可发送消息。</p></div>}
    </section>

    <aside className={cn("gc-settings", settingsOpen && "is-open")} aria-label="群聊设置">
      <div className="gc-settings-head">
        <h2>群聊设置</h2>
        <Button size="icon" variant="ghost" className="gc-icon-button" aria-label="关闭群聊设置"
          onClick={() => setSettingsOpen(false)}><X size={16} /></Button>
      </div>
      {group ? <>
        <div className="gc-tabs" role="tablist" aria-label="群聊设置分类">
          {([["members", "成员"], ["strategy", "策略"], ["outputs", "输出绑定"]] as const).map(([value, label]) =>
            <button type="button" key={value} role="tab" aria-selected={tab === value}
              className="gc-tab" onClick={() => setTab(value)}>
              {label}
              {value === "outputs" && group.outputs.length > 0 && <span>{group.outputs.length}</span>}
            </button>)}
        </div>
        <div className="gc-tab-scroll" role="tabpanel">
          {tab === "members" && <MembersTab key={group.group_id} api={api} group={group} accounts={accounts}
            notify={notify} reload={reload} />}
          {tab === "strategy" && <StrategyTab key={group.group_id} api={api} group={group} notify={notify} reload={reload}
            onDeleted={() => { setGroup(undefined); setSelectedId(undefined); void refreshGroups(); }} />}
          {tab === "outputs" && <OutputsTab key={group.group_id} api={api} group={group} notify={notify} reload={reload} />}
        </div>
      </> : <div className="gc-settings-empty">{groupLoading ? <Busy>正在读取设置</Busy> : <p className="gc-hint">
        选择群聊后查看成员、策略与输出绑定。
      </p>}</div>}
    </aside>
    {settingsOpen && <button type="button" className="gc-scrim gc-scrim-settings" aria-label="关闭群聊设置"
      onClick={() => setSettingsOpen(false)} />}

    <Dialog.Root open={createOpen} onOpenChange={(open) => { if (!creating) setCreateOpen(open); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="proxy-dialog-overlay" />
        <Dialog.Content className="panel proxy-dialog gc-dialog gc-create-dialog" aria-describedby={undefined}>
          <Dialog.Title>新建群聊</Dialog.Title>
          <form className="gc-create-form" onSubmit={(event) => void createGroup(event)}>
            <div className="gc-field">
              <label htmlFor="gc-create-name">群聊名称</label>
              <input id="gc-create-name" className="gc-input" autoFocus required value={createName}
                placeholder="例如 产品共创" onChange={(event) => setCreateName(event.target.value)} />
            </div>
            <div className="gc-field">
              <label htmlFor="gc-create-desc">说明</label>
              <textarea id="gc-create-desc" className="gc-input" rows={2} value={createDesc}
                placeholder="可选" onChange={(event) => setCreateDesc(event.target.value)} />
            </div>
            <div className="gc-field">
              <span className="gc-label">初始 Muse 机器人</span>
              <div className="gc-account-list">
                {(accounts.data ?? []).map((account, accountIndex) => <label key={account.id} className="gc-account-row">
                  <input type="checkbox" checked={createMemberIds.includes(account.id)}
                    onChange={() => toggleCreateMember(account.id)} />
                  <AccentAvatar name={accountName(account)} color={nextAccent(accountIndex)} size="sm" />
                  <span>{accountName(account)}</span>
                </label>)}
                {!accounts.data?.length && <p className="gc-hint">暂无 Muse 账号。</p>}
              </div>
            </div>
            <div className="gc-field-row">
              <label>发言模式
                <select className="gc-select" value={createMode}
                  onChange={(event) => setCreateMode(event.target.value as OrchestrationMode)}>
                  <option value="mention_or_all">提及或全员</option>
                  <option value="round_robin">多轮接力</option>
                  <option value="moderator">主持人</option>
                </select>
              </label>
              <label>回复策略
                <select className="gc-select" value={createStrategy}
                  onChange={(event) => setCreateStrategy(event.target.value as ReplyStrategy)}>
                  <option value="sequential">顺序接力</option>
                  <option value="parallel">并行回复</option>
                </select>
              </label>
            </div>
            {createError && <p className="field-error" role="alert">{createError}</p>}
            <div className="proxy-dialog-actions">
              <Button type="button" variant="ghost" disabled={creating}
                onClick={() => setCreateOpen(false)}>取消</Button>
              <Button type="submit" className="action-button" disabled={creating || !createName.trim()}>
                {creating ? <LoaderCircle className="gc-spin" size={15} /> : <Plus size={15} />}创建群聊
              </Button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  </div>;
}
