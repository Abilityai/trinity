/**
 * trinity-enterprise#707 — sync health on the monitoring MCP tools.
 *
 * Pins:
 *   - get_fleet_health passes each agent's `sync` block (or null), the fleet
 *     `sync_summary`, and the `issues` strings (the red-sync recommendation
 *     lives there) through, next to the pre-#707 `issues_count`.
 *   - get_fleet_sync_audit exists, reads GET /api/fleet/sync-audit through the
 *     caller's own key, and returns the backend's audit unchanged.
 *   - its access-policy row is `none` (no agent target; the backend scopes the
 *     rows to the key owner's accessible agents — decision D12).
 *
 * Drives the real tool execute() with a fake TrinityClient (requireApiKey=false
 * → getClient() returns the fake directly, the git.test.ts seam).
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createMonitoringTools } from "./monitoring.js";
import { TOOL_ACCESS_POLICY } from "../access.js";
import type { TrinityClient } from "../client.js";

const RED_SYNC = {
  binding: "agent",
  auto_sync_enabled: false,
  ahead: 7,
  behind: 0,
  dirty_files: 12,
  last_successful_push_at: "2026-09-26T09:30:00.000000Z",
  divergence_age_s: 93600,
  state: "red",
  reason: "diverged 0 behind / 7 ahead for 26h",
  recommendation: "enable auto-sync",
  frozen: true,
};

const SYNC_SUMMARY = {
  git_bound: 1, diverged: 1, frozen: 1, auto_sync_off: 1, dirty: 1, red: 1, yellow: 0,
};

const FLEET = {
  enabled: true,
  last_check_at: "2026-09-27T10:00:00Z",
  summary: { total_agents: 2, healthy: 1, degraded: 0, unhealthy: 0, critical: 0, unknown: 1 },
  agents: [
    {
      name: "alpha",
      status: "healthy",
      docker_status: "running",
      network_reachable: true,
      last_check_at: "2026-09-27T10:00:00Z",
      issues: ["sync: diverged 0 behind / 7 ahead for 26h — enable auto-sync"],
      sync: RED_SYNC,
    },
    { name: "bravo", status: "unknown", issues: ["No health check data"], sync: null },
  ],
  sync_summary: SYNC_SUMMARY,
};

const AUDIT = {
  agents: [
    {
      name: "alpha",
      branch: "trinity/alpha/x",
      unpushed_commits: 7,
      dirty_tree: true,
      duplicate_binding: false,
      ahead: 7,
      behind: 0,
      dirty_files: 12,
      state: "red",
      reason: "diverged 0 behind / 7 ahead for 26h",
      recommendation: "enable auto-sync",
      frozen: true,
    },
  ],
  summary: { total: 1, in_sync: 0, ahead: 1, dirty: 1, duplicate_bindings: 0, diverged: 1, frozen: 1, auto_sync_off: 1, red: 1 },
};

function tools(overrides: Partial<TrinityClient> = {}, calls: string[] = []) {
  const fake: Partial<TrinityClient> = {
    getBaseUrl: () => "http://localhost:8000",
    getFleetHealth: async () => {
      calls.push("getFleetHealth");
      return FLEET as any;
    },
    getFleetSyncAudit: async () => {
      calls.push("getFleetSyncAudit");
      return AUDIT as any;
    },
    ...overrides,
  };
  return createMonitoringTools(fake as unknown as TrinityClient, false);
}

describe("ent#707 get_fleet_health carries sync health", () => {
  it("passes the sync block, the issues and the fleet totals through", async () => {
    const out = JSON.parse(await (tools().getFleetHealth.execute as any)({}, {}));
    assert.equal(out.success, true);
    assert.deepEqual(out.sync_summary, SYNC_SUMMARY);
    const alpha = out.agents.find((a: any) => a.name === "alpha");
    assert.deepEqual(alpha.sync, RED_SYNC);
    assert.deepEqual(alpha.issues, [
      "sync: diverged 0 behind / 7 ahead for 26h — enable auto-sync",
    ]);
    assert.equal(alpha.issues_count, 1); // the pre-#707 key is kept
    assert.equal(alpha.status, "healthy"); // sync never moves status
  });

  it("an agent with no git binding says sync: null, not an absent key", async () => {
    const out = JSON.parse(await (tools().getFleetHealth.execute as any)({}, {}));
    const bravo = out.agents.find((a: any) => a.name === "bravo");
    assert.ok(Object.prototype.hasOwnProperty.call(bravo, "sync"));
    assert.equal(bravo.sync, null);
  });

  it("#3950: passes the staleness bound through, null from an older backend", async () => {
    const fresh = { ...FLEET, stale_after_seconds: 90 };
    const out = JSON.parse(
      await (tools({ getFleetHealth: async () => fresh as any }).getFleetHealth.execute as any)({}, {}),
    );
    assert.equal(out.stale_after_seconds, 90);
    const legacy = JSON.parse(await (tools().getFleetHealth.execute as any)({}, {}));
    assert.ok(Object.prototype.hasOwnProperty.call(legacy, "stale_after_seconds"));
    assert.equal(legacy.stale_after_seconds, null);
  });

  it("an older backend without the fields yields null, never undefined", async () => {
    const legacy = {
      ...FLEET,
      sync_summary: undefined,
      agents: [{ name: "alpha", status: "healthy", issues: [] }],
    };
    const out = JSON.parse(
      await (tools({ getFleetHealth: async () => legacy as any }).getFleetHealth.execute as any)({}, {}),
    );
    assert.equal(out.sync_summary, null);
    assert.equal(out.agents[0].sync, null);
    assert.deepEqual(out.agents[0].issues, []);
  });
});

const OFF_NOTICE =
  "Monitoring is off (new installs start with it off), so agents are not checked" +
  " on a schedule. An admin can turn it on in Operations › Health.";

describe("#4893 the monitoring tools say when monitoring is off", () => {
  it("get_fleet_health passes monitoring_notice through, null from an older backend", async () => {
    const off = { ...FLEET, enabled: false, monitoring_notice: OFF_NOTICE };
    const out = JSON.parse(
      await (tools({ getFleetHealth: async () => off as any }).getFleetHealth.execute as any)({}, {}),
    );
    assert.equal(out.enabled, false);
    assert.equal(out.monitoring_notice, OFF_NOTICE);
    const legacy = JSON.parse(await (tools().getFleetHealth.execute as any)({}, {}));
    assert.ok(Object.prototype.hasOwnProperty.call(legacy, "monitoring_notice"));
    assert.equal(legacy.monitoring_notice, null);
  });

  it("get_fleet_health passes each agent's reading_note through, null when absent", async () => {
    const note = "Last checked 3d ago (reported healthy). Monitoring is off, so this reading is not refreshed.";
    const off = {
      ...FLEET, enabled: false, monitoring_notice: OFF_NOTICE,
      agents: [{ name: "alpha", status: "healthy", issues: [], reading_note: note }],
    };
    const out = JSON.parse(
      await (tools({ getFleetHealth: async () => off as any }).getFleetHealth.execute as any)({}, {}),
    );
    assert.equal(out.agents[0].reading_note, note);
    assert.equal(out.agents[0].issues_count, 0); // the note is not an issue
    const legacy = JSON.parse(await (tools().getFleetHealth.execute as any)({}, {}));
    assert.ok(Object.prototype.hasOwnProperty.call(legacy.agents[0], "reading_note"));
    assert.equal(legacy.agents[0].reading_note, null);
  });

  it("get_agent_health passes monitoring_enabled and monitoring_notice through", async () => {
    const detail = {
      agent_name: "alpha", aggregate_status: "healthy", last_check_at: "2026-09-27T10:00:00Z",
      stale_after_seconds: null, issues: [], recent_alerts: [],
      monitoring_enabled: false, monitoring_notice: OFF_NOTICE,
      reading_note: "Last checked 3d ago (reported healthy). Monitoring is off, so this reading is not refreshed.",
    };
    const run = (body: any) => (tools({ getAgentHealth: async () => body }).getAgentHealth.execute as any)(
      { agent_name: "alpha" }, {});
    const out = JSON.parse(await run(detail));
    assert.equal(out.monitoring_enabled, false);
    assert.equal(out.monitoring_notice, OFF_NOTICE);
    assert.equal(out.aggregate_status, "healthy");
    assert.equal(out.reading_note, detail.reading_note);
    const { monitoring_enabled: _e, monitoring_notice: _n, reading_note: _r, ...older } = detail;
    const legacy = JSON.parse(await run(older));
    assert.ok(Object.prototype.hasOwnProperty.call(legacy, "monitoring_enabled"));
    assert.equal(legacy.monitoring_enabled, null);
    assert.equal(legacy.monitoring_notice, null);
    assert.equal(legacy.reading_note, null);
  });

  it("get_agent_health passes the checks behind the 24h figures through, null when absent", async () => {
    const detail = {
      agent_name: "alpha", aggregate_status: "healthy", issues: [], recent_alerts: [],
      uptime_percent_24h: 100, avg_latency_24h_ms: 18, checks_24h: 3, latency_samples_24h: 2,
    };
    const run = (body: any) => (tools({ getAgentHealth: async () => body }).getAgentHealth.execute as any)(
      { agent_name: "alpha" }, {});
    const out = JSON.parse(await run(detail));
    assert.deepEqual([out.checks_24h, out.latency_samples_24h], [3, 2]);
    const { checks_24h: _c, latency_samples_24h: _l, ...older } = detail;
    const legacy = JSON.parse(await run(older));
    assert.deepEqual([legacy.checks_24h, legacy.latency_samples_24h], [null, null]);
  });

  it("trigger_health_check passes monitoring_notice through", async () => {
    const result = {
      agent_name: "alpha", aggregate_status: "healthy", last_check_at: "2026-09-27T10:00:00Z",
      issues: [], monitoring_enabled: false, monitoring_notice: OFF_NOTICE,
    };
    const tool = tools({ triggerAgentHealthCheck: async () => result as any }).triggerHealthCheck;
    const out = JSON.parse(await (tool.execute as any)({ agent_name: "alpha" }, {}));
    assert.equal(out.monitoring_notice, OFF_NOTICE);
    assert.doesNotMatch(tool.description, /Admin only/);
  });
});

describe("ent#707 get_fleet_sync_audit", () => {
  it("is registered in the monitoring group with no parameters", () => {
    const tool = (tools() as any).getFleetSyncAudit;
    assert.ok(tool, "getFleetSyncAudit is missing from createMonitoringTools");
    assert.equal(tool.name, "get_fleet_sync_audit");
    assert.deepEqual(Object.keys(tool.parameters.shape), []);
  });

  it("returns the backend audit unchanged", async () => {
    const calls: string[] = [];
    const out = JSON.parse(await ((tools({}, calls) as any).getFleetSyncAudit.execute)({}, {}));
    assert.deepEqual(calls, ["getFleetSyncAudit"]);
    assert.equal(out.success, true);
    assert.deepEqual(out.agents, AUDIT.agents);
    assert.deepEqual(out.summary, AUDIT.summary);
  });

  it("a backend failure is a structured error, not a throw", async () => {
    const failing = tools({
      getFleetSyncAudit: async () => {
        throw new Error("API error (503): Service Unavailable");
      },
    }) as any;
    const out = JSON.parse(await failing.getFleetSyncAudit.execute({}, {}));
    assert.equal(out.success, false);
    assert.match(out.error, /503/);
  });

  it("its access row is `none`: no agent target, the backend scopes the rows (D12)", () => {
    const row = TOOL_ACCESS_POLICY.get_fleet_sync_audit as { kind: string; why?: string };
    assert.ok(row, "get_fleet_sync_audit has no TOOL_ACCESS_POLICY row");
    assert.equal(row.kind, "none");
    assert.match(row.why ?? "", /accessible_agent_names/);
  });
});
