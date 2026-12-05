/**
 * abilityai/trinity-enterprise#628 — the gate is WIRED, not merely defined.
 *
 * `access.test.ts` proves `withAgentAccess` denies, and `tools/loops.test.ts` proves
 * the composition it builds BY HAND denies. Neither executes the one line that makes
 * the mechanism real: `server.ts::addToolWithAudit` choosing to wrap an `enforce`
 * row's `execute` before handing it to `withAudit`. Build that wrapper there and throw
 * it away, and both files stay green while `run_agent_loop` is ungated again — the
 * reviewer's mutation on PR #2826, the #2811 class (the reaction tested, the wiring
 * that calls it not).
 *
 * So this file drives the tool the way an agent does: a real `createServer` in key
 * mode, a real MCP client presenting an AGENT-scoped key over the streamable-HTTP
 * transport, and a stub backend that answers the key validation and the permission
 * edge read and — the observable — COUNTS every `POST /api/agents/<target>/loops` it
 * receives. Without an edge the count stays at zero and the caller reads the denial;
 * with an edge the loop starts. Pattern: `inline-auth-transport.test.ts` (#2035).
 *
 * #2807: the same stub backend now RECORDS every `POST /api/internal/audit` the
 * server fires, so the last two cases prove the composition end to end over the
 * wire: a refused call's row says `denied`, and the permitted call that follows
 * on the SAME session carries no stale marker. The audit POST is fire-and-forget
 * and may land after the client already holds its result — and a row awaited by
 * `(tool, index-after-length)` is not an identity: the previous test's late row
 * matched first (#2952). So every call made through `asAgent().call` drains ITS
 * OWN row before returning, and the row is checked for position (the call
 * counter) AND identity (the session's own bearer, which the stub echoes back as
 * `key_name`). Subtests run one at a time (node:test default — do not add
 * `concurrency`), and one call is one row: a change to `withAudit`'s row count
 * breaks this file on purpose.
 *
 * Runner: node:test → `node --import tsx --test src/*.test.ts`.
 */
