import { useId, useState, type FormEvent } from "react";
import { Check, Eye, EyeOff, KeyRound, Lock, ShieldCheck, Sparkles } from "lucide-react";
import { Button } from "@/components/motion/button/base";
import type { Notify } from "@/components/console/primitives";
import { errorText, type ConsoleApi } from "@/lib/api";
import type {
  CredentialPasswordRules,
  CredentialSubmitRequest,
  CredentialSubmitResult,
  MuseCredentialCard,
  SessionId,
} from "@/lib/contracts";
import { cn } from "@/lib/utils";

const utf8Encoder = new TextEncoder();
const verificationCodePattern = /^[A-Za-z0-9]+$/;

function utf8Bytes(value: string) {
  return utf8Encoder.encode(value).byteLength;
}

function randomInt(max: number) {
  const limit = Math.floor(0x100000000 / max) * max;
  const buf = new Uint32Array(1);
  for (;;) {
    crypto.getRandomValues(buf);
    const val = buf[0] ?? 0;
    if (val < limit) return val % max;
  }
}

function generatePassword(rules?: CredentialPasswordRules | null) {
  const lower = "abcdefghijkmnopqrstuvwxyz";
  const upper = "ABCDEFGHJKLMNPQRSTUVWXYZ";
  const digits = "23456789";
  const special = rules?.use_special ? [...new Set(rules.use_special)].join("") : "#!$%&";
  const groups = rules?.recipe === "numeric"
    ? ["0123456789"]
    : rules?.recipe === "alpha"
      ? [lower, upper]
      : rules?.recipe === "alphanumeric"
        ? [lower, upper, digits]
        : [lower, upper, digits, special || "#!$"];
  const minLen = Math.max(12, rules?.min_length ?? 16);
  const maxLen = rules?.max_length ?? 128;
  const length = Math.max(1, Math.min(maxLen, minLen));
  const pool = groups.join("");
  const chars = groups.slice(0, length).map((g) => g[randomInt(g.length)] ?? "");
  while (chars.length < length) chars.push(pool[randomInt(pool.length)] ?? "");
  for (let i = chars.length - 1; i > 0; i -= 1) {
    const j = randomInt(i + 1);
    const tmp = chars[i];
    chars[i] = chars[j];
    chars[j] = tmp;
  }
  return chars.join("");
}

function cardIcon(kind: MuseCredentialCard["kind"]) {
  if (kind === "api_key") return KeyRound;
  if (kind === "verification_code") return ShieldCheck;
  return Lock;
}

function targetLabel(card: MuseCredentialCard) {
  if (card.subtitle) return card.subtitle;
  if (card.service_name) return card.service_name;
  if (card.origin) {
    try {
      return new URL(card.origin).hostname;
    } catch {
      return card.origin;
    }
  }
  return "";
}

function submitLabel(card: MuseCredentialCard, busy: boolean) {
  if (busy) return "提交中…";
  if (card.kind === "verification_code") return "提交验证码";
  if (card.kind === "api_key" || card.kind === "password") return "安全连接";
  if (card.capture_mode === "create_password") return "保存并继续";
  return "安全提交";
}

