/**
 * #4902 — the schedule tools say whether a schedule will fire, and an owner can
 * read and set an agent's autonomy over MCP.
 *
 * The backend computes `will_fire` / `held_by` / `will_fire_reason` on every
 * schedule answer and nulls `next_run_at` when the schedule will not fire
 * (`services/schedule_fire_state.py`). create / update / toggle re-shape the
 * backend's answer, so they must carry those fields through; get / list pass
 * the backend row as it is.
 *
 * Autonomy: `get_agent_autonomy` reads GET /api/agents/{name}/autonomy;
 * `set_agent_autonomy` writes PUT on the same route, which is require_person +
 * owner-or-admin on the backend, and is listed to a person's own user key only.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createScheduleTools } from "./schedules.js";
import { TrinityClient } from "../client.js";
import { TOOL_ACCESS_POLICY } from "../access.js";
import type { McpAuthContext } from "../types.js";

const HELD = {
  will_fire: false,
  held_by: "autonomy_off",
  will_fire_reason:
    "This schedule will not fire: the agent's autonomy is off, so no scheduled run starts and none is recorded. " +
    "The agent's owner or an admin can turn autonomy on with the set_agent_autonomy tool or the Autonomy switch " +
    "on the agent's page; the schedule then fires at its next time.",
};

const ROW = {
  id: "s1", agent_name: "alpha", name: "tick", cron_expression: "* * * * *", message: "TICK",
  enabled: true, timezone: "UTC", next_run_at: null, ...HELD,
};

type Exec = (p: Record<string, unknown>, c?: { session?: McpAuthContext }) => Promise<string>;
type Call = { method: string; path: string; body?: unknown };

/** A real TrinityClient whose transport is recorded: the client methods run. */
function recordingClient(reply: (c: Call) => unknown): { client: TrinityClient; calls: Call[] } {
  const calls: Call[] = [];
  const client = new TrinityClient("http://localhost:8000");
  (client as unknown as { request: unknown }).request = async (method: string, path: string, body?: unknown) => {
    const call = { method, path, body };
    calls.push(call);
    return reply(call);
  };
  return { client, calls };
}

const userCtx = { session: { scope: "user", userId: "owner", keyId: "k", keyName: "kn" } as unknown as McpAuthContext };

async function run(tool: string, reply: (c: Call) => unknown, params: Record<string, unknown>) {
  const { client, calls } = recordingClient(reply);
  const tools = createScheduleTools(client, false) as unknown as Record<string, { execute: Exec }>;
  const out = JSON.parse(await tools[tool].execute(params, userCtx)) as Record<string, unknown>;
  return { out, calls };
}

function assertHeld(obj: Record<string, unknown>) {
  assert.equal(obj.will_fire, false);
  assert.equal(obj.held_by, "autonomy_off");
  assert.match(String(obj.will_fire_reason), /autonomy is off/);
  assert.match(String(obj.will_fire_reason), /set_agent_autonomy/);
  assert.equal(obj.next_run_at, null);
}

describe("#4902 schedule answers say whether the schedule will fire", () => {
  it("create_agent_schedule carries the hold", async () => {
    const { out } = await run("createAgentSchedule", () => ROW,
      { agent_name: "alpha", name: "tick", cron_expression: "* * * * *", message: "TICK" });
    assert.equal(out.status, "created");
    assertHeld(out.schedule as Record<string, unknown>);
  });

  it("update_agent_schedule carries the hold", async () => {
    const { out } = await run("updateAgentSchedule", () => ROW,
      { agent_name: "alpha", schedule_id: "s1", message: "TOCK" });
    assertHeld(out.schedule as Record<string, unknown>);
  });

  it("toggle_agent_schedule on carries the hold", async () => {
    const { out } = await run("toggleAgentSchedule",
      () => ({ status: "enabled", schedule_id: "s1", schedule_name: "tick", next_run_at: null, ...HELD }),
      { agent_name: "alpha", schedule_id: "s1", enabled: true });
    assert.equal(out.status, "enabled");
    assertHeld(out);
  });

  it("get_agent_schedule passes the backend's answer through", async () => {
    const { out } = await run("getAgentSchedule", () => ROW, { agent_name: "alpha", schedule_id: "s1" });
    assertHeld(out);
  });

  it("an answer without the fields (an older backend) claims nothing", async () => {
    const { next_run_at, will_fire, held_by, will_fire_reason, ...old } = ROW;
    void next_run_at; void will_fire; void held_by; void will_fire_reason;
    const { out } = await run("createAgentSchedule", () => old,
      { agent_name: "alpha", name: "tick", cron_expression: "* * * * *", message: "TICK" });
    assert.equal("will_fire" in (out.schedule as object), false);
  });
});