import { strict as assert } from "node:assert";
import { after, before, describe, it } from "node:test";
import { createServer as createHttpServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

import { createServer } from "./server.js";

const CALLER = "alpha";
const SIBLING = "bravo";
const AGENT_KEY = "trinity_mcp_test_agent_key";

describe("ent#628 run_agent_loop is gated where server.ts registers it (real transport)", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  /** The edge the stub backend reports for the caller — mutated per test. */
  let permitted: string[] = [];
  /** trinity#4577: how `/reach` answers a target outside `permitted` — a plain
   *  `reachable: false`, or an error status (a refused or missing source). */
  let reachRefusal: number | null = null;
  /** Every loop start the backend received: the side effect the gate must prevent. */
  const loopPosts: string[] = [];
  /** Permission-edge reads — a self loop must not pay one. */
  let permissionReads = 0;
  /** Every audit row the MCP server posted (#2807): the label the operator reads. */
  const auditRows: any[] = [];
  /** Tool calls made through `asAgent().call` — the count the recorder must have caught up to before the next call. */
  let calls = 0;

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
        if (url === "/api/mcp/validate") {
          return send(200, {
            valid: true,
            key_id: "key-agent-1",
            user_id: "owner",
            user_email: "owner@example.com",
            // #2952: echo the session's bearer so every row carries who called.
            key_name: String(req.headers.authorization ?? "").replace(/^Bearer /, ""),
            scope: "agent",
            agent_name: CALLER,
          });
        }
        const reach = url.match(new RegExp(`^/api/agents/${CALLER}/reach/([^/?]+)$`));
        if (reach) {
          permissionReads++;
          const ok = permitted.includes(decodeURIComponent(reach[1]));
          if (!ok && reachRefusal !== null) {
            return send(reachRefusal, { detail: "Agent not found" });
          }
          return send(200, { reachable: ok });
        }
        if (url === `/api/agents/${CALLER}/permissions`) {
          permissionReads++;
          return send(200, {
            source_agent: CALLER,
            permitted_agents: permitted.map((name) => ({ name })),
            available_agents: [],
          });
        }
        const loop = url.match(/^\/api\/agents\/([^/]+)\/loops$/);
        if (loop && req.method === "POST") {
          loopPosts.push(loop[1]);
          return send(202, {
            loop_id: `loop_${loopPosts.length}`,
            agent_name: loop[1],
            status: "queued",
            max_runs: 1,
            on_failure: "abort",
          });
        }
        if (url === "/api/internal/audit" && req.method === "POST") {
          auditRows.push(JSON.parse(body));
          return send(200, { event_id: `ev_${auditRows.length}`, status: "logged" });
        }
        return send(200, {}); // health probe, anything else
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
      // #2807: the audit wrapper posts to `trinityApiUrl` with this secret — the
      // stub above records the rows, so the label is observable here.
      internalApiSecret: "test-internal-secret",
    });
    await server.start({
      transportType: "httpStream",
      httpStream: { port: mcpPort, host: "127.0.0.1" },
    });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
  });

  after(async () => {
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  /** A client holding agent A's own key — what a playbook call looks like on the wire. */
  const asAgent = async (name: string) => {
    const client = new Client({ name, version: "1.0.0" });
    // #2952: a per-session bearer — the stub echoes it back as `key_name`, so a row
    // carries which session made the call and the finder can check identity.
    const key = `${AGENT_KEY}-${name}`;
    const transport = new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: `Bearer ${key}` } },
    });
    await client.connect(transport);
    const call = async (tool: string, args: Record<string, unknown>) => {
      assert.equal(
        auditRows.length,
        calls,
        `${auditRows.length} audit rows after ${calls} calls — the row count per call changed (audit.ts) or a call bypassed this helper (#2952): ${JSON.stringify(auditRows)}`,
      );
      const at = calls++;
      const r: any = await client.callTool({ name: tool, arguments: args });
      // Drain BEFORE parsing: an `isError` text would throw at the parse and skip the
      // drain, leaving this call's row in flight for the next call to misread.
      const row = await auditRowAt(at, tool, key);
      const out = JSON.parse(r.content.map((c: any) => c.text).join("\n"));
      return { out, row };
    };
    return { client, call };
  };

  const START = { message: "Reply with the single word: pong", max_runs: 1 };

  /** A clean slate per case; a dropped audit row now reds every case that made a call — by design (#2952). */
  const reset = (edge: string[]) => {
    permitted = edge;
    reachRefusal = null;
    loopPosts.length = 0;
  };

  /**
   * The audit row at index `at` — THIS call's row, awaited because the POST is
   * fire-and-forget, and cross-checked for tool and session so a row from another
   * call can never be returned in its place (#2952).
   */
  const auditRowAt = async (at: number, tool: string, key: string, timeoutMs = 5000): Promise<any> => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (auditRows.length > at) {
        const row = auditRows[at];
        assert.equal(row?.details?.tool, tool, `row ${at} is not this call's tool: ${JSON.stringify(row)}`);
        assert.equal(row?.mcp_key_name, key, `row ${at} is not this session's: ${JSON.stringify(row)}`);
        return row;
      }
      await new Promise((r) => setTimeout(r, 25));
    }
    throw new Error(`no audit row for call ${at} (${tool}) arrived within ${timeoutMs}ms; rows seen: ${JSON.stringify(auditRows)}`);
  };

  it("an agent key with no edge is refused at the REGISTERED tool, and no loop starts", async () => {
    reset([]);
    const { client, call } = await asAgent("628-no-edge");
    const { out } = await call("run_agent_loop", { agent_name: SIBLING, ...START });
    assert.equal(out.success, false, `expected a refusal, got: ${JSON.stringify(out)}`);
    assert.equal(out.error, "Access denied");
    assert.match(out.reason, new RegExp(`Agent '${CALLER}' is not permitted to communicate with '${SIBLING}'`));
    assert.equal(out.loop_id, undefined);
    assert.deepEqual(loopPosts, [], "the backend received a loop start the gate should have stopped");
    await client.close();
  });

  it("trinity#4577: a 'no' and a failed /reach give the caller one byte-identical refusal", async () => {
    const reasons: string[] = [];
    for (const refusal of [null, 404, 403, 500]) {
      reset([]);
      reachRefusal = refusal;
      const { client, call } = await asAgent(`4577-${refusal ?? "no"}`);
      const { out } = await call("run_agent_loop", { agent_name: SIBLING, ...START });
      assert.equal(out.error, "Access denied");
      reasons.push(String(out.reason));
      await client.close();
    }
    assert.deepEqual(new Set(reasons).size, 1, `the refusal differs by how /reach answered: ${JSON.stringify(reasons)}`);
    assert.equal(
      reasons[0],
      `Permission denied: Agent '${CALLER}' is not permitted to communicate with '${SIBLING}'. ` +
        `Ask an operator to check this agent's permission to call '${SIBLING}' and its owner's access to '${SIBLING}'. ` +
        `A missing agent and one you cannot reach get the same answer.`,
    );
    assert.deepEqual(loopPosts, [], "the backend received a loop start the gate should have stopped");
  });

  it("the same key with an edge starts the loop on the sibling", async () => {
    reset([SIBLING]);
    const { client, call } = await asAgent("628-edge");
    const { out } = await call("run_agent_loop", { agent_name: SIBLING, ...START });
    assert.equal(out.success, true, `expected the loop to start, got: ${JSON.stringify(out)}`);
    assert.equal(out.loop_id, "loop_1");
    assert.deepEqual(loopPosts, [SIBLING]);
    await client.close();
  });

  it("a loop on itself needs no edge and reads no permissions", async () => {
    reset([]);
    const before = permissionReads;
    const { client, call } = await asAgent("628-self");
    const { out } = await call("run_agent_loop", { ...START });
    assert.equal(out.success, true, `expected a self loop to start, got: ${JSON.stringify(out)}`);
    assert.deepEqual(loopPosts, [CALLER]);
    assert.equal(permissionReads, before, "a self loop paid a permission-edge read");
    await client.close();
  });

  it("#2807: a refused loop start is audited as a refusal, not as a successful call", async () => {
    reset([]);
    const { client, call } = await asAgent("2807-refused");
    const { out, row } = await call("run_agent_loop", { agent_name: SIBLING, ...START });
    assert.equal(out.error, "Access denied");

    assert.equal(row.details.success, false, `the refusal was audited as a success: ${JSON.stringify(row.details)}`);
    assert.equal(row.details.denied, true);
    assert.match(String(row.details.error), new RegExp(`Agent '${CALLER}' is not permitted to communicate with '${SIBLING}'`));
    assert.equal(row.target_id, SIBLING);
    assert.equal(row.actor_agent_name, CALLER);
    assert.equal(row.mcp_scope, "agent");
    assert.deepEqual(loopPosts, [], "the backend received a loop start the gate should have stopped");
    await client.close();
  });

  it("#2807: deny then allow on ONE session leaves no stale marker on the permitted call", async () => {
    reset([]);
    const { client, call } = await asAgent("2807-same-session");

    const { out: refused, row: first } = await call("run_agent_loop", { agent_name: SIBLING, ...START });
    assert.equal(refused.error, "Access denied");
    assert.equal(first.details.denied, true);

    permitted = [SIBLING];
    const { out: ok, row: second } = await call("run_agent_loop", { agent_name: SIBLING, ...START });
    assert.equal(ok.success, true, `expected the loop to start, got: ${JSON.stringify(ok)}`);
    assert.equal(second.details.success, true, `the permitted call inherited a stale refusal: ${JSON.stringify(second.details)}`);
    assert.equal(second.details.denied, undefined);
    assert.equal(second.details.error, undefined);
    assert.deepEqual(loopPosts, [SIBLING]);
    await client.close();
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#611 — get_my_ask reads as the KEY's own agent, over the
// real transport. The stub backend answers the key validation by bearer (an
// agent key, a person's user-scoped key, the orchestrator's system key) and
// RECORDS every readback request: identity must come from the key, and a key
// with no agent identity must never reach the backend.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#611 get_my_ask acts as the key's agent (real transport)", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  const readbacks: string[] = [];

  const KEYS: Record<string, { scope: string; agent_name?: string }> = {
    "trinity_mcp_611_agent": { scope: "agent", agent_name: CALLER },
    "trinity_mcp_611_user": { scope: "user" },
    "trinity_mcp_611_system": { scope: "system", agent_name: "trinity-system" },
  };

  before(async () => {
    backend = createHttpServer((req, res) => {
      req.on("data", () => {});
      req.on("end", () => {
        const send = (status: number, payload: unknown) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(payload));
        };
        const url = req.url ?? "";
        if (url === "/api/mcp/validate") {
          const key = String(req.headers.authorization ?? "").replace(/^Bearer /, "");
          const row = KEYS[key];
          if (!row) return send(401, { valid: false });
          return send(200, {
            valid: true, key_id: `id-${key}`, user_id: "owner",
            user_email: "owner@example.com", key_name: key, ...row,
          });
        }
        const readback = url.match(/^\/api\/agents\/([^/]+)\/operator-queue\/([^/]+)$/);
        if (readback && req.method === "GET") {
          readbacks.push(`${readback[1]}/${readback[2]}`);
          return send(200, { request_id: readback[2], agent_name: readback[1], disposition: "expired" });
        }
        return send(200, {});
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
    });
    await server.start({ transportType: "httpStream", httpStream: { port: mcpPort, host: "127.0.0.1" } });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
  });

  after(async () => {
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  const callAs = async (key: string, args: Record<string, unknown>) => {
    const client = new Client({ name: key, version: "1.0.0" });
    const transport = new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: `Bearer ${key}` } },
    });
    await client.connect(transport);
    const r: any = await client.callTool({ name: "get_my_ask", arguments: args });
    await client.close();
    return JSON.parse(r.content.map((c: any) => c.text).join("\n"));
  };

  it("an agent key reads its own ask — the backend is asked about the key's agent, and no other", async () => {
    readbacks.length = 0;
    const out = await callAs("trinity_mcp_611_agent", { request_id: "deploy-42" });
    assert.equal(out.disposition, "expired");
    assert.deepEqual(readbacks, [`${CALLER}/deploy-42`]);
  });

  it("an agent cannot aim it at a sibling — an agent_name argument is not part of the tool", async () => {
    readbacks.length = 0;
    await callAs("trinity_mcp_611_agent", { request_id: "deploy-42", agent_name: SIBLING }).catch(() => undefined);
    assert.ok(!readbacks.some((r) => r.startsWith(`${SIBLING}/`)), `the backend was asked about ${SIBLING}: ${readbacks}`);
  });

  it("a person's user-scoped key is refused before the backend is asked anything", async () => {
    readbacks.length = 0;
    const out = await callAs("trinity_mcp_611_user", { request_id: "deploy-42" });
    assert.equal(out.success, false);
    assert.match(out.error, /agent identity/);
    assert.deepEqual(readbacks, []);
  });

  it("the orchestrator's system key reads as trinity-system", async () => {
    readbacks.length = 0;
    await callAs("trinity_mcp_611_system", { request_id: "fleet-7" });
    assert.deepEqual(readbacks, ["trinity-system/fleet-7"]);
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#611 — ask_operator raises as the KEY's own agent, over the
// real transport. The stub backend RECORDS every raise, path and body: the
// agent comes from the key, only the declared fields travel, a key with no
// agent identity never reaches the backend, and a named refusal reaches the
// caller with its code.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#611 ask_operator raises as the key's agent (real transport)", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  const raises: Array<{ agent: string; body: Record<string, unknown> }> = [];

  const KEYS: Record<string, { scope: string; agent_name?: string }> = {
    "trinity_mcp_611_agent": { scope: "agent", agent_name: CALLER },
    "trinity_mcp_611_user": { scope: "user" },
    "trinity_mcp_611_system": { scope: "system", agent_name: "trinity-system" },
  };
  const REFUSAL = { code: "reask_requires_link", message: "Link the expired ask.", expired_request_id: "deploy-0" };

  before(async () => {
    backend = createHttpServer((req, res) => {
      let raw = "";
      req.on("data", (chunk) => { raw += chunk; });
      req.on("end", () => {
        const send = (status: number, payload: unknown) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(payload));
        };
        const url = req.url ?? "";
        if (url === "/api/mcp/validate") {
          const key = String(req.headers.authorization ?? "").replace(/^Bearer /, "");
          const row = KEYS[key];
          if (!row) return send(401, { valid: false });
          return send(200, {
            valid: true, key_id: `id-${key}`, user_id: "owner",
            user_email: "owner@example.com", key_name: key, ...row,
          });
        }
        const raise = url.match(/^\/api\/agents\/([^/]+)\/operator-queue$/);
        if (raise && req.method === "POST") {
          const body = JSON.parse(raw || "{}");
          raises.push({ agent: decodeURIComponent(raise[1]), body });
          if (body.request_id === "refuse-me") return send(422, { detail: REFUSAL });
          return send(201, {
            status: "created", id: "uuid-1", request_id: body.request_id, channel: "mcp",
            type: body.type ?? "question", to_role: "primary", resolved: true,
            ask_status: "pending", wakes_on_ending: false,
          });
        }
        return send(200, {});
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
    });
    await server.start({ transportType: "httpStream", httpStream: { port: mcpPort, host: "127.0.0.1" } });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
  });

  after(async () => {
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  const callAs = async (key: string, args: Record<string, unknown>) => {
    const client = new Client({ name: key, version: "1.0.0" });
    const transport = new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: `Bearer ${key}` } },
    });
    await client.connect(transport);
    const r: any = await client.callTool({ name: "ask_operator", arguments: args });
    await client.close();
    return JSON.parse(r.content.map((c: any) => c.text).join("\n"));
  };

  const ASK = { request_id: "deploy-1", title: "Deploy the release?", type: "approval", options: ["approve", "reject"] };

  it("an agent key raises as its own agent, and only the declared fields travel", async () => {
    raises.length = 0;
    const out = await callAs("trinity_mcp_611_agent", ASK);
    assert.equal(out.status, "created");
    assert.deepEqual(raises, [{ agent: CALLER, body: ASK }]);
  });

  it("an agent_name argument can neither aim it at a sibling nor reach the backend", async () => {
    raises.length = 0;
    await callAs("trinity_mcp_611_agent", { ...ASK, agent_name: SIBLING }).catch(() => undefined);
    assert.ok(
      raises.every((r) => r.agent === CALLER && !("agent_name" in r.body)),
      `a raise was aimed or carried an agent: ${JSON.stringify(raises)}`,
    );
  });

  it("a person's user-scoped key is refused before the backend is asked anything", async () => {
    raises.length = 0;
    const out = await callAs("trinity_mcp_611_user", ASK);
    assert.equal(out.success, false);
    assert.match(out.error, /agent identity/);
    assert.deepEqual(raises, []);
  });

  it("the orchestrator's system key raises as trinity-system", async () => {
    raises.length = 0;
    await callAs("trinity_mcp_611_system", { ...ASK, request_id: "fleet-7" });
    assert.deepEqual(raises.map((r) => r.agent), ["trinity-system"]);
  });

  it("a named refusal reaches the caller with its code and extras", async () => {
    const out = await callAs("trinity_mcp_611_agent", { ...ASK, request_id: "refuse-me" });
    assert.deepEqual(out, { success: false, status: 422, ...REFUSAL });
  });

  it("the published schema lets context and proposal carry keys", async () => {
    // fastmcp publishes every tool through xsschema's strictJsonSchema, which
    // stamps `additionalProperties: false` on each object-typed property —
    // a record included — so a plain z.record reads "no keys allowed" to the
    // model and to any client that enforces the schema.
    const client = new Client({ name: "schema", version: "1.0.0" });
    await client.connect(new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: "Bearer trinity_mcp_611_agent" } },
    }));
    const { tools } = await client.listTools();
    await client.close();
    const props = (tools.find((t) => t.name === "ask_operator")?.inputSchema as any)?.properties ?? {};
    for (const field of ["context", "proposal"]) {
      const branches = props[field]?.anyOf ?? [props[field]];
      const objectBranch = branches.find((b: any) => b?.type === "object");
      assert.ok(objectBranch, `${field} publishes no object branch: ${JSON.stringify(props[field])}`);
      assert.notEqual(objectBranch.additionalProperties, false,
        `${field} is published as an object that accepts no keys: ${JSON.stringify(props[field])}`);
    }
  });

  it("#3243 the ask tools' published descriptions fit Claude Code's 2,048-character cap", async () => {
    // Claude Code shows a model only the first 2,048 characters of a tool
    // description (#3234); parameter descriptions are not cut. So the field-level
    // detail that left the ask_operator description must be PUBLISHED on its field.
    const client = new Client({ name: "budget-3243", version: "1.0.0" });
    await client.connect(new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: "Bearer trinity_mcp_611_user" } },
    }));
    const { tools } = await client.listTools();
    await client.close();
    for (const name of ["ask_operator", "get_my_ask", "respond_to_operator_queue"]) {
      const tool = tools.find((t) => t.name === name);
      assert.ok(tool, `${name} is not published`);
      const length = (tool.description ?? "").length;
      assert.ok(length <= 2048, `${name} description is ${length} characters — over Claude Code's 2,048 cap`);
    }
    const props = (tools.find((t) => t.name === "ask_operator")?.inputSchema as any)?.properties ?? {};
    const pinned: Record<string, string[]> = {
      request_id: ["replayed", "differs", "use a NEW request_id", "to_role", "resolved", "ask_status", "wakes_on_ending"],
      title: ["title_too_long: shorten the title and move the detail into question"],
      question: ["field_too_large"],
      options: [
        "'Send now', not 'approve — the receptionist sends it with a disclosure and CCs you'",
        "options_required",
        "too_many_options — split it into separate asks or drop variants",
        "option_too_long — name the choice and move the rest to question or proposal",
        "invalid_options",
      ],
      context: ["field_too_large"],
      proposal: ["field_too_large"],
      to: ["role_unassigned"],
      expires_at: ["denied by timeout"],
      supersedes_expired: ["reask_requires_link"],
    };
    for (const [field, phrases] of Object.entries(pinned)) {
      const text = String(props[field]?.description ?? "");
      for (const phrase of phrases) {
        assert.ok(text.includes(phrase), `ask_operator.${field} description lost: ${phrase}`);
      }
    }
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#901 — withdraw_ask ends an ask as the KEY's own agent,
// over the real transport. The stub backend RECORDS every withdraw, path and
// body: the agent comes from the key, only {reason} travels, a key with no
// agent identity never reaches the backend, and a named refusal reaches the
// caller with its code.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#901 withdraw_ask acts as the key's agent (real transport)", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  const withdraws: Array<{ agent: string; requestId: string; body: Record<string, unknown> }> = [];

  const KEYS: Record<string, { scope: string; agent_name?: string }> = {
    "trinity_mcp_901_agent": { scope: "agent", agent_name: CALLER },
    "trinity_mcp_901_user": { scope: "user" },
  };
  const REFUSAL = {
    code: "ask_ended", message: "It was answered first.", request_id: "answered-1",
    ask_status: "responded", disposition: "answered", disposed_by: "person",
    disposed_at: "2026-10-14T10:00:00Z", replaced_by: null,
  };

  before(async () => {
    backend = createHttpServer((req, res) => {
      let raw = "";
      req.on("data", (chunk) => { raw += chunk; });
      req.on("end", () => {
        const send = (status: number, payload: unknown) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(payload));
        };
        const url = req.url ?? "";
        if (url === "/api/mcp/validate") {
          const key = String(req.headers.authorization ?? "").replace(/^Bearer /, "");
          const row = KEYS[key];
          if (!row) return send(401, { valid: false });
          return send(200, {
            valid: true, key_id: `id-${key}`, user_id: "owner",
            user_email: "owner@example.com", key_name: key, ...row,
          });
        }
        const hit = url.match(/^\/api\/agents\/([^/]+)\/operator-queue\/([^/]+)\/withdraw$/);
        if (hit && req.method === "POST") {
          const requestId = decodeURIComponent(hit[2]);
          withdraws.push({ agent: decodeURIComponent(hit[1]), requestId, body: JSON.parse(raw || "{}") });
          if (requestId === "answered-1") return send(409, { detail: REFUSAL });
          return send(200, {
            status: "withdrawn", id: "uuid-1", request_id: requestId, raised_by: "agent",
            ask_status: "cancelled", disposition: "cancelled", disposed_by: "agent",
            agent_ending: "withdrawn",
          });
        }
        return send(200, {});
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
    });
    await server.start({ transportType: "httpStream", httpStream: { port: mcpPort, host: "127.0.0.1" } });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
  });

  after(async () => {
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  const callAs = async (key: string, args: Record<string, unknown>) => {
    const client = new Client({ name: key, version: "1.0.0" });
    const transport = new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: `Bearer ${key}` } },
    });
    await client.connect(transport);
    const r: any = await client.callTool({ name: "withdraw_ask", arguments: args });
    await client.close();
    return JSON.parse(r.content.map((c: any) => c.text).join("\n"));
  };

  it("an agent key withdraws as its own agent, and only {reason} travels", async () => {
    withdraws.length = 0;
    const out = await callAs("trinity_mcp_901_agent", { request_id: "deploy-1", reason: "The build fixed itself." });
    assert.equal(out.status, "withdrawn");
    assert.equal(out.agent_ending, "withdrawn");
    assert.deepEqual(withdraws, [{ agent: CALLER, requestId: "deploy-1", body: { reason: "The build fixed itself." } }]);
  });

  it("an agent_name argument can neither aim it at a sibling nor reach the backend", async () => {
    withdraws.length = 0;
    await callAs("trinity_mcp_901_agent", { request_id: "deploy-1", reason: "moot", agent_name: SIBLING })
      .catch(() => undefined);
    assert.ok(
      withdraws.every((w) => w.agent === CALLER && Object.keys(w.body).join() === "reason"),
      `a withdraw was aimed or carried more than the reason: ${JSON.stringify(withdraws)}`,
    );
  });

  it("a person's user-scoped key is refused before the backend is asked anything", async () => {
    withdraws.length = 0;
    const out = await callAs("trinity_mcp_901_user", { request_id: "deploy-1", reason: "moot" });
    assert.equal(out.success, false);
    assert.match(out.error, /agent identity/);
    assert.deepEqual(withdraws, []);
  });

  it("an answered ask's refusal reaches the caller with its code and extras", async () => {
    const out = await callAs("trinity_mcp_901_agent", { request_id: "answered-1", reason: "moot" });
    assert.deepEqual(out, { success: false, status: 409, ...REFUSAL });
  });
});
