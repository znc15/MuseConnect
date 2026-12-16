import test from "node:test";
import assert from "node:assert/strict";
import {
  FAILOVER_STRATEGIES, failoverChanged, normalizeFailover, parseQuotaThreshold, togglePoolMember,
} from "../src/lib/failover.ts";
import { backupDownloadPath } from "../src/lib/api.ts";

test("normalizes failover policy defaults and invalid fields", () => {
  assert.deepEqual(normalizeFailover(undefined), {
    enabled: false, strategy: "priority", pool: [], quota_threshold_percent: 95,
  });
  assert.deepEqual(normalizeFailover({
    enabled: true, strategy: "least_used", pool: ["a", "a", "b"], quota_threshold_percent: 80,
  }), {
    enabled: true, strategy: "least_used", pool: ["a", "b"], quota_threshold_percent: 80,
  });
  assert.equal(FAILOVER_STRATEGIES.length, 3);
  assert.equal(normalizeFailover({ strategy: "unknown", quota_threshold_percent: 120 }).strategy, "priority");
  assert.equal(normalizeFailover({ quota_threshold_percent: 120 }).quota_threshold_percent, 95);
});

test("validates quota thresholds and edits the account pool", () => {
  assert.equal(parseQuotaThreshold(" 95 "), 95);
  assert.equal(parseQuotaThreshold("1.5"), 1.5);
  for (const value of ["", "0", "100.1", "nan", "abc"]) assert.equal(parseQuotaThreshold(value), null);
  assert.deepEqual(togglePoolMember(["a"], "b", true), ["a", "b"]);
  assert.deepEqual(togglePoolMember(["a", "b"], "a", true), ["a", "b"]);
  assert.deepEqual(togglePoolMember(["a", "b"], "a", false), ["b"]);
});

test("detects failover changes including pool order", () => {
  const saved = { enabled: true, strategy: "round_robin", pool: ["a", "b"], quota_threshold_percent: 90 };
  assert.equal(failoverChanged(saved, { ...saved, pool: ["a", "b"] }), false);
  assert.equal(failoverChanged(saved, { ...saved, pool: ["b", "a"] }), true);
  assert.equal(failoverChanged(saved, { ...saved, strategy: "priority" }), true);
  assert.equal(failoverChanged(saved, { ...saved, quota_threshold_percent: 91 }), true);
});

test("builds backup download paths with encoded one-time tickets", () => {
  assert.equal(
    backupDownloadPath("a b.zip", "ticket/+="),
    "/api/system/backups/a%20b.zip/download?ticket=ticket%2F%2B%3D",
  );
  assert.equal(backupDownloadPath("backup.zip"), "/api/system/backups/backup.zip/download");
});
