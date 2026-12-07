/**
 * trinity-enterprise#1512 — an agent's run limits over MCP.
 *
 * `get_agent_run_limits` reads the `run_limits` block of
 * GET /api/agents/{name}/guardrails (value and source per limit, the runtime,
 * whether it enforces turn limits) and nothing else of that answer: the deny
 * lists stay off this tool. Any key that may reach the agent reads it (policy
 * `enforce` on `agent_name`).
 *
 * `set_agent_run_limits` writes PUT /api/agents/{name}/run-limits, which
 * changes the three limits and keeps every other guardrail (PUT /guardrails
 * would replace them all). It sends only the limits named in the call. The
 * route's gate is the guardrails one; the tool is listed to a person's own
 * user key only.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createAgentTools } from "./agents.js";
import { TrinityClient } from "../client.js";
import { TOOL_ACCESS_POLICY, HUMAN_ONLY_POLICY_OWNER } from "../access.js";
import type { McpAuthContext } from "../types.js";

type Exec = (p: Record<string, unknown>, c?: { session?: McpAuthContext }) => Promise<string>;
type Call = { method: string; path: string; body?: unknown };

const RUN_LIMITS = {
  limits: {
    max_turns_task: { value: 400, source: "set_by_hand" },
    max_turns_chat: { value: 200, source: "default" },
    execution_timeout_sec: { value: 7200, source: "declared" },
  },
  runtime: "claude-code",
  turn_limit_enforced: true,
  note: null,
};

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
  const tools = createAgentTools(client, false) as unknown as Record<string, { execute: Exec }>;
  const out = JSON.parse(await tools[tool].execute(params, userCtx)) as Record<string, unknown>;
  return { out, calls };
}

function toolNamed(name: string) {
  const tools = createAgentTools(new TrinityClient("http://x"), true) as unknown as Record<
    string, { name: string; description: string; canAccess?: (a: unknown) => boolean }>;
  const t = Object.values(tools).find((x) => x.name === name);
  assert.ok(t, `${name} is not registered`);
  return t!;
}

describe("trinity-enterprise#1512 get_agent_run_limits", () => {
  it("reads the guardrails route and answers the run limits only", async () => {
    const { out, calls } = await run("getAgentRunLimits", () => ({
      agent_name: "alpha",
      guardrails: { extra_bash_deny: ["secret-pattern"] },
      run_limits: RUN_LIMITS,
    }), { agent_name: "alpha" });
    assert.deepEqual(calls.map((c) => `${c.method} ${c.path}`), ["GET /api/agents/alpha/guardrails"]);
    assert.equal(out.agent_name, "alpha");
    assert.deepEqual(out.limits, RUN_LIMITS.limits);
    assert.equal(out.turn_limit_enforced, true);
    assert.equal(JSON.stringify(out).includes("secret-pattern"), false, "the deny lists leaked into the answer");
  });

  it("passes a no-turn-cap runtime's note through", async () => {
    const note = "This agent runs on Gemini, which has no turn limit: ...";
    const { out } = await run("getAgentRunLimits", () => ({
      agent_name: "g", guardrails: {},
      run_limits: { ...RUN_LIMITS, runtime: "gemini", turn_limit_enforced: false, note },
    }), { agent_name: "g" });
    assert.equal(out.turn_limit_enforced, false);
    assert.equal(out.note, note);
  });

  it("is checked against the caller's reach on agent_name", () => {
    assert.deepEqual(TOOL_ACCESS_POLICY.get_agent_run_limits, { kind: "enforce", param: "agent_name" });
    assert.equal(toolNamed("get_agent_run_limits").canAccess, undefined);
  });
});

describe("trinity-enterprise#1512 set_agent_run_limits", () => {
  it("writes the narrow route with only the limits named", async () => {
    const { out, calls } = await run("setAgentRunLimits", () => ({
      agent_name: "alpha", restart_required: true, message: "Run limits updated.", run_limits: RUN_LIMITS,
    }), { agent_name: "alpha", max_turns_task: 400 });
    assert.deepEqual(calls, [{ method: "PUT", path: "/api/agents/alpha/run-limits", body: { max_turns_task: 400 } }]);
    assert.equal(out.restart_required, true);
    assert.deepEqual((out.run_limits as typeof RUN_LIMITS).limits, RUN_LIMITS.limits);
  });

  it("never calls PUT /guardrails, which would replace every other guardrail", async () => {
    const { calls } = await run("setAgentRunLimits", () => ({}),
      { agent_name: "alpha", max_turns_chat: 300, execution_timeout_sec: 3600 });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].path, "/api/agents/alpha/run-limits");
    assert.deepEqual(calls[0].body, { max_turns_chat: 300, execution_timeout_sec: 3600 });
  });

  it("is listed to a person's own user key only", () => {
    const t = toolNamed("set_agent_run_limits");
    assert.ok(t.canAccess, "set_agent_run_limits has no canAccess");
    assert.equal(t.canAccess!({ scope: "user" }), true);
    for (const scope of ["agent", "system", "connector", "ops", undefined]) {
      assert.equal(t.canAccess!({ scope }), false, `listed to a ${scope} key`);
    }
    assert.deepEqual(TOOL_ACCESS_POLICY.set_agent_run_limits, { kind: "baselined", owner: HUMAN_ONLY_POLICY_OWNER.person });
  });

  it("says a turn limit below the platform default is raised, not refused", () => {
    const d = toolNamed("set_agent_run_limits").description;
    assert.match(d, /never set below the platform default of 200/);
    assert.match(d, /raised to 200/);
  });

  it("passes the backend's report of a raised turn limit through", async () => {
    const raised = [{ field: "max_turns_task", declared: 120, applied: 200 }];
    const { out } = await run("setAgentRunLimits", () => ({
      agent_name: "alpha", restart_required: true, message: "… max_turns_task 120 → 200.", raised, run_limits: RUN_LIMITS,
    }), { agent_name: "alpha", max_turns_task: 120 });
    assert.deepEqual(out.raised, raised);
  });
});
