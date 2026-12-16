import type { FailoverPolicy, FailoverStrategy } from "./contracts";

export const FAILOVER_STRATEGIES: ReadonlyArray<{ value: FailoverStrategy; label: string }> = [
  { value: "priority", label: "按账号池顺序" },
  { value: "least_used", label: "最低已用额度优先" },
  { value: "round_robin", label: "轮询调度" },
];

export function normalizeFailover(value: FailoverPolicy | undefined): FailoverPolicy {
  return {
    enabled: value?.enabled === true,
    strategy: FAILOVER_STRATEGIES.some((item) => item.value === value?.strategy)
      ? value!.strategy
      : "priority",
    pool: Array.isArray(value?.pool) ? [...new Set(value.pool)] : [],
    quota_threshold_percent:
      typeof value?.quota_threshold_percent === "number"
      && Number.isFinite(value.quota_threshold_percent)
      && value.quota_threshold_percent >= 1
      && value.quota_threshold_percent <= 100
        ? value.quota_threshold_percent
        : 95,
  };
}

export function parseQuotaThreshold(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const value = Number(trimmed);
  return Number.isFinite(value) && value >= 1 && value <= 100 ? value : null;
}

export function togglePoolMember(pool: string[], accountId: string, checked: boolean): string[] {
  if (checked) return pool.includes(accountId) ? pool : [...pool, accountId];
  return pool.filter((id) => id !== accountId);
}

export function failoverChanged(saved: FailoverPolicy, current: FailoverPolicy): boolean {
  return saved.enabled !== current.enabled
    || saved.strategy !== current.strategy
    || saved.quota_threshold_percent !== current.quota_threshold_percent
    || saved.pool.join("\u0000") !== current.pool.join("\u0000");
}
