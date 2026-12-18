import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  ArrowUpRight, AudioLines, CircleCheck, Copy, FolderCog, KeyRound, LoaderCircle, Mic, Monitor,
  Network, Plug, RadioTower, RefreshCw, RotateCcw, Save, ScrollText, Server, SquareTerminal,
  Timer, Undo2, Volume2, Waypoints,
} from "lucide-react";
import { AlertDialog, Dialog } from "radix-ui";
import { copyText } from "@/components/console/copy";
import { Badge, Busy, Trouble, type Notify } from "@/components/console/primitives";
import { ConsoleSelect } from "@/components/console/select";
import { Button } from "@/components/motion/button/base";
import { Input } from "@/components/motion/input";
import { useResource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import { channelState, imChannels, imPlatforms, isImChannel } from "@/lib/channels";
import type { ChannelStatus, ImChannel, SettingsUpdateResponse, SettingsView, TtsProvider } from "@/lib/contracts";
import { fileSize } from "@/lib/presentation";
import {
  accessFields, apiSettingsFields, enabledField, formatNumberInput, isSettingFieldVisible,
  isSettingsSection, numberFieldBounds, readSection, settingField, settingsFields, settingsPatch,
  settingsSectionLabel, ttsFieldsFor, ttsPreviewVoice, ttsProviderLabels,
  type SettingChange, type SettingField, type SettingIssue, type SettingValue, type SettingsEdits,
  type SettingsSection,
} from "@/lib/settings-fields";

type NavId = "im" | "voice" | "muse" | "browser" | "api" | "acp" | "media" | "system";
type Operation = "save" | "reset";

const navGroups: ReadonlyArray<{
  id: string;
  title: string;
  items: ReadonlyArray<{ id: NavId; label: string; icon: typeof Mic; sections: readonly SettingsSection[] }>;
}> = [
  {
    id: "channels",
    title: "接入与语音",
    items: [
      { id: "im", label: "IM 平台", icon: Waypoints, sections: imChannels },
      { id: "voice", label: "语音与多模态", icon: AudioLines, sections: ["voice"] },
    ],
  },
  {
    id: "core",
    title: "核心与接口",
    items: [
      { id: "muse", label: "Muse 行为", icon: Timer, sections: ["muse"] },
      { id: "browser", label: "网页登录", icon: Monitor, sections: ["browser"] },
      { id: "api", label: "API 兼容", icon: Plug, sections: ["api"] },
      { id: "acp", label: "ACP 接入", icon: SquareTerminal, sections: ["acp"] },
    ],
  },
  {
    id: "ops",
    title: "运维与存储",
    items: [
      { id: "media", label: "媒体与存储", icon: FolderCog, sections: ["media"] },
      { id: "system", label: "日志与更新", icon: ScrollText, sections: ["logging", "update"] },
    ],
  },
];

const relatedPages = [
  { href: "/push", label: "主动推送" },
  { href: "/proxy", label: "网络代理" },
  { href: "/cookie", label: "账号管理" },
] as const;

const fieldClasses = { label: "settings-field-label", field: "settings-input-surface", input: "settings-input-text" };
const sttFields = settingsFields.voice.filter(({ key }) => key.startsWith("stt_"));
const apiGroups = [
  { id: "files", title: "文件上传", fields: apiSettingsFields.files },
  { id: "tools", title: "工具调用", fields: apiSettingsFields.tools },
  { id: "sessions", title: "会话与稳定性", fields: apiSettingsFields.sessions },
] as const;
const acpCoreFields = settingsFields.acp.filter(({ key }) => key !== "enabled" && !key.startsWith("remote_"));
const acpRemoteFields = settingsFields.acp.filter(({ key }) => key.startsWith("remote_"));
const updateCoreFields = settingsFields.update.filter(({ key }) => !key.startsWith("webhook_"));
const updateWebhookFields = settingsFields.update.filter(({ key }) => key.startsWith("webhook_"));
const defaultTtsTestText = "你好，这是 MuseConnect 语音合成测试。";

interface Editor {
  view: SettingsView;
  edits: SettingsEdits;
  busy: boolean;
  issue?: SettingIssue;
  change: (section: SettingsSection, field: SettingField, value?: SettingValue) => void;
}

const fieldId = (section: SettingsSection, key: string) => `settings-${section}-${key}`;
const sectionNames = (sections: string[]) => [...new Set(sections)].map(settingsSectionLabel).join("、");

function SecretField({ id, field, configured, mask, edit, busy, onChange, error, action }: {
  id: string; field: Extract<SettingField, { kind: "secret" }>; configured: boolean; mask: string; edit?: SettingValue;
  busy: boolean; onChange: (value?: SettingValue) => void; error?: string; action?: ReactNode;
}) {
  const [focused, setFocused] = useState(false);
  const clearing = configured && edit === "";
  const value = typeof edit === "string" ? edit : configured && !focused ? mask : "";
  const changeText = (text: string) => onChange(text.trim() && text !== mask ? text : undefined);
  const input = (
    <Input
      id={id}
      name={field.key}
      label={field.label}
      type="password"
      value={value}
      readOnly={busy}
      placeholder={configured && edit === undefined && focused ? mask : undefined}
      classNames={fieldClasses}
      autoComplete="new-password"
      autoCapitalize="off"
      spellCheck={false}
      error={error}
      aria-describedby={[configured ? `${id}-state` : "", field.hint ? `${id}-help` : "", error ? `${id}-error` : ""].filter(Boolean).join(" ") || undefined}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
      onChange={changeText}
      onPaste={field.multiple ? (event) => {
        const pasted = event.clipboardData.getData("text");
        if (busy || !/[\r\n]/.test(pasted)) return;
        event.preventDefault();
        const target = event.currentTarget;
        changeText(
          target.value.slice(0, target.selectionStart ?? 0) +
          pasted.trim().replace(/[\r\n]+/g, ",") +
          target.value.slice(target.selectionEnd ?? target.value.length),
        );
      } : undefined}
    />
  );
  return (
    <div className={field.wide ? "settings-secret settings-field-wide" : "settings-secret"}>
      {action ? <div className="settings-secret-entry">{input}{action}</div> : input}
      {configured && (
        <div className="settings-secret-state">
          <p id={`${id}-state`} aria-live="polite">
            <KeyRound size={12} aria-hidden="true" />
            {clearing ? "保存后清除" : edit ? "保存后替换" : "已配置"}
          </p>
          <Button
            variant="ghost"
            size="sm"
            className="settings-secret-clear"
            disabled={busy}
            aria-label={`${clearing ? "撤销清除" : "清除"} ${field.label}`}
            onClick={() => onChange(clearing ? undefined : "")}
          >
            {clearing ? "撤销清除" : "清除"}
          </Button>
        </div>
      )}
      {field.hint && <p className="settings-field-hint" id={`${id}-help`}>{field.hint}</p>}
    </div>
  );
}

function Field({ section, field, editor, secretAction, row }: {
  section: SettingsSection; field: SettingField; editor: Editor; secretAction?: ReactNode; row?: boolean;
}) {
  const { view, edits, busy, issue, change } = editor;
  const id = fieldId(section, field.key);
  const saved = readSection(view, section);
  const edit = edits[section]?.[field.key];
  const value = edit ?? (field.kind === "number" ? formatNumberInput(field, saved[field.key]) : saved[field.key]);
  const error = issue?.section === section && issue.key === field.key ? issue.message : undefined;
  const set = (next?: SettingValue) => change(section, field, next);
  if (!isSettingFieldVisible(field, saved, edits[section])) return null;
  if (field.kind === "secret") {
    return (
      <SecretField
        id={id}
        field={field}
        configured={saved[`has_${field.key}`] === true}
        edit={edit}
        mask={view.secret_mask}
        busy={busy}
        onChange={set}
        error={error}
        action={secretAction}
      />
    );
  }
  const describedBy = [field.hint ? `${id}-help` : "", error ? `${id}-error` : ""].filter(Boolean).join(" ") || undefined;
  if (field.kind === "switch") {
    return (
      <div className={row ? "settings-switch-row" : "settings-switch-inline"}>
        <Button
          id={id}
          name={field.key}
          variant="ghost"
          role="switch"
          aria-checked={value === true}
          aria-invalid={!!error || undefined}
          aria-describedby={describedBy}
          className="settings-switch"
          disabled={busy}
          onClick={() => set(value !== true)}
        >
          <span>{field.label}</span>
          <span className="settings-switch-track" aria-hidden="true"><span /></span>
        </Button>
        {field.hint && <p className="settings-field-hint" id={`${id}-help`}>{field.hint}</p>}
        {error && <span className="field-error" id={`${id}-error`} role="alert">{error}</span>}
      </div>
    );
  }

  const presets = field.kind === "text" ? field.presets : undefined;
  const wide = field.wide || Boolean(presets) || field.kind === "textarea";
  const numBounds = field.kind === "number" ? numberFieldBounds(field) : undefined;
  return (
    <div className={wide ? "settings-field settings-field-wide" : "settings-field"}>
      {field.kind === "select" ? (
        <>
          <ConsoleSelect
            id={id}
            name={field.key}
            label={field.label}
            value={String(value)}
            options={selectOptions(field.options, value)}
            disabled={busy}
            invalid={!!error}
            describedBy={describedBy}
            onChange={set}
          />
          {error && <span className="field-error" id={`${id}-error`} role="alert">{error}</span>}
        </>
      ) : field.kind === "textarea" ? (
        <>
          <label className="settings-field-label" htmlFor={id}>{field.label}</label>
          <textarea
            id={id}
            name={field.key}
            className="settings-input-surface settings-input-text"
            rows={3}
            value={String(value ?? "")}
            placeholder={field.placeholder}
            readOnly={busy}
            autoComplete="off"
            autoCapitalize="off"
            spellCheck={false}
            aria-invalid={!!error || undefined}
            aria-describedby={describedBy}
            onChange={(event) => set(event.target.value)}
          />
          {error && <span className="field-error" id={`${id}-error`} role="alert">{error}</span>}
        </>
      ) : (
        <Input
          id={id}
          name={field.key}
          label={field.label}
          value={String(value ?? "")}
          readOnly={busy}
          classNames={fieldClasses}
          autoComplete="off"
          autoCapitalize="off"
          spellCheck={false}
          error={error}
          aria-describedby={describedBy}
          onChange={set}
          {...(field.kind === "number" && numBounds
            ? {
                type: "number",
                min: numBounds.min,
                max: numBounds.max,
                step: numBounds.step,
                inputMode: field.integer && !field.unit ? ("numeric" as const) : ("decimal" as const),
              }
            : { placeholder: field.kind === "text" ? field.placeholder : undefined })}
        />
      )}
      {field.hint && <p className="settings-field-hint" id={`${id}-help`}>{field.hint}</p>}
      {presets && (
        <div className="settings-presets" role="group" aria-label={`${field.label}预设`}>
          {presets.map((preset) => (
            <Button
              key={preset}
              variant="outline"
              size="sm"
              className="settings-preset"
              aria-pressed={value === preset}
              disabled={busy}
              onClick={() => set(preset)}
            >
              {preset}
            </Button>
          ))}
        </div>
      )}
    </div>
  );
}

/** Keeps a stored or environment value visible when it is not one of the presets. */
function selectOptions(
  options: ReadonlyArray<readonly [string, string]>,
  value: unknown,
): ReadonlyArray<readonly [string, string]> {
  if (typeof value !== "string" || value === "" || options.some(([key]) => key === value)) {
    return options;
  }
  return [...options, [value, value]];
}

/** Splits switches into full-width toggle rows and inputs into an aligned 2-column grid. */
function FieldTracks({ section, editor, fields = settingsFields[section], columns }: {
  section: SettingsSection; editor: Editor; fields?: readonly SettingField[]; columns?: 2 | 3;
}) {
  const saved = readSection(editor.view, section);
  const visible = fields.filter((field) => isSettingFieldVisible(field, saved, editor.edits[section]));
  const switches = visible.filter((field) => field.kind === "switch");
  const inputs = visible.filter((field) => field.kind !== "switch");
  return (
    <>
      {switches.length > 0 && (
        <div className="settings-switch-list">
          {switches.map((field) => <Field key={field.key} section={section} field={field} editor={editor} row />)}
        </div>
      )}
      {inputs.length > 0 && (
        <div className={columns === 3 ? "settings-input-grid settings-input-grid-3" : "settings-input-grid"}>
          {inputs.map((field) => <Field key={field.key} section={section} field={field} editor={editor} />)}
        </div>
      )}
    </>
  );
}

function SettingsCard({ id, title, subtitle, icon: Icon, action, children }: {
  id: string; title: string; subtitle?: string; icon: typeof Mic; action?: ReactNode; children: ReactNode;
}) {
  return (
    <section className="panel settings-card" aria-labelledby={id}>
      <header className="settings-card-header">
        <div className="settings-card-title">
          <span className="icon-tile"><Icon size={17} aria-hidden="true" /></span>
          <div>
            <h2 id={id}>{title}</h2>
            {subtitle && <p>{subtitle}</p>}
          </div>
        </div>
        {action && <div className="settings-card-action">{action}</div>}
      </header>
      {children}
    </section>
  );
}

function EndpointAddress({ label, url, notify }: { label: string; url: string; notify: Notify }) {
  return (
    <div className="settings-endpoint">
      <div>
        <span className="settings-endpoint-label">{label}</span>
        <code className="technical">{url}</code>
      </div>
      <Button
        variant="outline"
        size="sm"
        className="action-button"
        aria-label={`复制 ${label}`}
        onClick={() => void copyText(url, `已复制 ${label}`, notify)}
      >
        <Copy size={14} aria-hidden="true" />复制
      </Button>
    </div>
  );
}

function ApiSettingsPanel({ editor, notify }: { editor: Editor; notify: Notify }) {
  const [showGenerated, setShowGenerated] = useState(false);
  const draft = editor.edits.api?.keys;
  const generated = showGenerated && typeof draft === "string" && draft;
  const keyEditor: Editor = {
    ...editor,
    change(section, field, value) {
      setShowGenerated(false);
      editor.change(section, field, value);
    },
  };

  function generate() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const key = "sk-muse-" + Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    editor.change("api", apiSettingsFields.keys, key);
    setShowGenerated(true);
  }

  return (
    <SettingsCard
      id="settings-api-title"
      title="API 兼容（2API）"
      subtitle="OpenAI / Anthropic 协议接口"
      icon={Plug}
      action={<Field section="api" field={apiSettingsFields.enabled} editor={editor} />}
    >
      <div className="settings-input-grid">
        <Field
          section="api"
          field={apiSettingsFields.keys}
          editor={keyEditor}
          secretAction={
            <Button variant="outline" size="sm" className="action-button" disabled={editor.busy} onClick={generate}>
              <KeyRound size={14} aria-hidden="true" />生成密钥
            </Button>
          }
        />
        {generated && (
          <div className="settings-generated-key settings-field-wide">
            <div>
              <p role="status">请立即复制，保存后将遮盖</p>
              <code className="technical">{generated}</code>
            </div>
            <Button
              variant="outline"
              size="sm"
              className="action-button"
              aria-label="复制生成的 API 密钥"
              onClick={() => void copyText(generated, "已复制 API 密钥", notify)}
            >
              <Copy size={14} aria-hidden="true" />复制
            </Button>
          </div>
        )}
        {apiSettingsFields.basics.map((field) => (
          <Field key={field.key} section="api" field={field} editor={editor} />
        ))}
      </div>
      {apiGroups.map(({ id, title, fields }) => (
        <div key={id} className="settings-subgroup" role="group" aria-labelledby={`settings-api-${id}-title`}>
          <h3 id={`settings-api-${id}-title`}>{title}</h3>
          <FieldTracks section="api" editor={editor} fields={fields} />
        </div>
      ))}
    </SettingsCard>
  );
}

