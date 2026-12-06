/**
 * ADDON-002 §f — the add-on tool pair: agent keys only, ids checked before the
 * request, the path built from the ids, and the backend's answer relayed.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createAddonTools } from "./addon_tools.js";
import { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";

const AGENT_CTX = { userId: "admin", userEmail: "a@example.com", keyName: "k", scope: "agent", agentName: "worker", mcpApiKey: "trinity_mcp_x" } as McpAuthContext;
const USER_CTX = { userId: "admin", userEmail: "a@example.com", keyName: "k", scope: "user", mcpApiKey: "trinity_mcp_x" } as McpAuthContext;

function withCalls() {
  const calls: Array<{ method: string; path: string; body: unknown }> = [];
  const original = TrinityClient.prototype.request;
  TrinityClient.prototype.request = async function (method: string, path: string, body?: unknown) {
    calls.push({ method, path, body });
    if (method === "GET") return { tools: [{ addon: "guard", name: "run_query" }] } as never;
    return { ok: false, error: "not on this agent's allowlist" } as never;
  } as typeof original;
  return { calls, restore: () => { TrinityClient.prototype.request = original; } };
}

describe("add-on tools", () => {
  const tools = createAddonTools(new TrinityClient("http://backend:8000"), true);

  it("refuses a non-agent key without calling the backend", async () => {
    const h = withCalls();
    try {
      const out = JSON.parse(await tools.listAddonTools.execute({}, { session: USER_CTX }));
      assert.equal(out.success, false);
      assert.equal(h.calls.length, 0);
    } finally { h.restore(); }
  });

  it("lists through GET /api/addon-tools", async () => {
    const h = withCalls();
    try {
      const out = JSON.parse(await tools.listAddonTools.execute({}, { session: AGENT_CTX }));
      assert.equal(out.success, true);
      assert.deepEqual(h.calls[0], { method: "GET", path: "/api/addon-tools", body: undefined });
    } finally { h.restore(); }
  });

  it("calls with the ids in the path and relays a refusal", async () => {
    const h = withCalls();
    try {
      const out = JSON.parse(await tools.callAddonTool.execute(
        { addon: "guard", tool: "run_query", arguments: { action: "count" } }, { session: AGENT_CTX }));
      assert.equal(out.ok, false);
      assert.equal(out.error, "not on this agent's allowlist");
      assert.deepEqual(h.calls[0], { method: "POST", path: "/api/addon-tools/guard/run_query", body: { arguments: { action: "count" } } });
    } finally { h.restore(); }
  });

  it("refuses ids that are not ids", async () => {
    const h = withCalls();
    try {
      const out = JSON.parse(await tools.callAddonTool.execute({ addon: "../x", tool: "run_query" }, { session: AGENT_CTX }));
      assert.equal(out.success, false);
      assert.equal(h.calls.length, 0);
    } finally { h.restore(); }
  });
});
