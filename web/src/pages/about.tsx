import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArchiveRestore, ArrowRight, CircleAlert, CircleCheck, Code2, Copy, DatabaseBackup, Download,
  ExternalLink, FlaskConical, Github, History, LoaderCircle, Plus, RefreshCw, Rocket, Server,
  Settings, ShieldCheck, Terminal, Trash2,
} from "lucide-react";
import { AlertDialog, RadioGroup } from "radix-ui";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { useEventSource } from "@/hooks/use-event-source";
import { copyText } from "@/components/console/copy";
import { Badge, Busy, Mark, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { Button, ButtonLink } from "@/components/motion/button/base";
import { useResource, type Resource } from "@/hooks/use-resource";
import { errorText, health, type ConsoleApi } from "@/lib/api";
import { channelLabel } from "@/lib/channels";
import type {
  AboutInfo, BackupInfo, DeployMode, ImChannel, UpdateChannel, UpdateCheckResult, UpdateJobStatus, UpdateStrategy,
} from "@/lib/contracts";
import { fileSize, stampLabel, versionLabel } from "@/lib/presentation";
import "@/styles/about.css";

type UpdateState = Pick<Resource<UpdateCheckResult>, "data" | "loading" | "error">;
const UPDATE_EVENT_TYPES = ["update", "update_status", "job"] as const;

const deployLabels: Record<DeployMode, string> = {
  docker: "Docker Compose", git_source: "Git 源码", pip: "Python 包",
};
const deployCommands: Record<DeployMode, string> = {
  docker: "docker compose pull && docker compose up -d",
  git_source: "git pull origin main && uv sync && cd web && npm ci && npm run build",
  pip: "pip install -U muse-connect",
};
const strategyReadyLabel: Record<UpdateStrategy, string> = {
  webhook: "在线更新已就绪",
  git_self: "一键更新已就绪",
  pip_self: "一键更新已就绪",
  docker_self: "一键更新已就绪",
  manual: "在线更新未配置",
};
function updateStepsFor(strategy: UpdateStrategy): ReadonlyArray<{ state: UpdateJobStatus["state"]; label: string }> {
  return [
    { state: "preflight", label: "预检环境" },
    { state: "backing_up", label: "自动备份" },
    { state: "triggering", label: strategy === "webhook" ? "触发更新" : "下载并安装" },
    { state: "waiting_restart", label: "等待服务重启" },
  ];
}
const updateChannels: ReadonlyArray<{ value: UpdateChannel; label: string; icon: typeof CircleCheck }> = [
  { value: "stable", label: "正式版", icon: CircleCheck },
  { value: "prerelease", label: "预览版", icon: FlaskConical },
];
const channelName = (value: UpdateChannel) => (value === "prerelease" ? "预览版" : "正式版");
const stateOrder: ReadonlyArray<UpdateJobStatus["state"]> = [
  "idle", "preflight", "backing_up", "triggering", "waiting_restart", "completed",
];

function jobFromPayload(value: unknown): UpdateJobStatus | undefined {
  if (!value || typeof value !== "object") return undefined;
  if ("state" in value) return value as UpdateJobStatus;
  const envelope = value as { job?: UpdateJobStatus; status?: UpdateJobStatus };
  return envelope.job ?? envelope.status;
}

function stepTone(job: UpdateJobStatus | undefined, state: UpdateJobStatus["state"]) {
  if (!job) return "pending";
  if (job.state === "completed") return "done";
  if (job.state === "failed") return "pending";
  const current = stateOrder.indexOf(job.state);
  const index = stateOrder.indexOf(state);
  if (current < 0 || index < 0) return "pending";
  return index < current ? "done" : index === current ? "active" : "pending";
}

function uptimeLabel(seconds: number) {
  if (seconds < 60) return `${Math.floor(seconds)} 秒`;
  const parts = [
    [Math.floor(seconds / 86_400), "天"], [Math.floor(seconds / 3600) % 24, "小时"], [Math.floor(seconds / 60) % 60, "分钟"],
  ] as const;
  return parts.filter(([count]) => count > 0).map(([count, unit]) => `${count} ${unit}`).join(" ");
}

function ChannelBadges({ enabled, connected }: { enabled: ImChannel[]; connected: ImChannel[] }) {
  const online = new Set(connected);
  const list = enabled.length ? enabled : connected;
  return list.length ? <div className="about-channel-badges">
    {list.map((channel) => {
      const live = online.has(channel);
      return <Badge tone={live ? "success" : "neutral"} key={channel}>
        {channelLabel(channel)}{live ? "" : " 离线"}
      </Badge>;
    })}
  </div> : <span className="data-subtle">无</span>;
}

function AboutHero({ about, channel, onChannel, checking, canUpdate, strategy, onCheck }: {
  about: AboutInfo; channel: UpdateChannel; onChannel: (channel: UpdateChannel) => void;
  checking: boolean; canUpdate: boolean; strategy: UpdateStrategy; onCheck: () => void;
}) {
  const CheckIcon = checking ? LoaderCircle : RefreshCw;
  const deploy = about.deploy_mode ?? "docker";
  return <section className="about-hero" aria-labelledby="about-product-title">
    <div className="about-hero-identity">
      <Mark className="about-mark" />
      <div>
        <div className="about-product">
          <h2 id="about-product-title">{about.name}</h2><span className="about-version technical">{versionLabel(about.version)}</span>
        </div>
        <p>{about.description}</p>
        <div className="about-hero-meta">
          <span className="about-deploy" data-ready="true">部署方式 {deployLabels[deploy]}</span>
          <span className="about-webhook-state" data-ready={canUpdate}>
            <ShieldCheck size={12} aria-hidden="true" />{canUpdate ? strategyReadyLabel[strategy] : "在线更新未配置"}
          </span>
          <div className="about-channel-control">
            <span className="about-channel-label" id="about-channel-label">更新通道</span>
            <RadioGroup.Root className="about-channel-switch" aria-labelledby="about-channel-label"
              value={channel} onValueChange={(next) => {
                if (next === "stable" || next === "prerelease") onChannel(next);
              }}>
              {updateChannels.map(({ value, label, icon: Icon }) => (
                <RadioGroup.Item key={value} value={value} className="about-channel-option" data-channel={value}>
                  <Icon size={13} aria-hidden="true" />
                  <span>{label}</span>
                </RadioGroup.Item>
              ))}
            </RadioGroup.Root>
          </div>
        </div>
      </div>
    </div>
    <div className="about-hero-actions">
      <Button size="sm" className="action-button about-check" disabled={checking} aria-busy={checking} onClick={onCheck}>
        <CheckIcon size={15} className={checking ? "gc-spin" : ""} aria-hidden="true" />检查更新
      </Button>
      <ButtonLink href={about.repo_url} target="_blank" rel="noreferrer" variant="outline" size="sm" className="action-button about-external">
        <Github size={15} aria-hidden="true" />GitHub 仓库
      </ButtonLink>
      <ButtonLink href={about.releases_url} target="_blank" rel="noreferrer" variant="outline" size="sm" className="action-button about-external">
        <History size={15} aria-hidden="true" />Releases 历史
      </ButtonLink>
    </div>
  </section>;
}

function JobProgress({ job, strategy }: { job: UpdateJobStatus; strategy: UpdateStrategy }) {
  const steps = updateStepsFor(strategy);
  return <div className="about-progress" aria-label="更新进度">
    {steps.map((step) => <div className="about-step" key={step.state}
      data-state={step.state === job.state ? "active" : stepTone(job, step.state)}>
      <span className="about-step-dot" aria-hidden="true">
        {stepTone(job, step.state) === "done" ? <CircleCheck size={10} /> : null}
      </span>
      <span>{step.label}</span>
    </div>)}
    {job.message && !job.error && <p className="about-job-message"><Terminal size={13} aria-hidden="true" />{job.message}</p>}
    {job.error && <p className="about-job-message" data-error="true"><CircleAlert size={13} aria-hidden="true" />{job.error}</p>}
    {!!job.logs?.length && <ol className="about-job-logs" aria-label="更新日志">
      {job.logs.map((line, index) => <li key={`${index}-${line}`}>{line}</li>)}
    </ol>}
  </div>;
}

function UpdateCenter({ api, about, result, error, checking, channel, notify, onCheck, go, backups }: {
  api: ConsoleApi; about?: AboutInfo; result?: UpdateCheckResult; error?: string; checking: boolean;
  channel: UpdateChannel; notify: Notify; onCheck: () => void; go?: (page: "settings") => void;
  backups: Resource<BackupInfo[]>;
}) {
  const [job, setJob] = useState<UpdateJobStatus>();
  const [applying, setApplying] = useState(false);
  const [autoBackup, setAutoBackup] = useState(true);
  const [serviceMessage, setServiceMessage] = useState("");
  const handled = useRef("");
  const jobRef = useRef<UpdateJobStatus | undefined>(undefined);
  const initial = useResource(api.getUpdateStatus);
  const deploy = result?.deploy_mode ?? about?.deploy_mode ?? "docker";
  const configured = result?.webhook_configured ?? about?.webhook_configured ?? false;
  const strategy: UpdateStrategy = result?.update_strategy ?? about?.update_strategy ?? (configured ? "webhook" : "manual");
  const canUpdate = result?.can_update ?? about?.can_update ?? (strategy !== "manual");
  const command = result?.upgrade_command || deployCommands[deploy];
  const currentVersion = result?.current_version ?? about?.version ?? "";
  const target = job?.target_version ?? result?.latest_version ?? null;

  useEffect(() => {
    jobRef.current = job;
  }, [job]);

  useEffect(() => {
    if (initial.data) setJob(initial.data);
  }, [initial.data]);

  const accept = (raw: string) => {
    let value: unknown;
    try {
      value = JSON.parse(raw);
    } catch {
      return;
    }
    const next = jobFromPayload(value);
    if (next?.state) setJob(next);
  };
  useEventSource(applying ? api.updateEventsUrl() : null, {
    events: UPDATE_EVENT_TYPES,
    onMessage: (message) => {
      if (typeof message.data === "string") accept(message.data);
    },
  });

  useEffect(() => {
    if (!applying) return;
    let cancelled = false;
    const read = () => {
      void api.getUpdateStatus().then((next) => { if (!cancelled) setJob(next); }, () => undefined);
    };
    read();
    const timer = window.setInterval(read, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [api, applying]);

  useEffect(() => {
    if (!applying || !job) return;
    if (job.state === "completed" && handled.current !== "completed") {
      handled.current = "completed";
      setApplying(false);
      notify({ title: "在线更新完成", description: job.target_version ? versionLabel(job.target_version) : undefined, status: "success" });
      void backups.refresh();
    }
    if (job.state === "failed" && handled.current !== `failed:${job.error ?? job.message}`) {
      handled.current = `failed:${job.error ?? job.message}`;
      setApplying(false);
      notify({ title: "在线更新失败", description: job.error ?? job.message, status: "error" });
    }
  }, [job, notify, backups.refresh, applying]);

  useEffect(() => {
    if (job?.state !== "waiting_restart") return;
    let cancelled = false;
    let attempts = 0;
    let sawDown = false;
    let downRecoveries = 0;
    let timer: number | undefined;
    const prevNorm = currentVersion.replace(/^v/i, "");
    const targetNorm = target?.replace(/^v/i, "") ?? "";
    const tick = async () => {
      attempts += 1;
      try {
        const info = await health();
        if (cancelled) return;
        const liveNorm = info.version.replace(/^v/i, "");
        const reachedTarget = Boolean(targetNorm) && liveNorm === targetNorm;
        const versionChanged = Boolean(prevNorm) && liveNorm !== prevNorm;
        if (reachedTarget || versionChanged) {
          setServiceMessage(`已更新至 ${versionLabel(info.version)}，正在重新加载控制台。`);
          notify({
            title: "更新完成",
            description: `当前版本 ${versionLabel(info.version)}`,
            status: "success",
          });
          window.setTimeout(() => { if (!cancelled) location.reload(); }, 1200);
          return;
        }
        if (sawDown) {
          downRecoveries += 1;
          if (downRecoveries >= 2) {
            setServiceMessage(`服务已恢复，当前版本 ${versionLabel(info.version)}，正在重新加载。`);
            notify({
              title: "服务已恢复",
              description: `当前版本 ${versionLabel(info.version)}`,
              status: "success",
            });
            window.setTimeout(() => { if (!cancelled) location.reload(); }, 1200);
            return;
          }
        }
      } catch {
        sawDown = true;
        if (!cancelled) setServiceMessage("服务正在重启，等待恢复连接。");
      }
      if (attempts >= 90) {
        setServiceMessage("等待服务重启超时，请稍后手动刷新。");
        return;
      }
      timer = window.setTimeout(tick, 1800);
    };
    timer = window.setTimeout(tick, 1500);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [job?.state, target, currentVersion, notify]);

  async function apply() {
    if (applying || job && !["idle", "completed", "failed"].includes(job.state)) return;
    setApplying(true);
    setServiceMessage("");
    handled.current = "";
    try {
      const next = await api.applyUpdate({
        target_version: result?.latest_version ?? undefined,
        create_backup: autoBackup,
        channel,
      });
      if (next) setJob(next);
      if (next?.state === "failed") {
        const key = `failed:${next.error ?? next.message}`;
        setApplying(false);
        if (handled.current !== key) {
          handled.current = key;
          notify({ title: "在线更新失败", description: next.error ?? next.message, status: "error" });
        }
      } else if (next?.state === "waiting_restart") {
        void backups.refresh();
        notify({
          title: strategy === "webhook" ? "在线更新已触发" : "更新安装完成",
          description: "正在等待服务重启并加载新版本。",
          status: "info",
        });
      }
    } catch (failure) {
      if (jobRef.current?.state === "waiting_restart") {
        return;
      }
      setApplying(false);
      notify({ title: errorText(failure, "启动在线更新失败。"), status: "error" });
    }
  }

  if (error) return <section className="about-update-warning" role="alert" aria-labelledby="about-update-error-title">
    <CircleAlert size={19} aria-hidden="true" />
    <div><h2 id="about-update-error-title">检查更新失败</h2><p>{error}</p></div>
    <Button variant="ghost" size="sm" className="action-button" disabled={checking} onClick={onCheck}>
      <RefreshCw size={15} className={checking ? "gc-spin" : ""} aria-hidden="true" />重试
    </Button>
  </section>;

  if (!result) return checking ? <div className="panel about-update-loading"><Busy>正在检查更新</Busy></div>
    : <section className="panel about-current-card" role="status">
      <span className="icon-tile"><History size={18} aria-hidden="true" /></span>
      <Badge tone="neutral">尚未检查</Badge>
      <Badge tone={channel === "prerelease" ? "warning" : "neutral"}>{channelName(channel)}</Badge>
      <p>检查此通道的最新版本。</p>
      <Button size="sm" variant="outline" className="action-button" onClick={onCheck}>检查更新</Button>
    </section>;

  const jobRunning = applying || !!job && !["idle", "completed", "failed"].includes(job.state);
  if (!result.has_update && !jobRunning) {
    return <section className="panel about-current-card" role="status">
      <span className="icon-tile"><CircleCheck size={19} aria-hidden="true" /></span>
      <Badge tone="success">已是最新版本</Badge>
      <Badge tone={channel === "prerelease" ? "warning" : "neutral"}>{channelName(channel)}</Badge>
      <p>上次检查 <time dateTime={result.checked_at}>{stampLabel(result.checked_at)}</time></p>
    </section>;
  }

  return <div className="about-update-stack">
    <section className="panel about-upgrade-card" aria-labelledby="about-upgrade-title">
      <header className="about-upgrade-head">
        <div>
          <div className="about-upgrade-versions">
            {result.has_update && <Badge tone="success">有新版本</Badge>}
            <Badge tone={channel === "prerelease" ? "warning" : "neutral"}>{channelName(channel)}</Badge>
            <span className="technical">{versionLabel(result.current_version)}</span>
            {result.latest_version && <>
              <ArrowRight size={14} aria-label="升级至" />
              <strong className="technical">{versionLabel(result.latest_version)}</strong>
            </>}
          </div>
          <h2 id="about-upgrade-title">{result.release_name || (result.has_update ? "新版本已发布" : "版本状态")}</h2>
          {result.published_at && <p className="about-upgrade-date">发布于 <time dateTime={result.published_at}>{stampLabel(result.published_at)}</time></p>}
        </div>
        {result.release_url && <ButtonLink href={result.release_url} target="_blank" rel="noreferrer" variant="outline"
          size="sm" className="action-button"><ExternalLink size={14} aria-hidden="true" />查看 Release</ButtonLink>}
      </header>
      <div className="about-upgrade-section">
        {canUpdate ? <>
          <div className="about-apply">
            <label>
              <input type="checkbox" checked={autoBackup} disabled={jobRunning}
                onChange={(event) => setAutoBackup(event.target.checked)} />
              更新前自动备份数据
            </label>
            <Button className="action-button" disabled={jobRunning || !result.has_update}
              onClick={() => void apply()}>
              {jobRunning ? <LoaderCircle className="gc-spin" size={15} /> : <Rocket size={15} />}
              {jobRunning ? "正在更新" : autoBackup ? "备份并立即更新" : "立即更新"}
            </Button>
          </div>
          {(jobRunning || job?.state === "failed") && job && <JobProgress job={job} strategy={strategy} />}
          {serviceMessage && <p className="about-job-message" role="status">
            <LoaderCircle className="gc-spin" size={13} aria-hidden="true" />{serviceMessage}
          </p>}
        </> : <>
          <p className="about-apply-note">
            <CircleAlert size={14} aria-hidden="true" />
            {deploy === "docker"
              ? "当前容器镜像未启用在线更新。拉取新版镜像或叠加 docker-compose.updater.yml 后即可直接点击更新。"
              : "当前运行环境目录只读，请使用下方升级命令完成更新。"}
          </p>
          <div className="about-apply">
            {deploy === "docker" && <Button variant="outline" className="action-button" disabled={!go}
              onClick={() => go?.("settings")}><Settings size={15} />前往系统设置</Button>}
          </div>
        </>}
      </div>
      {result.release_notes && <div className="about-upgrade-section">
        <h3><History size={14} aria-hidden="true" />更新说明</h3>
        <div className="markdown about-release-body">
          <Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={["img"]} components={{
            a: ({ node: _, ...props }) => <a {...props} target="_blank" rel="noreferrer" />,
            table: ({ node: _, ...props }) => <div className="markdown-table" tabIndex={0}><table {...props} /></div>,
          }}>{result.release_notes}</Markdown>
        </div>
      </div>}
      {!!result.assets?.length && <div className="about-upgrade-section">
        <h3><ArchiveRestore size={14} aria-hidden="true" />发布文件</h3>
        <div className="about-assets">
          {result.assets.map((asset) => <div className="about-asset" key={asset.name}>
            <Download size={13} aria-hidden="true" />
            <span title={asset.name}>{asset.name}</span>
            <small>{fileSize(asset.size)}</small>
            <a href={asset.download_url} target="_blank" rel="noreferrer">下载</a>
          </div>)}
        </div>
      </div>}
      <div className="about-upgrade-section">
        <h3><Terminal size={14} aria-hidden="true" />升级命令</h3>
        <div className="about-command">
          <code>{command}</code>
          <Button variant="outline" size="sm" className="action-button" aria-label="复制升级命令"
            onClick={() => void copyText(command, "已复制升级命令", notify)}>
            <Copy size={13} aria-hidden="true" />复制
          </Button>
        </div>
      </div>
    </section>
  </div>;
}

function BackupPanel({ api, notify, backups }: {
  api: ConsoleApi; notify: Notify; backups: Resource<BackupInfo[]>;
}) {
  const [note, setNote] = useState("");
  const [includeSecrets, setIncludeSecrets] = useState(true);
  const [busy, setBusy] = useState("");
  const [removing, setRemoving] = useState<BackupInfo>();
  const [restoring, setRestoring] = useState<BackupInfo>();
  const [restoreResult, setRestoreResult] = useState<{
    filename: string; preBackupId: string | null; restoredFiles: number;
  }>();
  const list = backups.data ?? [];

  async function create() {
    setBusy("create");
    try {
      const created = await api.createBackup(note.trim(), includeSecrets);
      setNote("");
      await backups.refresh();
      notify({ title: "备份已创建", description: created.filename, status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "创建备份失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function download(backup: BackupInfo) {
    setBusy(backup.backup_id);
    try {
      await api.downloadBackup(backup.backup_id, backup.filename);
    } catch (error) {
      notify({ title: errorText(error, "下载备份失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function restore(backup: BackupInfo) {
    setBusy(backup.backup_id);
    try {
      const result = await api.restoreBackup(backup.backup_id);
      setRestoring(undefined);
      setRestoreResult({
        filename: backup.filename,
        preBackupId: result.pre_backup_id,
        restoredFiles: result.restored_files,
      });
      await backups.refresh();
      notify({
        title: "备份已恢复",
        description: result.pre_backup_id ? `恢复前快照 ${result.pre_backup_id}` : backup.filename,
        status: "success",
      });
    } catch (error) {
      notify({ title: errorText(error, "恢复备份失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  async function remove(backup: BackupInfo) {
    setBusy(backup.backup_id);
    try {
      await api.deleteBackup(backup.backup_id);
      setRemoving(undefined);
      await backups.refresh();
      notify({ title: "备份已删除", description: backup.filename, status: "success" });
    } catch (error) {
      notify({ title: errorText(error, "删除备份失败。"), status: "error" });
    } finally {
      setBusy("");
    }
  }

  return <section className="panel about-backup-panel" aria-labelledby="about-backup-title">
    <header className="about-backup-head">
      <div><DatabaseBackup size={17} aria-hidden="true" /><h2 id="about-backup-title">数据备份</h2></div>
      <Button size="sm" variant="outline" className="action-button" disabled={busy === "create"}
        onClick={() => void create()}>
        {busy === "create" ? <LoaderCircle className="gc-spin" size={14} /> : <Plus size={14} />}立即创建备份
      </Button>
    </header>
    <div className="about-backup-create">
      <input value={note} placeholder="备份备注（可选）" aria-label="备份备注"
        onChange={(event) => setNote(event.target.value)} />
      <label className="about-backup-secret">
        <input type="checkbox" checked={includeSecrets} disabled={busy === "create"}
          onChange={(event) => setIncludeSecrets(event.target.checked)} />
        包含凭证
      </label>
    </div>
    {restoreResult && <p className="about-backup-status" role="status">
      已从 {restoreResult.filename} 恢复 {restoreResult.restoredFiles} 个文件
      {restoreResult.preBackupId ? `，恢复前快照 ${restoreResult.preBackupId}` : ""}。请重启 MuseConnect 使其生效。
    </p>}
    {!!backups.error && <div className="about-upgrade-section">
      <Trouble retry={() => void backups.refresh()}>{errorText(backups.error, "读取备份列表失败。")}</Trouble>
    </div>}
    {backups.loading && !backups.data && <Busy>正在读取备份</Busy>}
    {!backups.loading && !backups.error && !list.length && <p className="about-backup-empty">还没有备份。</p>}
    <div className="about-backup-list">
      {list.map((backup) => <div className="about-backup-row" key={backup.backup_id}>
        <div className="about-backup-identity">
          <strong>{backup.filename}</strong>
          <span>
            {versionLabel(backup.version)} / {fileSize(backup.size_bytes)} / {stampLabel(backup.created_at)}
            {backup.include_secrets === false && <Badge tone="neutral">脱敏</Badge>}
          </span>
          {backup.note && <span>{backup.note}</span>}
        </div>
        <div className="about-backup-actions">
          <Button size="icon" variant="ghost" className="gc-icon-button" aria-label={`恢复 ${backup.filename}`}
            title="恢复备份" disabled={busy === backup.backup_id} onClick={() => setRestoring(backup)}>
            <ArchiveRestore size={14} />
          </Button>
          <Button size="icon" variant="ghost" className="gc-icon-button" aria-label={`下载 ${backup.filename}`}
            title="下载备份" disabled={busy === backup.backup_id} onClick={() => void download(backup)}>
            {busy === backup.backup_id ? <LoaderCircle className="gc-spin" size={14} /> : <Download size={14} />}
          </Button>
          <Button size="icon" variant="ghost" className="gc-icon-button" aria-label={`删除 ${backup.filename}`}
            title="删除备份" disabled={busy === backup.backup_id} onClick={() => setRemoving(backup)}>
            <Trash2 size={14} />
          </Button>
        </div>
      </div>)}
    </div>
    <AlertDialog.Root open={!!removing} onOpenChange={(open) => { if (!open) setRemoving(undefined); }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="proxy-dialog-overlay" />
        <AlertDialog.Content className="panel proxy-dialog">
          <AlertDialog.Title>删除备份？</AlertDialog.Title>
          <AlertDialog.Description>{removing?.filename} 删除后无法恢复。</AlertDialog.Description>
          <div className="proxy-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <Button disabled={!!busy} onClick={() => { if (removing) void remove(removing); }}>删除</Button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
    <AlertDialog.Root open={!!restoring} onOpenChange={(open) => { if (!open) setRestoring(undefined); }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="proxy-dialog-overlay" />
        <AlertDialog.Content className="panel proxy-dialog">
          <AlertDialog.Title>恢复备份？</AlertDialog.Title>
          <AlertDialog.Description>
            {restoring?.filename} 将覆盖当前数据库与账号文件，恢复前会自动创建快照。
          </AlertDialog.Description>
          <div className="proxy-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <Button disabled={!!busy} onClick={() => { if (restoring) void restore(restoring); }}>恢复</Button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  </section>;
}

function Runtime({ about }: { about: AboutInfo }) {
  return <section className="panel about-panel about-runtime" aria-labelledby="about-runtime-title">
    <div className="section-heading"><Server size={19} aria-hidden="true" /><h2 id="about-runtime-title">运行环境</h2></div>
    <dl className="about-runtime-grid">
      <div><dt>Python 版本</dt><dd className="technical">{about.python_version || "未报告"}</dd></div>
      <div><dt>muse-cli 版本</dt><dd className="technical">{about.muse_cli_version || "未报告"}</dd></div>
      <div><dt>FFmpeg</dt><dd><Badge tone={about.ffmpeg_available ? "success" : "neutral"}>{about.ffmpeg_available ? "就绪" : "未安装"}</Badge></dd></div>
      <div><dt>运行模式</dt><dd><Badge tone={about.mock_mode ? "warning" : "success"}>{about.mock_mode ? "Mock 模拟" : "真实网关"}</Badge></dd></div>
      <div><dt>运行时长</dt><dd title={`启动于 ${stampLabel(about.started_at)}`}>{uptimeLabel(about.uptime_seconds)}</dd></div>
    </dl>
    <dl className="about-channel-summary" aria-label="IM 渠道状态">
      <div><dt>IM 渠道</dt><dd><ChannelBadges enabled={about.enabled_channels} connected={about.connected_channels} /></dd></div>
    </dl>
  </section>;
}

function Credits({ license }: { license: string }) {
  return <section className="panel about-panel about-credits" aria-labelledby="about-credits-title">
    <div className="section-heading"><Code2 size={19} aria-hidden="true" /><h2 id="about-credits-title">开源与致谢</h2></div>
    <p className="about-license"><a href="https://github.com/znc15/MuseConnect/blob/main/LICENSE" target="_blank" rel="noreferrer">{license} License</a>
      <span>Copyright (c) 2026 znc15</span></p>
    <ul>
      <li><a href="https://github.com/nikships/muse-cli" target="_blank" rel="noreferrer">muse-cli</a><span>Muse 网关协议</span></li>
      <li><a href="https://github.com/ana52070/museai-acp" target="_blank" rel="noreferrer">museai-acp</a><span>ACP 架构参考</span></li>
      <li><span><a href="https://beui.dev/" target="_blank" rel="noreferrer">beUI</a> / <a href="https://ui.shadcn.com/" target="_blank" rel="noreferrer">shadcn/ui</a></span><span>控制台组件</span></li>
      <li><a href="https://linux.do/" target="_blank" rel="noreferrer">LinuxDO</a><span>社区支持</span></li>
    </ul>
  </section>;
}

export function AboutPage({ api, notify, update, onCheck, go }: {
  api: ConsoleApi; notify: Notify; update: UpdateState; onCheck: () => void; go?: (page: "settings") => void;
}) {
  const about = useResource(api.getAbout);
  const backups = useResource(api.listBackups);
  const [channel, setChannel] = useState<UpdateChannel>(update.data?.channel ?? "stable");
  const [localResults, setLocalResults] = useState<Partial<Record<UpdateChannel, UpdateCheckResult>>>({});
  const [localError, setLocalError] = useState("");
  const [localChecking, setLocalChecking] = useState(false);
  const channelTouched = useRef(false);

  useEffect(() => {
    const saved = update.data?.channel ?? about.data?.update_channel;
    if (saved && !channelTouched.current) setChannel(saved);
  }, [update.data?.channel, about.data?.update_channel]);

  const defaultChannel = update.data?.channel ?? about.data?.update_channel ?? "stable";
  const matchesDefault = channel === defaultChannel;
  const localResult = localResults[channel];
  const result = matchesDefault ? update.data : localResult;
  const checking = matchesDefault ? update.loading : localChecking;
  const failure = matchesDefault
    ? update.error ? errorText(update.error, "检查更新失败，请重试。") : update.data?.error ?? undefined
    : localError || localResult?.error || undefined;

  const checkChannel = useCallback(async (targetChannel: UpdateChannel, force = true) => {
    if (targetChannel === defaultChannel) {
      onCheck();
      return;
    }
    setLocalChecking(true);
    setLocalError("");
    try {
      const checked = await api.checkUpdate(force, undefined, targetChannel);
      setLocalResults((prev) => ({ ...prev, [targetChannel]: checked }));
    } catch (error) {
      setLocalError(errorText(error, "检查更新失败，请重试。"));
    } finally {
      setLocalChecking(false);
    }
  }, [api, defaultChannel, onCheck]);

  function handleChannelChange(next: UpdateChannel) {
    channelTouched.current = true;
    setChannel(next);
    setLocalError("");
    if (next !== defaultChannel && !localResults[next]) {
      void checkChannel(next, false);
    }
  }

  const configured = result?.webhook_configured ?? about.data?.webhook_configured ?? false;
  const strategy: UpdateStrategy = result?.update_strategy ?? about.data?.update_strategy ?? (configured ? "webhook" : "manual");
  const canUpdate = result?.can_update ?? about.data?.can_update ?? (strategy !== "manual");

  return <div className="page about-page">
    <PageHeading title="关于与更新" />
    <div className="about-sections">
      {!!about.error && <Trouble retry={() => void about.refresh()}>{errorText(about.error, "读取运行环境失败。")}</Trouble>}
      {about.data && <AboutHero about={about.data} channel={channel}
        onChannel={handleChannelChange} checking={checking}
        canUpdate={canUpdate} strategy={strategy} onCheck={() => void checkChannel(channel, true)} />}
      {!about.data && about.loading && <Busy>正在读取运行环境</Busy>}
      <UpdateCenter api={api} about={about.data} result={result} error={failure} checking={checking}
        channel={channel} notify={notify} onCheck={() => void checkChannel(channel, true)} go={go} backups={backups} />
      <BackupPanel api={api} notify={notify} backups={backups} />
      {about.data && <div className="about-detail-grid">
        <Runtime about={about.data} /><Credits license={about.data.license} />
      </div>}
    </div>
  </div>;
}