type TtsPreview = { audioUrl: string; summary: string } | { error: string; authFailed?: boolean };

function TtsPanel({ api, editor }: { api: ConsoleApi; editor: Editor }) {
  const { view, edits, busy } = editor;
  const provider = (edits.voice?.tts_provider ?? readSection(view, "voice").tts_provider) as TtsProvider;
  const [text, setText] = useState(defaultTtsTestText);
  const [testing, setTesting] = useState(false);
  const [preview, setPreview] = useState<TtsPreview>();
  const revision = useRef(0);
  const clearPreview = useCallback(() => {
    revision.current += 1;
    setPreview(undefined);
  }, []);
  useEffect(clearPreview, [view.voice, edits.voice, clearPreview]);

  async function test() {
    if (busy || testing) return;
    const currentRevision = revision.current;
    setTesting(true);
    setPreview(undefined);
    try {
      const result = await api.testTts({ text: text.trim() || defaultTtsTestText, voice: ttsPreviewVoice(view, edits.voice) });
      if (currentRevision !== revision.current) return;
      if (!result.ok) {
        setPreview({
          error: result.error || (result.auth_failed ? "请检查 TTS API Key。" : "试听测试失败，请重试。"),
          authFailed: result.auth_failed,
        });
        return;
      }
      const audioUrl = api.mediaUrl(result.audio_url);
      if (!audioUrl) {
        setPreview({ error: "未收到可播放的试听音频，请重试。" });
        return;
      }
      const summary = [
        ttsProviderLabels[result.provider],
        result.model,
        `${result.duration_ms}\u00a0ms`,
        result.size_bytes == null ? "" : fileSize(result.size_bytes).replace(" ", "\u00a0"),
      ].filter(Boolean).join("，");
      setPreview({ audioUrl, summary });
    } catch (failure) {
      if (currentRevision === revision.current) setPreview({ error: errorText(failure, "试听测试失败，请重试。") });
    } finally {
      setTesting(false);
    }
  }

  const TestIcon = testing ? LoaderCircle : Volume2;
  const audio = preview && "audioUrl" in preview ? preview : undefined;
  return (
    <SettingsCard id="settings-tts-title" title="语音合成（TTS）" icon={Volume2}>
      <FieldTracks section="voice" editor={editor} fields={ttsFieldsFor(provider)} />
      <div className="settings-subgroup" role="group" aria-label="语音合成试听">
        <h3>试听测试</h3>
        <div className="settings-tts-test-controls">
          <Input
            className="settings-tts-test-input"
            classNames={fieldClasses}
            label="试听文本"
            value={text}
            placeholder={defaultTtsTestText}
            onChange={(value) => { setText(value); clearPreview(); }}
            onKeyDown={(event) => {
              if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
              event.preventDefault();
              void test();
            }}
          />
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="action-button"
            disabled={busy || testing}
            aria-busy={testing}
            onClick={() => void test()}
          >
            <TestIcon size={14} className={testing ? "motion-safe:animate-spin" : ""} aria-hidden="true" />试听
          </Button>
        </div>
        <p className={audio ? "settings-tts-test-success" : "sr-only"} role="status">
          {audio ? <><CircleCheck size={15} aria-hidden="true" /><span>{audio.summary}</span></>
            : testing ? "正在生成试听音频" : null}
        </p>
        {preview && "error" in preview && (
          <Trouble>{preview.authFailed && <strong>TTS 鉴权失败：</strong>}{preview.error}</Trouble>
        )}
        {audio && (
          <audio
            controls
            preload="metadata"
            src={audio.audioUrl}
            aria-label="试听音频"
            onError={() => setPreview({ error: "试听音频加载失败，请重新试听。" })}
          />
        )}
      </div>
    </SettingsCard>
  );
}

