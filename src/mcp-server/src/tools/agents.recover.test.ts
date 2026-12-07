/**
 * trinity-enterprise#1486 — a person's key brings a deleted agent back over MCP.
 *
 * `recover_agent` recovers the agent through the admin recovery route (#834), starts it (start rebuilds the
 * container from the kept workspace, #1559) and reads it back; past the purge date it says so instead of
 * claiming anything. `list_deleted_agents` shows what can still come back and until when. Both are an
 * admin's, so agent sessions are not shown them.
 *
 * Drives the real tool execute() with a fake TrinityClient.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createAgentTools } from "./agents.js";
import { ApiError, type TrinityClient } from "../client.js";

type Tool = { name: string; canAccess?: (auth: unknown) => boolean; execute: (a: unknown, c: unknown) => Promise<string> };

function build(held: Set<string>, startFails = false) {
  const calls: string[] = [];
  const live = new Map<string, string>();
  const fake: Partial<TrinityClient> = {
    getBaseUrl: () => "http://localhost:8000",
    listDeletedAgents: async () =>
      [...held].map((n) => ({ agent_name: n, owner_id: 1, created_at: null, deleted_at: "2026-12-04T08:00:00Z",
        purge_eta: "2027-06-02T08:00:00.000000Z" })),
    recoverAgent: async (name: string) => {
      calls.push(`recover:${name}`);
      if (!held.delete(name)) throw new ApiError(404, JSON.stringify({ detail: "not in the soft-deleted set" }));
      live.set(name, "stopped");
      return { message: "recovered", agent_name: name };
    },
    startAgent: async (name: string) => {
      calls.push(`start:${name}`);
      if (startFails) throw new Error("no capacity");
      live.set(name, "running");
      return { message: `Agent ${name} started` } as never;
    },
    getAgent: async (name: string) => {
      calls.push(`get:${name}`);
      if (!live.has(name)) throw new ApiError(404, "{}");
      return { name, status: live.get(name) } as never;
    },
  };
  const all = createAgentTools(fake as TrinityClient, false) as unknown as Record<string, Tool>;
  const byName = Object.fromEntries(Object.values(all).map((t) => [t.name, t])) as Record<string, Tool>;
  return { byName, calls };
}

describe("trinity-enterprise#1486 recover_agent / list_deleted_agents", () => {
  it("recovers, starts and reads the agent back", async () => {
    const { byName, calls } = build(new Set(["agent-builder"]));
    const out = await byName.recover_agent.execute({ name: "agent-builder" }, undefined);
    assert.deepEqual(calls, ["recover:agent-builder", "start:agent-builder", "get:agent-builder"]);
    assert.match(out, /^Recovered agent-builder: its files, schedules and settings are back\./);
    assert.match(out, /Read back: agent-builder is in the agent list, status running\./);
  });

  it("a recovered agent that cannot start is still read back, stopped, and the answer says so", async () => {
    const { byName } = build(new Set(["scout"]), true);
    const out = await byName.recover_agent.execute({ name: "scout" }, undefined);
    assert.match(out, /could not be started \(no capacity\)/);
    assert.match(out, /Read back: scout is in the agent list, status stopped\./);
  });

  it("past the purge date (not held) it says so and starts nothing", async () => {
    const { byName, calls } = build(new Set());
    const out = await byName.recover_agent.execute({ name: "gone" }, undefined);
    assert.deepEqual(calls, ["recover:gone"]);
    assert.match(out, /^Not recovered: this instance does not hold a deleted agent named 'gone'/);
    assert.match(out, /past its purge date/);
  });

  it("lists what can still come back, with its purge date", async () => {
    const { byName } = build(new Set(["scout"]));
    const rows = JSON.parse(await byName.list_deleted_agents.execute({}, undefined));
    assert.deepEqual(rows, [{ name: "scout", deleted_at: "2026-12-04T08:00:00Z", purge_eta: "2027-06-02T08:00:00.000000Z" }]);
  });

  it("is shown to user and system keys only", () => {
    const { byName } = build(new Set());
    for (const tool of ["recover_agent", "list_deleted_agents"]) {
      for (const scope of ["user", "system"]) assert.equal(byName[tool].canAccess!({ scope }), true, `${tool} ${scope}`);
      for (const auth of [{ scope: "agent" }, { scope: "connector" }, { scope: "some_future_tier" }, {}, null]) {
        assert.equal(byName[tool].canAccess!(auth), false, `${tool} ${JSON.stringify(auth)}`);
      }
    }
  });
});
