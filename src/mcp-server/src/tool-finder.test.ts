/**
 * abilityai/trinity-enterprise#1859 — the core tool list and the finder, over the
 * real transport.
 *
 * A real `createServer` in key mode, real MCP clients, and a stub backend that
 * answers the key check per key and RECORDS every other request it receives —
 * the side effect a refused call must not have — and every audit row.
 *
 * Keys:
 *   - core:    an agent key the backend marks `tool_list: "core"` (an OpenCode
 *              agent, switch on), with a denied list the test sets;
 *   - claude:  an agent key with no mark (Claude Code, Codex, Gemini, or the
 *              switch off);
 *   - person:  a user key.
 *
 * Each check `call_tool` adds or keeps has a case here that fails when the
 * check is removed: the target's own listing rule, the agent's denied tools
 * from the backend and from its container, `*`, the target's own access gate
 * (the registered copy), its own schema, the finder never calling itself, and
 * the audit row naming the real tool.
 *
 * Runner: node:test → `node --import tsx --test src/*.test.ts`.
 */
import { strict as assert } from "node:assert";
import { after, before, beforeEach, describe, it } from "node:test";
import { createServer as createHttpServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

import { createServer } from "./server.js";
import { CORE_TOOLS, FINDER_TOOLS } from "./tool-finder.js";

const CALLER = "alpha";
const SIBLING = "bravo";
const KEYS = {
  core: "trinity_mcp_core_key",
  claude: "trinity_mcp_claude_key",
  person: "trinity_mcp_person_key",
  // Keys that are not an agent's own, which a backend fault marks core anyway.
  personMarked: "trinity_mcp_person_marked_key",
  systemMarked: "trinity_mcp_system_marked_key",
};

describe("trinity-enterprise#1859 core tool list and finder (real transport)", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  let denied: string[] | undefined = [];
  let permitted: string[] = [];
  let switchOn = true;
  const requests: string[] = [];
  const auditRows: any[] = [];

  before(async () => {
    backend = createHttpServer((req, res) => {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const send = (status: number, payload: unknown) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(payload));
        };
        const url = req.url ?? "";
        const key = String(req.headers.authorization ?? "").replace(/^Bearer /, "");
        if (url === "/api/mcp/validate") {
          const mark = { tool_list: "core", denied_tools: [] as string[] };
          if (key === KEYS.person) {
            return send(200, { valid: true, key_id: "k3", user_id: "owner", key_name: key, scope: "user", user_role: "admin" });
          }
          if (key === KEYS.personMarked) {
            return send(200, { valid: true, key_id: "k4", user_id: "owner", key_name: key, scope: "user", user_role: "admin", ...mark });
          }
          if (key === KEYS.systemMarked) {
            return send(200, { valid: true, key_id: "k5", user_id: "owner", key_name: key, scope: "system", agent_name: "trinity-system", user_role: "admin", ...mark });
          }
          const marked = key === KEYS.core && switchOn ? { tool_list: "core", ...(denied ? { denied_tools: denied } : {}) } : {};
          return send(200, { valid: true, key_id: "k", user_id: "owner", key_name: key, scope: "agent", agent_name: CALLER, user_role: "admin", ...marked });
        }
        if (url === "/api/internal/audit" && req.method === "POST") {
          auditRows.push(JSON.parse(body));
          return send(200, { status: "logged" });
        }
        const reach = url.match(new RegExp(`^/api/agents/${CALLER}/reach/([^/?]+)$`));
        if (reach) return send(200, { reachable: permitted.includes(decodeURIComponent(reach[1])) });
        if (url === "/api/health" || url === "/health") return send(200, {});
        requests.push(`${req.method} ${url}`);
        if (url === "/api/tags") return send(200, [{ tag: "research", count: 2 }]);
        return send(200, { status: "ok" });
      });
    });
    await new Promise<void>((r) => backend.listen(0, "127.0.0.1", () => r()));
    const backendPort = (backend.address() as AddressInfo).port;
    const probe = createHttpServer();
    await new Promise<void>((r) => probe.listen(0, "127.0.0.1", () => r()));
    const mcpPort = (probe.address() as AddressInfo).port;
    await new Promise<void>((r) => probe.close(() => r()));
    const { server } = await createServer({
      trinityApiUrl: `http://127.0.0.1:${backendPort}`,
      requireApiKey: true,
      port: mcpPort,
      internalApiSecret: "test-internal-secret",
    });
    await server.start({ transportType: "httpStream", httpStream: { port: mcpPort, host: "127.0.0.1" } });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
  });

  after(async () => {
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  beforeEach(() => {
    switchOn = true;
    denied = [];
    permitted = [];
    requests.length = 0;
  });

  async function connect(key: string, headers: Record<string, string> = {}) {
    const client = new Client({ name: "t", version: "1.0.0" });
    await client.connect(
      new StreamableHTTPClientTransport(mcpUrl, { requestInit: { headers: { Authorization: `Bearer ${key}`, ...headers } } })
    );
    return client;
  }

  async function call(client: Client, name: string, args: Record<string, unknown>) {
    const out = (await client.callTool({ name, arguments: args })) as any;
    const text = (out.content ?? []).map((c: any) => c.text ?? "").join("");
    return { out, text, json: (() => { try { return JSON.parse(text); } catch { return undefined; } })() };
  }

  async function rowFor(tool: string, since: number) {
    for (let i = 0; i < 100; i++) {
      const row = auditRows.slice(since).find((r) => r.details?.tool === tool);
      if (row) return row;
      await new Promise((r) => setTimeout(r, 10));
    }
    return undefined;
  }

  // -------------------------------------------------------------------------
  // Who is shown what
  // -------------------------------------------------------------------------

  it("a core-list key is shown the core tools and the finder, nothing else", async () => {
    const client = await connect(KEYS.core);
    const names = new Set((await client.listTools()).tools.map((t) => t.name));
    for (const n of names) assert.ok(CORE_TOOLS.has(n) || FINDER_TOOLS.has(n), `${n} is listed to a core-list key`);
    for (const n of FINDER_TOOLS) assert.ok(names.has(n), `${n} is not listed`);
    assert.ok(names.has("chat_with_agent") && names.has("ask_operator"));
    await client.close();
  });

  it("an agent key without the mark and a person's key see the full list and never the finder", async () => {
    for (const key of [KEYS.claude, KEYS.person]) {
      const client = await connect(key);
      const names = new Set((await client.listTools()).tools.map((t) => t.name));
      assert.ok(names.size > 100, `${key}: ${names.size} tools`);
      for (const n of FINDER_TOOLS) assert.ok(!names.has(n), `${n} listed to ${key}`);
      assert.ok(names.has("list_tags"));
      await client.close();
    }
  });

  it("a key that is not an agent's own is never given the core list, even when marked", async () => {
    // Fails with both scope checks removed (server.ts authenticate and
    // isCoreSession): a person's or the system key would lose its tools.
    for (const key of [KEYS.personMarked, KEYS.systemMarked]) {
      const client = await connect(key);
      const names = new Set((await client.listTools()).tools.map((t) => t.name));
      assert.ok(names.size > 100, `${key}: ${names.size} tools`);
      for (const n of FINDER_TOOLS) assert.ok(!names.has(n), `${n} listed to ${key}`);
      await assert.rejects(client.callTool({ name: "call_tool", arguments: { tool: "list_tags" } }));
      await client.close();
    }
    assert.deepEqual(requests, []);
  });

  it("the switch turned off mid-session: the next request shows the full list and the finder is gone", async () => {
    const client = await connect(KEYS.core);
    const before = new Set((await client.listTools()).tools.map((t) => t.name));
    assert.ok(before.has("call_tool") && !before.has("list_tags"));
    switchOn = false; // the backend's next key check carries no mark
    const after = new Set((await client.listTools()).tools.map((t) => t.name));
    assert.ok(after.has("list_tags") && !after.has("call_tool"), `${after.size} tools`);
    await assert.rejects(client.callTool({ name: "call_tool", arguments: { tool: "list_tags" } }));
    await client.close();
  });

  it("a tool outside the core set is not directly callable by a core-list key", async () => {
    const client = await connect(KEYS.core);
    await assert.rejects(client.callTool({ name: "list_tags", arguments: {} }));
    assert.deepEqual(requests, []);
    await client.close();
  });

  it("the finder refuses a key without the mark even if it were called", async () => {
    const client = await connect(KEYS.claude);
    await assert.rejects(client.callTool({ name: "call_tool", arguments: { tool: "list_tags" } }));
    assert.deepEqual(requests, []);
    await client.close();
  });

  // -------------------------------------------------------------------------
  // find_tools
  // -------------------------------------------------------------------------

  it("find_tools finds a tool by what it does and returns its full definition", async () => {
    const client = await connect(KEYS.core);
    const found = (await call(client, "find_tools", { query: "tag agents" })).json;
    assert.ok(found.tools.some((t: any) => t.name === "list_tags"), JSON.stringify(found));
    for (const t of found.tools) assert.ok(t.summary.length <= 140);
    const full = (await call(client, "find_tools", { describe: ["tag_agent"] })).json;
    assert.equal(full.definitions[0].name, "tag_agent");
    assert.ok(full.definitions[0].input_schema.properties.tag, JSON.stringify(full.definitions[0].input_schema));
    await client.close();
  });

  it("find_tools never lists or describes a tool the key would be refused", async () => {
    denied = ["list_tags"];
    const client = await connect(KEYS.core);
    const seen = JSON.stringify((await call(client, "find_tools", { query: "deleted agents rename tags" })).json);
    for (const n of ["list_deleted_agents", "rename_agent", "list_tags", "call_tool", "find_tools"]) {
      assert.ok(!seen.includes(`"${n}"`), `${n} listed: ${seen}`);
    }
    const full = (await call(client, "find_tools", { describe: ["list_deleted_agents", "list_tags", "call_tool"] })).json;
    assert.deepEqual(full.definitions, []);
    assert.equal(full.not_available.length, 3);
    await client.close();
  });

  // -------------------------------------------------------------------------
  // call_tool: the same rules as a direct call
  // -------------------------------------------------------------------------

  it("call_tool runs a tool outside the core set, and the audit row names the real tool", async () => {
    const client = await connect(KEYS.core);
    const since = auditRows.length;
    const r = await call(client, "call_tool", { tool: "list_tags", arguments: {} });
    assert.ok(r.text.includes("research"), r.text);
    assert.deepEqual(requests, ["GET /api/tags"]);
    const row = await rowFor("list_tags", since);
    assert.ok(row, "no audit row for list_tags");
    assert.equal(row.details.success, true);
    await client.close();
  });

  it("the target's own listing rule holds: a tool hidden from agent keys is refused", async () => {
    const client = await connect(KEYS.core);
    for (const tool of ["list_deleted_agents", "rename_agent"]) {
      const r = await call(client, "call_tool", { tool, arguments: { name: SIBLING, new_name: "x" } });
      assert.equal(r.json.success, false, r.text);
      assert.match(r.json.error, /not available to you/);
    }
    assert.deepEqual(requests, []);
    await client.close();
  });

  it("a tool the backend lists as denied for the agent is refused, and the row names it", async () => {
    denied = ["list_tags"];
    const client = await connect(KEYS.core);
    const since = auditRows.length;
    const r = await call(client, "call_tool", { tool: "list_tags", arguments: {} });
    assert.equal(r.json.success, false);
    assert.match(r.json.error, /turned off for this agent/);
    assert.deepEqual(requests, []);
    const row = await rowFor("list_tags", since);
    assert.ok(row && row.details.denied === true && row.details.success === false, JSON.stringify(row));
    await client.close();
  });

  it("a tool the agent's container denies (the agent server's header) is refused", async () => {
    const client = await connect(KEYS.core, { "X-Trinity-Denied-Tools": "send_message,list_tags" });
    const r = await call(client, "call_tool", { tool: "list_tags", arguments: {} });
    assert.equal(r.json.success, false);
    assert.deepEqual(requests, []);
    await client.close();
  });

  it("the whole server denied (`*`) refuses every tool, and a missing list fails closed", async () => {
    for (const d of [["*"], undefined]) {
      denied = d;
      const client = await connect(KEYS.core);
      const r = await call(client, "call_tool", { tool: "list_tags", arguments: {} });
      assert.equal(r.json.success, false, JSON.stringify(d));
      await client.close();
    }
    assert.deepEqual(requests, []);
  });

  it("the target's own access gate runs: no edge, no start", async () => {
    const client = await connect(KEYS.core);
    const refused = await call(client, "call_tool", { tool: "start_agent", arguments: { name: SIBLING } });
    assert.equal(refused.json.success, false, refused.text);
    assert.deepEqual(requests, []);
    // abilityai/trinity-enterprise#1760: the target's outcome rides on call_tool's result too.
    assert.equal(refused.out._meta?.["ai.trinity/outcome"], "denied");
    permitted = [SIBLING];
    await call(client, "call_tool", { tool: "start_agent", arguments: { name: SIBLING } });
    assert.deepEqual(requests, [`POST /api/agents/${SIBLING}/start`]);
    await client.close();
  });

  it("the target's own schema is applied", async () => {
    const client = await connect(KEYS.core);
    const r = await call(client, "call_tool", { tool: "tag_agent", arguments: { agent_name: CALLER } });
    assert.equal(r.json.success, false);
    assert.match(r.json.error, /parameter validation failed/);
    assert.deepEqual(requests, []);
    await client.close();
  });

  it("the finder never calls itself", async () => {
    const client = await connect(KEYS.core);
    for (const tool of ["call_tool", "find_tools"]) {
      const r = await call(client, "call_tool", { tool, arguments: { tool: "list_tags" } });
      assert.equal(r.json.success, false, r.text);
    }
    assert.deepEqual(requests, []);
    await client.close();
  });
});