describe("#4910 ruling: every fixed, readable hold reaches the caller", () => {
  for (const held_by of ["agent_stopped", "sync_frozen", "workspace_unreachable"]) {
    it(`toggle_agent_schedule on carries held_by ${held_by}`, async () => {
      const reason = `This schedule will not fire: ${held_by}.`;
      const { out } = await run("toggleAgentSchedule",
        () => ({ status: "enabled", schedule_id: "s1", schedule_name: "tick", next_run_at: null,
          will_fire: false, held_by, will_fire_reason: reason }),
        { agent_name: "alpha", schedule_id: "s1", enabled: true });
      assert.equal(out.will_fire, false);
      assert.equal(out.held_by, held_by);
      assert.equal(out.will_fire_reason, reason);
      assert.equal(out.next_run_at, null);
    });
  }

  it("create_agent_schedule carries a not-computed answer as null, never true", async () => {
    const { out } = await run("createAgentSchedule",
      () => ({ ...ROW, will_fire: null, held_by: null, will_fire_reason: "could not be worked out" }),
      { agent_name: "alpha", name: "tick", cron_expression: "* * * * *", message: "TICK" });
    const sched = out.schedule as Record<string, unknown>;
    assert.equal(sched.will_fire, null);
    assert.equal(sched.next_run_at, null);
  });

  it("each schedule tool's description names every hold and what is not predicted", () => {
    const tools = createScheduleTools(new TrinityClient("http://localhost:8000"), false) as unknown as
      Record<string, { description: string }>;
    for (const tool of ["listAgentSchedules", "getAgentSchedule", "createAgentSchedule",
      "updateAgentSchedule", "toggleAgentSchedule"]) {
      const d = tools[tool].description;
      for (const held of ["schedule_disabled", "autonomy_off", "sync_frozen", "workspace_unreachable",
        "agent_stopped"]) {
        assert.ok(d.includes(held), `${tool} does not name ${held}`);
      }
      assert.match(d, /Not predicted/);
      assert.match(d, /readiness/);
      assert.match(d, /pre-check/);
    }
  });
});

describe("#4902 get_agent_autonomy / set_agent_autonomy", () => {
  it("set_agent_autonomy PUTs {enabled} to the agent's autonomy route", async () => {
    const answer = { status: "updated", agent_name: "alpha", autonomy_enabled: true,
      total_schedules: 1, enabled_schedules: 1, message: "Autonomy enabled. 1 of 1 schedule(s) will run" };
    const { out, calls } = await run("setAgentAutonomy", () => answer, { agent_name: "alpha", enabled: true });
    assert.deepEqual(calls, [{ method: "PUT", path: "/api/agents/alpha/autonomy", body: { enabled: true } }]);
    assert.equal(out.autonomy_enabled, true);
  });

  it("get_agent_autonomy GETs the agent's autonomy route", async () => {
    const { out, calls } = await run("getAgentAutonomy",
      () => ({ agent_name: "alpha", autonomy_enabled: false, total_schedules: 1, enabled_schedules: 1 }),
      { agent_name: "alpha" });
    assert.deepEqual(calls.map((c) => [c.method, c.path]), [["GET", "/api/agents/alpha/autonomy"]]);
    assert.equal(out.autonomy_enabled, false);
  });

  it("set_agent_autonomy is listed to a person's user key, never an agent or system key", () => {
    const tools = createScheduleTools(new TrinityClient("http://localhost:8000"), false);
    const canAccess = (tools.setAgentAutonomy as { canAccess: (a: unknown) => boolean }).canAccess;
    assert.equal(canAccess({ scope: "user" }), true);
    assert.equal(canAccess({ scope: "agent", agentName: "alpha" }), false);
    assert.equal(canAccess({ scope: "system" }), false);
    assert.equal(canAccess(null), false);
  });

  it("both tools have an access-policy row", () => {
    assert.ok(TOOL_ACCESS_POLICY.get_agent_autonomy);
    assert.deepEqual(TOOL_ACCESS_POLICY.set_agent_autonomy?.kind, "baselined");
  });
});