function PlatformEditor({ api, platform, onSelect, channels, editor, notify }: {
  api: ConsoleApi; platform: ImChannel; onSelect: (platform: ImChannel) => void;
  channels?: ChannelStatus[]; editor: Editor; notify: Notify;
}) {
  const [syncingTg, setSyncingTg] = useState(false);
  const { view, edits } = editor;
  const { label, protocol, icon: Icon } = imPlatforms[platform];
  const saved = readSection(view, platform);
  const mode = edits[platform]?.mode ?? saved.mode;
  const webhookPath = (mode === undefined || mode === "webhook") && typeof saved.webhook_path === "string"
    ? saved.webhook_path : undefined;
  const onebotReverseUrl = platform === "qq" && mode === "reverse"
    ? `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/onebot/v11/ws`
    : undefined;
  const proxyNote = platform === "discord" || platform === "slack" || platform === "matrix"
    || platform === "whatsapp" || platform === "line";

  const enabledCount = imChannels.filter((ch) => view.channels[ch].enabled).length;
  const allFields = settingsFields[platform];
  const groupTriggerFields = allFields.filter((f) => f.key.startsWith("group_"));
  const primaryFields = allFields.filter((f) => !f.key.startsWith("group_"));
  const platformStatus = channels?.find((status) => status.channel === platform);
  const canSyncTelegram = platform === "telegram" && Boolean(platformStatus?.enabled && platformStatus?.connected);

  async function syncTelegram() {
    if (syncingTg) return;
    setSyncingTg(true);
    try {
      const res = await api.syncTelegramCommands();
      notify({
        title: res.ok ? "Telegram 命令菜单已同步" : "同步命令菜单失败",
        description: res.detail,
        status: res.ok ? "success" : "error",
      });
    } catch (failure) {
      notify({ title: "同步命令菜单失败", description: errorText(failure, "请稍后重试。"), status: "error" });
    } finally {
      setSyncingTg(false);
    }
  }

  return (
    <div className="settings-stack">
      <div className="settings-im-picker">
        <div className="settings-im-picker-head">
          <span>选择平台</span>
          <span>已启用 {enabledCount} / {imChannels.length}</span>
        </div>
        <div className="settings-im-bar" role="group" aria-label="选择 IM 平台">
          {imChannels.map((channel) => {
            const meta = imPlatforms[channel];
            const state = channelState(
              channels?.find((status) => status.channel === channel)
              ?? { enabled: view.channels[channel].enabled, connected: false },
            );
            const hasEdits = Boolean(edits[channel] && Object.keys(edits[channel]).length);
            return (
              <Button
                key={channel}
                variant="ghost"
                size="sm"
                className="settings-im-pill"
                aria-pressed={channel === platform}
                aria-controls="settings-platform-editor"
                aria-label={`${meta.label}，${state.label}`}
                onClick={() => onSelect(channel)}
              >
                <span className="settings-im-dot" data-state={state.id} aria-hidden="true" />
                <span>{meta.label}</span>
                {hasEdits && <span className="settings-dirty-dot" aria-label="有未保存修改" />}
              </Button>
            );
          })}
        </div>
      </div>

      <SettingsCard
        id="settings-platform-title"
        title={label}
        subtitle={protocol}
        icon={Icon}
        action={
          <div className="settings-platform-actions">
            {canSyncTelegram && (
              <Button
                variant="outline"
                size="sm"
                className="action-button"
                disabled={syncingTg || editor.busy}
                aria-busy={syncingTg}
                onClick={() => void syncTelegram()}
              >
                <RefreshCw size={14} className={syncingTg ? "motion-safe:animate-spin" : ""} aria-hidden="true" />
                同步命令
              </Button>
            )}
            <Field section={platform} field={enabledField} editor={editor} />
          </div>
        }
      >
        <div id="settings-platform-editor" className="settings-stack-tight">
          <FieldTracks key={platform} section={platform} editor={editor} fields={primaryFields} />
          {onebotReverseUrl && (
            <EndpointAddress label="反向 WebSocket 地址" url={onebotReverseUrl} notify={notify} />
          )}
          {webhookPath && (
            <EndpointAddress label="Webhook URL" url={location.origin + webhookPath} notify={notify} />
          )}
          {proxyNote && (
            <p className="settings-proxy-note">
              <Network size={14} aria-hidden="true" />
              <span>
                连接路由跟随
                <a href="/proxy" target="_blank" rel="noopener noreferrer">网络代理</a>
                配置
              </span>
            </p>
          )}
          {groupTriggerFields.length > 0 && (
            <div className="settings-subgroup" role="group" aria-labelledby="settings-group-trigger-title">
              <h3 id="settings-group-trigger-title">群聊触发与上下文</h3>
              <FieldTracks section={platform} editor={editor} fields={groupTriggerFields} />
            </div>
          )}
          <div className="settings-subgroup" role="group" aria-labelledby="settings-access-title">
            <h3 id="settings-access-title">访问权限</h3>
            <FieldTracks section={platform} editor={editor} fields={accessFields} columns={3} />
          </div>
        </div>
      </SettingsCard>
    </div>
  );
}

