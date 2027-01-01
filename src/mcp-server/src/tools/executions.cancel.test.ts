/**
 * trinity-enterprise#1480 — `cancel_execution` ends ONE run over MCP; the agent keeps running.
 *
 * The owner's agent (and the assistant on its behalf) could see a stuck run but the only
 * MCP lever was `stop_agent`, which restarts the whole container. This file drives the real
 * tool against a fake client: it calls the terminate route for exactly that agent and id,
 * reads the run back, and answers what was ended — or names why not (already finished,
 * not found / not yours, agent not running). The reach rule is the backend's (ent#1480
 * route change: an agent key only on itself or an agent it spawned), so the tool's
 * policy row is `baselined` and the backend's uniform 404 becomes a readable answer.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createExecutionTools } from "./executions.js";
import { ApiError, TrinityClient } from "../client.js";
import { TOOL_ACCESS_POLICY, policyFor } from "../access.js";
import type { McpAuthContext } from "../types.js";

type Row = { id: string; agent_name: string; status: string; completed_at?: string | null };

function makeFake(opts: { terminate?: unknown | ApiError; rows?: Row[] }) {
  const calls: Array<[string, ...string[]]> = [];
  const rows = new Map((opts.rows ?? []).map((r) => [r.id, { ...r }]));
  const fake: Partial<TrinityClient> = {
    getBaseUrl: () => "http://localhost:8000",
    terminateExecution: async (agent: string, id: string) => {
      calls.push(["terminate", agent, id]);
      if (opts.terminate instanceof ApiError) throw opts.terminate;
      const row = rows.get(id);
      if (row) row.status = "cancelled";      // the backend's CANCELLED CAS
      return opts.terminate as any;
    },
    getExecution: async (agent: string, id: string) => {
      calls.push(["read", agent, id]);
      const row = rows.get(id);
      if (!row || row.agent_name !== agent) throw new ApiError(404, JSON.stringify({ detail: "Execution not found" }));
      return row as any;
    },
  };
  return { fake: fake as TrinityClient, calls };
}

const session = (scope: string, agentName?: string) => ({
  session: { scope, agentName, userId: "owner", keyId: "k1", keyName: "kn" } as unknown as McpAuthContext,
});
const tool = (fake: TrinityClient) => createExecutionTools(fake, false).cancelExecution;
const ARGS = { agent_name: "studio-planner", execution_id: "e-1" };

describe("cancel_execution — ends one run and reads it back", () => {
  it("ends a running run, calls terminate for exactly that agent and id, and reads back cancelled", async () => {
    const { fake, calls } = makeFake({
      terminate: { status: "terminated", execution_id: "e-1" },
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "running" }],
    });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.deepEqual(calls, [["terminate", "studio-planner", "e-1"], ["read", "studio-planner", "e-1"]]);
    assert.equal(out.ended, true);
    assert.equal(out.outcome, "terminated");
    assert.equal(out.status, "cancelled");
    assert.equal(out.still_running, false);
    assert.equal(out.agent_keeps_running, true);
    assert.match(out.message, /e-1/);
  });

  it("withdraws a queued run that has not started", async () => {
    const { fake } = makeFake({
      terminate: { status: "cancelled_while_queued", execution_id: "e-1" },
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "queued" }],
    });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.ended, true);
    assert.equal(out.outcome, "cancelled_while_queued");
    assert.equal(out.status, "cancelled");
    assert.match(out.message, /had not started/);
  });

  it("names a run that had already finished, with its real status", async () => {
    const { fake } = makeFake({
      terminate: { status: "already_finished", execution_id: "e-1" },
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "success" }],
    });
    // already_finished does not win the CAS: the row keeps its real terminal.
    (fake as any).terminateExecution = async () => ({ status: "already_finished", execution_id: "e-1" });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "already_finished");
    assert.equal(out.status, "success");
  });

  it("a 404 on a run that is readable and finished is already_finished, not not_found", async () => {
    const { fake } = makeFake({
      terminate: new ApiError(404, JSON.stringify({ detail: "Execution not found in agent" })),
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "failed" }],
    });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "already_finished");
    assert.equal(out.status, "failed");
  });

  it("a scheduled run waiting on its retry is ended, and says its retry will not run", async () => {
    const { fake } = makeFake({
      terminate: { status: "cancelled_pending_retry", execution_id: "e-1" },
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "pending_retry" }],
    });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.ended, true);
    assert.equal(out.outcome, "cancelled_pending_retry");
    assert.equal(out.status, "cancelled");
    assert.equal(out.still_running, false);
    assert.match(out.message, /retry will not run/);
  });

  it("a pending_retry row behind a 404 is never already_finished", async () => {
    // The scheduler already took the retry: the row still reads pending_retry,
    // the agent does not know the id, and the work is the retry's own run.
    const { fake } = makeFake({
      terminate: new ApiError(404, JSON.stringify({ detail: "Execution not found in agent" })),
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "pending_retry" }],
    });
    const ctx: any = session("user");
    const out = JSON.parse(await tool(fake).execute(ARGS, ctx));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "not_endable");
    assert.equal(out.status, "pending_retry");
    assert.doesNotMatch(out.message, /already finished/);
    assert.equal(ctx.outcome?.kind, "failed");
  });

  it("an agent's already_finished over a pending_retry row is not_endable", async () => {
    const { fake } = makeFake({ rows: [{ id: "e-1", agent_name: "studio-planner", status: "pending_retry" }] });
    (fake as any).terminateExecution = async () => ({ status: "already_finished", execution_id: "e-1" });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.reason, "not_endable");
    assert.doesNotMatch(out.message, /already finished/);
  });

  it("the live statuses are the real ones: no invented `pending`", async () => {
    const { fake } = makeFake({
      terminate: new ApiError(404, JSON.stringify({ detail: "Execution not found in agent" })),
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "pending" }],
    });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.reason, "already_finished");
  });

  it("an unknown, foreign or not-yours run is one answer: not_found", async () => {
    const { fake } = makeFake({ terminate: new ApiError(404, JSON.stringify({ detail: "Execution not found in agent" })) });
    const ctx: any = session("agent", "some-agent");
    const out = JSON.parse(await tool(fake).execute(ARGS, ctx));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "not_found");
    assert.match(out.message, /not yours|may end/);
    assert.equal(ctx.outcome?.kind, "failed");
  });

  it("a live run the caller may read but not end is not_found, not not_endable (#5129)", async () => {
    // An agent key with only a "may call" edge: the backend refuses with its uniform 404,
    // marked as a refusal; the read-back would admit the caller and show the run live.
    const { fake, calls } = makeFake({
      terminate: new ApiError(
        404,
        JSON.stringify({ detail: "Execution not found in agent" }),
        new Headers({ "X-Trinity-Error-Code": "not_yours" }),
      ),
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "running" }],
    });
    const ctx: any = session("agent", "some-agent");
    const out = JSON.parse(await tool(fake).execute(ARGS, ctx));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "not_found");
    assert.equal(out.status, undefined, "the run's status is not reported to a caller that may not end it");
    assert.deepEqual(calls, [["terminate", "studio-planner", "e-1"]]);
  });

  it("an agent that is not running is named, not reported as ended", async () => {
    const { fake } = makeFake({ terminate: new ApiError(503, JSON.stringify({ detail: "Agent is not running" })) });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "agent_not_running");
  });

  it("a stopped agent with a row still reading running: could not be ended, never 'no run'", async () => {
    const { fake } = makeFake({
      terminate: new ApiError(503, JSON.stringify({ detail: "Agent is not running" })),
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "running" }],
    });
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.ended, false);
    assert.equal(out.reason, "agent_not_running");
    assert.equal(out.status, "running");
    assert.doesNotMatch(out.message, /no run/);
    assert.match(out.message, /could not be ended/);
    assert.match(out.message, /still reads running/);
  });

  it("a read-back that still says running is reported, never hidden", async () => {
    const { fake } = makeFake({
      terminate: { status: "terminated", execution_id: "e-1" },
      rows: [{ id: "e-1", agent_name: "studio-planner", status: "running" }],
    });
    (fake as any).terminateExecution = async () => ({ status: "terminated", execution_id: "e-1" }); // no CAS write
    const out = JSON.parse(await tool(fake).execute(ARGS, session("user")));
    assert.equal(out.status, "running");
    assert.equal(out.still_running, true);
  });
});

describe("cancel_execution — registration", () => {
  it("is registered under a baselined policy that names the backend's owner-tier fence", () => {
    const { fake } = makeFake({});
    const policy = policyFor(tool(fake));
    assert.equal(policy.kind, "baselined");
    assert.match((TOOL_ACCESS_POLICY.cancel_execution as any).owner, /manage=True/);
  });

  it("the real client posts to the terminate route for that agent and id", async () => {
    const real = new TrinityClient("http://localhost:8000");
    const seen: unknown[] = [];
    (real as any).request = async (...a: unknown[]) => { seen.push(a); return { status: "terminated" }; };
    await real.terminateExecution("studio planner", "e/1");
    assert.deepEqual(seen, [["POST", "/api/agents/studio%20planner/executions/e%2F1/terminate"]]);
  });
});