function SingleCredentialCard({
  card,
  sessionId,
  api,
  notify,
  disabled,
  onSubmitted,
}: {
  card: MuseCredentialCard;
  sessionId: SessionId;
  api: ConsoleApi;
  notify: Notify;
  disabled?: boolean;
  onSubmitted?: (card: MuseCredentialCard, result: CredentialSubmitResult) => void;
}) {
  const baseId = useId();
  const [completed, setCompleted] = useState(card.completed);
  const [username, setUsername] = useState(card.account_hint ?? "");
  const [password, setPassword] = useState("");
  const [verificationCode, setVerificationCode] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [saveToStorage, setSaveToStorage] = useState(true);
  const [showSecret, setShowSecret] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const isDone = card.completed || completed;
  const Icon = cardIcon(card.kind);
  const target = targetLabel(card);
  const needsPassword = card.kind === "password"
    || (card.kind === "browser_credentials" && (card.auth_method == null || card.auth_method === "login"));
  const canSaveToggle = card.kind === "browser_credentials" && card.save_supported !== false && !card.credential_id;

  function validate(): string {
    if (card.kind === "verification_code") {
      const code = verificationCode.trim();
      if (!code) return "请输入验证码。";
      if (utf8Bytes(code) > 256) return "验证码长度超过限制。";
      if (!verificationCodePattern.test(code)) return "验证码仅支持字母和数字。";
      return "";
    }
    if (card.kind === "api_key") {
      const key = apiKey.trim();
      if (!key) return "请输入 API Key。";
      if (utf8Bytes(key) > 4096) return "API Key 长度超过限制。";
      return "";
    }
    if (card.kind === "password") {
      if (!username.trim()) return "请输入账号或邮箱。";
      if (!password) return "请输入密码。";
      if (utf8Bytes(password) > 4096) return "密码长度超过限制。";
      if (displayName.trim() && utf8Bytes(displayName.trim()) > 256) return "显示名称长度超过限制。";
      return "";
    }
    if (!username) return "请输入用户名或邮箱。";
    if (utf8Bytes(username) > 256) return "用户名长度超过 256 字节限制。";
    if (needsPassword) {
      if (!password) return "请输入密码。";
      if (utf8Bytes(password) > 1024) return "密码长度超过 1024 字节限制。";
    }
    return "";
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (submitting || disabled || isDone) return;
    const message = validate();
    if (message) {
      setError(message);
      return;
    }
    setSubmitting(true);
    setError("");
    const payload: CredentialSubmitRequest = {
      kind: card.kind,
      session_id: sessionId,
      card_id: card.card_id || undefined,
      persist_state: Boolean(card.persist_state && card.card_id),
      state_version: card.state_version ?? 0,
      state_data: card.state_data ?? {},
      page_url: card.page_url ?? undefined,
      service_name: card.service_name ?? undefined,
      auth_method: card.auth_method ?? undefined,
      credential_id: card.credential_id ?? undefined,
      replaces_credential_id: card.replaces_credential_id ?? undefined,
      new_account: card.capture_mode === "create_password",
      save_to_storage: canSaveToggle ? saveToStorage : true,
      capture_authorization: card.capture_authorization ?? undefined,
      spec: card.spec ?? undefined,
      username: card.kind === "browser_credentials" || card.kind === "password" ? username : "",
      password: needsPassword ? password : "",
      verification_code: card.kind === "verification_code" ? verificationCode.trim() : "",
      api_key: card.kind === "api_key" ? apiKey.trim() : "",
      display_name: card.kind === "password" ? displayName.trim() : "",
    };
    try {
      const result = await api.submitCredential(payload);
      setUsername("");
      setPassword("");
      setVerificationCode("");
      setApiKey("");
      setDisplayName("");
      setShowSecret(false);
      setCompleted(true);
      notify({
        title: "安全凭据已提交",
        description: result.target || card.title,
        status: "success",
      });
      onSubmitted?.(card, result);
    } catch (err) {
      setError(errorText(err, "提交失败，请核对输入后重试。"));
    } finally {
      setSubmitting(false);
    }
  }

  if (isDone) {
    return (
      <section className="cred-card is-completed" aria-label={card.title}>
        <div className="cred-card-head">
          <span className="cred-card-icon is-done" aria-hidden="true">
            <Check size={15} />
          </span>
          <div className="cred-card-heading">
            <strong className="cred-card-title">{card.title}</strong>
            {target && <span className="cred-card-target">{target}</span>}
          </div>
          <span className="cred-card-badge is-done">已安全提交</span>
        </div>
      </section>
    );
  }

  return (
    <section className="cred-card" aria-label={card.title}>
      <div className="cred-card-head">
        <span className="cred-card-icon" aria-hidden="true">
          <Icon size={15} />
        </span>
        <div className="cred-card-heading">
          <strong className="cred-card-title">{card.title}</strong>
          {target && <span className="cred-card-target">{target}</span>}
        </div>
        <span className="cred-card-badge">安全凭据</span>
      </div>

      <form className="cred-card-form" onSubmit={(e) => void handleSubmit(e)} noValidate>
        {card.kind === "verification_code" && (
          <div className="cred-field">
            <label htmlFor={`${baseId}-code`}>{card.verification_code_label || "验证码"}</label>
            <input
              id={`${baseId}-code`}
              type="text"
              dir="ltr"
              inputMode="text"
              autoComplete="one-time-code"
              autoCapitalize="none"
              spellCheck={false}
              disabled={submitting || disabled}
              placeholder={card.verification_code_label || "输入一次性验证码"}
              value={verificationCode}
              onChange={(e) => { setVerificationCode(e.target.value); if (error) setError(""); }}
              aria-invalid={!!error || undefined}
            />
          </div>
        )}

        {card.kind === "api_key" && (
          <>
            {!!card.spec_hosts?.length && (
              <div className="cred-meta-line">作用域名：{card.spec_hosts.join("、")}</div>
            )}
            <div className="cred-field">
              <label htmlFor={`${baseId}-apikey`}>API Key</label>
              <div className="cred-secret-wrap">
                <input
                  id={`${baseId}-apikey`}
                  type={showSecret ? "text" : "password"}
                  dir="ltr"
                  autoComplete="off"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  disabled={submitting || disabled}
                  placeholder="输入 API Key"
                  value={apiKey}
                  onChange={(e) => { setApiKey(e.target.value); if (error) setError(""); }}
                  aria-invalid={!!error || undefined}
                />
                <button
                  type="button"
                  className="cred-secret-btn"
                  aria-label={showSecret ? "隐藏 API Key" : "显示 API Key"}
                  aria-pressed={showSecret}
                  disabled={submitting || disabled}
                  onClick={() => setShowSecret((prev) => !prev)}
                >
                  {showSecret ? <EyeOff size={15} /> : <Eye size={15} />}
                </button>
              </div>
            </div>
          </>
        )}

        {(card.kind === "browser_credentials" || card.kind === "password") && (
          <>
            <div className="cred-field">
              <label htmlFor={`${baseId}-user`}>
                {card.username_label || (card.kind === "password" ? "账号或邮箱" : "用户名或邮箱")}
              </label>
              <input
                id={`${baseId}-user`}
                type="text"
                dir="ltr"
                autoComplete="off"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                disabled={submitting || disabled}
                placeholder={card.username_label || "输入用户名或邮箱"}
                value={username}
                onChange={(e) => { setUsername(e.target.value); if (error) setError(""); }}
                aria-invalid={!!error || undefined}
              />
            </div>

            {needsPassword && (
              <div className="cred-field">
                <div className="cred-field-label-row">
                  <label htmlFor={`${baseId}-pass`}>{card.password_label || "密码"}</label>
                  {card.capture_mode === "create_password" && (
                    <button
                      type="button"
                      className="cred-gen-btn"
                      disabled={submitting || disabled}
                      onClick={() => {
                        setPassword(generatePassword(card.password_rules));
                        setShowSecret(true);
                        if (error) setError("");
                      }}
                    >
                      <Sparkles size={13} aria-hidden="true" />生成强密码
                    </button>
                  )}
                </div>
                <div className="cred-secret-wrap">
                  <input
                    id={`${baseId}-pass`}
                    type={showSecret ? "text" : "password"}
                    dir="ltr"
                    autoComplete="new-password"
                    autoCapitalize="none"
                    autoCorrect="off"
                    spellCheck={false}
                    disabled={submitting || disabled}
                    placeholder={card.password_label || "输入密码"}
                    value={password}
                    onChange={(e) => { setPassword(e.target.value); if (error) setError(""); }}
                    aria-invalid={!!error || undefined}
                  />
                  <button
                    type="button"
                    className="cred-secret-btn"
                    aria-label={showSecret ? "隐藏密码" : "显示密码"}
                    aria-pressed={showSecret}
                    disabled={submitting || disabled}
                    onClick={() => setShowSecret((prev) => !prev)}
                  >
                    {showSecret ? <EyeOff size={15} /> : <Eye size={15} />}
                  </button>
                </div>
              </div>
            )}

            {card.kind === "password" && card.display_name_label && (
              <div className="cred-field">
                <label htmlFor={`${baseId}-display`}>{card.display_name_label}</label>
                <input
                  id={`${baseId}-display`}
                  type="text"
                  autoComplete="off"
                  disabled={submitting || disabled}
                  placeholder={card.display_name_label}
                  value={displayName}
                  onChange={(e) => { setDisplayName(e.target.value); if (error) setError(""); }}
                />
              </div>
            )}
          </>
        )}

        {error && <p className="cred-error" role="alert">{error}</p>}

        <div className={cn("cred-card-foot", !canSaveToggle && "is-end")}>
          {canSaveToggle && (
            <label className="cred-save-toggle" htmlFor={`${baseId}-save`}>
              <input
                id={`${baseId}-save`}
                type="checkbox"
                checked={saveToStorage}
                disabled={submitting || disabled}
                onChange={(e) => setSaveToStorage(e.target.checked)}
              />
              <span>保存到 Muse 凭据库</span>
            </label>
          )}
          <Button
            type="submit"
            size="sm"
            variant="primary"
            className="cred-submit-btn"
            disabled={submitting || disabled}
          >
            {submitLabel(card, submitting)}
          </Button>
        </div>
      </form>
    </section>
  );
}

export function InlineCredentialCards({
  cards,
  sessionId,
  api,
  notify,
  disabled,
  onSubmitted,
}: {
  cards: MuseCredentialCard[];
  sessionId: SessionId;
  api: ConsoleApi;
  notify: Notify;
  disabled?: boolean;
  onSubmitted?: (card: MuseCredentialCard, result: CredentialSubmitResult) => void;
}) {
  if (!cards.length) return null;
  return (
    <div className="message-credentials">
      {cards.map((card, index) => (
        <SingleCredentialCard
          key={card.card_id || `${card.kind}-${card.page_url || card.service_name || index}`}
          card={card}
          sessionId={sessionId}
          api={api}
          notify={notify}
          disabled={disabled}
          onSubmitted={onSubmitted}
        />
      ))}
    </div>
  );
}