function RuntimeSummaryCard({ runtime }: { runtime?: SettingsView["runtime"] }) {
  if (!runtime) return null;
  const rows = [
    { label: "监听地址", value: `${runtime.host}:${runtime.port}`, mono: true },
    { label: "数据目录", value: runtime.data_dir, mono: true },
    { label: "管理员令牌", value: runtime.has_admin_token ? "已配置" : "未配置（仅本机访问）", mono: false },
    { label: "模拟模式", value: runtime.mock_mode ? "已开启" : "已关闭", mono: false },
  ];
  return (
    <SettingsCard id="settings-runtime-title" title="启动环境" subtitle="只读，修改环境变量后重启生效" icon={Server}>
      <dl className="settings-runtime-grid">
        {rows.map(({ label, value, mono }) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd className={mono ? "technical" : undefined}>{value}</dd>
          </div>
        ))}
      </dl>
    </SettingsCard>
  );
}

function SettingsReview({ changes, editor, discard }: {
  changes: SettingChange[]; editor: Editor; discard: () => void;
}) {
  const [confirm, setConfirm] = useState(false);
  return (
    <Dialog.Root onOpenChange={() => setConfirm(false)}>
      <Dialog.Trigger asChild>
        <Button variant="ghost" size="sm" disabled={editor.busy}>查看修改（{changes.length}）</Button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="proxy-dialog-overlay" />
        <Dialog.Content className="panel proxy-dialog settings-review" aria-describedby={undefined}>
          <Dialog.Title>{confirm ? "撤销所有未保存的修改？" : `待保存的修改（${changes.length}）`}</Dialog.Title>
          <ul>
            {changes.map(({ section, field, before, after }) => {
              const label = `${settingsSectionLabel(section)}：${field.label}`;
              return (
                <li key={fieldId(section, field.key)}>
                  <div>
                    <strong><span>{settingsSectionLabel(section)}</span>{field.label}</strong>
                    <p>{before} <span aria-label="改为">→</span> <b>{after}</b></p>
                  </div>
                  {!confirm && (
                    <Button variant="ghost" size="sm" aria-label={`撤销 ${label}`} onClick={() => editor.change(section, field)}>
                      <Undo2 size={14} />撤销
                    </Button>
                  )}
                </li>
              );
            })}
          </ul>
          <div className="proxy-dialog-actions">
            {confirm ? (
              <>
                <Button variant="outline" onClick={() => setConfirm(false)}>取消</Button>
                <Button onClick={discard}>确认撤销</Button>
              </>
            ) : (
              <>
                <Button variant="ghost" onClick={() => setConfirm(true)}>全部撤销</Button>
                <Dialog.Close asChild><Button>继续编辑</Button></Dialog.Close>
              </>
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export function SettingsPage({ api, notify, channels, onUpdated, onDirtyChange }: {
  api: ConsoleApi; notify: Notify; channels?: ChannelStatus[]; onUpdated: (response: SettingsUpdateResponse) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const resource = useResource(api.getSettings);
  const view = resource.data;
  const [nav, setNav] = useState<NavId>("im");
  const [platform, setPlatform] = useState<ImChannel>("qq");
  const [edits, setEdits] = useState<SettingsEdits>({});
  const [operation, setOperation] = useState<Operation>();
  const [issue, setIssue] = useState<SettingIssue>();
  const [requestError, setRequestError] = useState("");
  const { patch, changes, issue: invalid } = view ? settingsPatch(view, edits) : { patch: {}, changes: [] };
  const dirty = changes.length > 0;
  const busy = resource.loading || !!operation;

  const resetScope: SettingsSection[] = nav === "im" ? [platform]
    : nav === "system" ? ["logging", "update"]
    : [nav];
  const resetName = nav === "system" ? "日志与更新" : sectionNames(resetScope);

  useLayoutEffect(() => {
    if (!dirty) return;
    onDirtyChange(true);
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => {
      onDirtyChange(false);
      window.removeEventListener("beforeunload", warn);
    };
  }, [dirty, onDirtyChange]);

  useEffect(() => {
    if (issue) document.getElementById(fieldId(issue.section, issue.key))?.focus();
  }, [issue]);

  useLayoutEffect(() => {
    document.getElementById("workspace")?.scrollTo({ top: 0 });
  }, [nav, platform]);

  function change(section: SettingsSection, field: SettingField, value?: SettingValue) {
    if (!view || busy) return;
    const base = field.kind === "secret" ? undefined : readSection(view, section)[field.key];
    const original = field.kind === "number" ? formatNumberInput(field, base) : base;
    setEdits((current) => {
      const next = { ...current };
      const delta = { ...next[section] };
      if (value === undefined || value === original) delete delta[field.key];
      else delta[field.key] = value;
      if (Object.keys(delta).length) next[section] = delta;
      else delete next[section];
      return next;
    });
    if (issue?.section === section && issue.key === field.key) setIssue(undefined);
    setRequestError("");
  }

  function showIssue(next: SettingIssue) {
    const { section } = next;
    if (isImChannel(section)) { setPlatform(section); setNav("im"); }
    else if (section === "logging" || section === "update") setNav("system");
    else setNav(section);
    setIssue(next);
  }

  function apply(response: SettingsUpdateResponse) {
    resource.update(() => response.settings);
    onUpdated(response);
  }

  function report(message: string, title: string) {
    setRequestError(message);
    notify({ title, description: message, status: "error" });
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!view || busy || !dirty) return;
    setRequestError("");
    if (invalid) { showIssue(invalid); return; }
    setIssue(undefined);
    setOperation("save");
    try {
      const response = await api.updateSettings(patch);
      if (!response.ok) throw new ApiError(0, "服务未确认保存，请重试。");
      apply(response);
      setEdits({});
      const reloaded = sectionNames(response.reloaded_sections);
      notify({
        title: "系统设置已保存",
        description: reloaded ? `已热更新：${reloaded}` : undefined,
        status: "success",
      });
    } catch (failure) {
      const message = errorText(failure, "保存设置失败，请重试。");
      const match = /\b([a-z_]+)\.([a-z_]+)\b/.exec(message);
      if (match && isSettingsSection(match[1])) {
        const section = match[1];
        const field = settingField(section, match[2]);
        if (field && isSettingFieldVisible(field, readSection(view, section), edits[section])) {
          showIssue({ section, key: field.key, message });
          notify({ title: "保存设置失败", status: "error" });
          return;
        }
      }
      report(message, "保存设置失败");
    } finally {
      setOperation(undefined);
    }
  }

  async function reset() {
    if (busy || !view) return;
    setRequestError("");
    setOperation("reset");
    const done: SettingsSection[] = [];
    const reloaded: string[] = [];
    try {
      for (const section of resetScope) {
        const response = await api.resetSettings(section);
        if (!response.ok) throw new ApiError(0, "服务未确认恢复，请重试。");
        done.push(section);
        reloaded.push(...response.reloaded_sections);
        apply(response);
        setEdits((current) => {
          const next = { ...current };
          delete next[section];
          return next;
        });
        setIssue((current) => current?.section === section ? undefined : current);
      }
      notify({
        title: `已恢复 ${resetName} 默认配置`,
        description: reloaded.length ? `已热更新：${sectionNames(reloaded)}` : undefined,
        status: "success",
      });
    } catch (failure) {
      const message = errorText(failure, "恢复默认失败，请重试。");
      report(
        done.length ? `已恢复 ${sectionNames(done)}；${settingsSectionLabel(resetScope[done.length])}：${message}` : message,
        "恢复默认失败",
      );
    } finally {
      setOperation(undefined);
    }
  }

  const editor = view && { view, edits, busy, issue, change };
  const SaveIcon = operation === "save" ? LoaderCircle : Save;
  const ResetIcon = operation === "reset" ? LoaderCircle : RotateCcw;
  const dirtySections = new Set(changes.map((c) => c.section));
  const enabledChannelsCount = view ? imChannels.filter((ch) => view.channels[ch].enabled).length : 0;

  return (
    <form className="page settings-page" noValidate onSubmit={(event) => void save(event)} aria-busy={!!operation}>
      <header className="settings-topbar">
        <div className="settings-topbar-title">
          <h1>系统设置</h1>
          {view && (
            <Badge tone={view.source === "runtime" ? "info" : "neutral"}>
              {view.source === "runtime" ? "运行期持久化" : "环境变量默认"}
            </Badge>
          )}
        </div>
        <AlertDialog.Root>
          <AlertDialog.Trigger asChild>
            <Button variant="outline" size="sm" className="action-button" disabled={!view || busy} aria-busy={operation === "reset"}>
              <ResetIcon size={14} className={operation === "reset" ? "motion-safe:animate-spin" : ""} aria-hidden="true" />
              恢复「{resetName}」默认
            </Button>
          </AlertDialog.Trigger>
          <AlertDialog.Portal>
            <AlertDialog.Overlay className="proxy-dialog-overlay" />
            <AlertDialog.Content className="panel proxy-dialog">
              <AlertDialog.Title>恢复「{resetName}」默认配置？</AlertDialog.Title>
              <AlertDialog.Description>
                将立即恢复为环境变量默认值。{resetScope.some((section) => edits[section]) && "当前区段未保存的修改将丢弃。"}
              </AlertDialog.Description>
              <div className="proxy-dialog-actions">
                <AlertDialog.Cancel asChild><Button variant="outline" className="action-button">取消</Button></AlertDialog.Cancel>
                <AlertDialog.Action asChild><Button className="action-button" onClick={() => void reset()}>恢复默认</Button></AlertDialog.Action>
              </div>
            </AlertDialog.Content>
          </AlertDialog.Portal>
        </AlertDialog.Root>
      </header>

      {!!resource.error && <Trouble retry={() => void resource.refresh()}>{errorText(resource.error, "读取系统设置失败。")}</Trouble>}
      {requestError && <Trouble>{requestError}</Trouble>}
      {!view && resource.loading && <Busy>正在读取系统设置</Busy>}

      {editor && (
        <div className="settings-workspace">
          <nav className="settings-directory" aria-label="设置分类">
            {navGroups.map((group) => (
              <div key={group.id} className="settings-dir-group">
                <span className="settings-dir-heading">{group.title}</span>
                {group.items.map(({ id, label, icon: Icon, sections }) => {
                  const hasDirty = sections.some((sec) => dirtySections.has(sec));
                  return (
                    <button
                      key={id}
                      type="button"
                      className="settings-dir-item"
                      aria-current={nav === id ? "page" : undefined}
                      onClick={() => setNav(id)}
                    >
                      <Icon size={15} aria-hidden="true" />
                      <span className="settings-dir-label">{label}</span>
                      {id === "im" && <span className="settings-dir-count">{enabledChannelsCount}/{imChannels.length}</span>}
                      {hasDirty && <span className="settings-dirty-dot" aria-label="有未保存修改" />}
                    </button>
                  );
                })}
              </div>
            ))}
            <div className="settings-dir-group settings-dir-links">
              <span className="settings-dir-heading">独立配置页</span>
              {relatedPages.map(({ href, label }) => (
                <a key={href} href={href} target="_blank" rel="noopener noreferrer" className="settings-dir-link">
                  <span>{label}</span>
                  <ArrowUpRight size={13} aria-hidden="true" />
                </a>
              ))}
            </div>
          </nav>

          <div className="settings-stage">
            {nav === "im" && (
              <PlatformEditor
                api={api}
                platform={platform}
                onSelect={setPlatform}
                channels={channels}
                editor={editor}
                notify={notify}
              />
            )}

            {nav === "voice" && (
              <div className="settings-stack">
                <SettingsCard id="settings-stt-title" title="语音识别（STT）" subtitle="OpenAI 兼容转写接口" icon={Mic}>
                  <FieldTracks section="voice" editor={editor} fields={sttFields} />
                </SettingsCard>
                <TtsPanel api={api} editor={editor} />
              </div>
            )}

            {nav === "muse" && (
              <SettingsCard id="settings-muse-title" title="Muse 行为" subtitle="轮询频率、回复静默窗口与审批模式" icon={Timer}>
                <FieldTracks section="muse" editor={editor} />
              </SettingsCard>
            )}

            {nav === "browser" && (
              <SettingsCard id="settings-browser-title" title="网页登录" subtitle="内置无头浏览器与远程 VNC 登录" icon={Monitor}>
                <FieldTracks section="browser" editor={editor} />
              </SettingsCard>
            )}

            {nav === "api" && <ApiSettingsPanel editor={editor} notify={notify} />}

            {nav === "acp" && (
              <SettingsCard
                id="settings-acp-title"
                title="ACP 接入"
                subtitle="Agent Client Protocol 本地与远程桥接"
                icon={SquareTerminal}
                action={<Field section="acp" field={settingsFields.acp[0]} editor={editor} />}
              >
                <FieldTracks section="acp" editor={editor} fields={acpCoreFields} />
                <div className="settings-subgroup" role="group" aria-labelledby="settings-acp-remote-title">
                  <h3 id="settings-acp-remote-title">远程桥接</h3>
                  <FieldTracks section="acp" editor={editor} fields={acpRemoteFields} />
                </div>
              </SettingsCard>
            )}

            {nav === "media" && (
              <SettingsCard id="settings-media-title" title="媒体与存储" subtitle="附件缓存清理与上传限制" icon={FolderCog}>
                <FieldTracks section="media" editor={editor} />
              </SettingsCard>
            )}

            {nav === "system" && (
              <div className="settings-stack">
                <SettingsCard id="settings-logging-title" title="运行日志" subtitle="保存后立即生效" icon={ScrollText}>
                  <FieldTracks section="logging" editor={editor} />
                </SettingsCard>
                <SettingsCard id="settings-update-title" title="更新检查" subtitle="版本监测、自动备份与容器更新" icon={RadioTower}>
                  <FieldTracks section="update" editor={editor} fields={updateCoreFields} />
                  <div className="settings-subgroup" role="group" aria-labelledby="settings-update-webhook-title">
                    <h3 id="settings-update-webhook-title">容器在线更新</h3>
                    <FieldTracks section="update" editor={editor} fields={updateWebhookFields} />
                  </div>
                </SettingsCard>
                <RuntimeSummaryCard runtime={view?.runtime} />
              </div>
            )}

            {dirty && (
              <div className="settings-save-bar" role="region" aria-label="保存修改">
                <div className="settings-save-bar-info">
                  <span className="settings-dirty-dot" aria-hidden="true" />
                  <span>有 <strong>{changes.length}</strong> 项未保存修改</span>
                  <SettingsReview
                    changes={changes}
                    editor={editor}
                    discard={() => {
                      setEdits({});
                      setIssue(undefined);
                      setRequestError("");
                    }}
                  />
                </div>
                <div className="settings-save-bar-actions">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={busy}
                    onClick={() => {
                      setEdits({});
                      setIssue(undefined);
                      setRequestError("");
                    }}
                  >
                    撤销
                  </Button>
                  <Button type="submit" size="sm" className="action-button" disabled={busy} aria-busy={operation === "save"}>
                    <SaveIcon size={14} className={operation === "save" ? "motion-safe:animate-spin" : ""} aria-hidden="true" />
                    保存并热生效
                  </Button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </form>
  );
}
