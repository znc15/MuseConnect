import type { GatewayStatus, MuseQuota, MuseSession } from "./contracts";
export { channelLabel } from "./channels";

const clock = new Intl.DateTimeFormat("zh-CN", { hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const stamp = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const day = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric" });

function displayDate(format: Intl.DateTimeFormat, value: string | number | Date) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : format.format(date);
}

export const timeLabel = (value: string | number | Date) => displayDate(clock, value);
export const stampLabel = (value: string | number | Date) => displayDate(stamp, value);
export const dayLabel = (value: string | number | Date) => displayDate(day, value);
export const versionLabel = (version: string) => `v${version.replace(/^v/i, "")}`;
export const sessionTitle = (session: MuseSession) => session.is_main ? "主对话" : session.title || "未命名对话";

export function cookieStatus(gateway: GatewayStatus | undefined) {
  if (!gateway) return { label: "待获取", tone: "neutral" } as const;
  if (!gateway.cookie_present) return { label: "未配置", tone: "warning" } as const;
  if (gateway.authenticated) return { label: "验证通过", tone: "success" } as const;
  if (/expired|过期|失效/i.test(gateway.last_error ?? "")) return { label: "已过期或失效", tone: "error" } as const;
  if (/401|unauthorized|invalid.{0,16}cookie|鉴权失败|认证失败/i.test(gateway.last_error ?? "")) {
    return { label: "验证失败", tone: "error" } as const;
  }
  return { label: "已配置，待验证", tone: "warning" } as const;
}

/**
 * Whether an account exit, typed as `host:port:username:password`, carries credentials.
 * Chrome cannot sign in to a proxy, so the login window stays off such an exit.
 */
export function proxyHasCredentials(proxy: string) {
  const text = proxy.trim();
  if (text.includes("://")) return /^[a-z][a-z0-9+.-]*:\/\/[^/?#]*@/i.test(text);
  return text.replace(/^\[[^\]]*\]/, "").split(":").length > 2;
}

/** `host:port` of an account exit, for places too narrow for the whole value. */
export function proxyEndpoint(proxy: string) {
  return /^(\[[^\]]*\]|[^:]*)(:\d+)?/.exec(proxy.trim())?.[0] ?? "";
}

/**
 * What to show for the top-up. The two numbers are in Muse's own unit, so they are
 * only shown as a ratio; the amount in tokens comes from the label Muse words itself.
 */
export function topupText(quota: Pick<MuseQuota, "topup_balance" | "topup_total" | "topup_label">) {
  const { topup_balance: balance, topup_total: total } = quota;
  const label = quota.topup_label?.trim() ?? "";
  if (balance !== null && total !== null && total > 0) {
    const percent = Math.min(100, Math.max(0, (balance / total) * 100));
    const shown = percent > 0 && percent < 0.1 ? "<0.1%" : `${Number(percent.toFixed(1))}%`;
    return { value: `剩余 ${shown}`, detail: label };
  }
  if (label) return { value: label, detail: "" };
  if (balance !== null) return { value: balance.toLocaleString("zh-CN"), detail: "原始值" };
  return null;
}

export function fileSize(bytes: number) {
  return bytes < 1024
    ? `${bytes} B`
    : bytes < 1024 * 1024
      ? `${(bytes / 1024).toFixed(1)} KB`
      : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
