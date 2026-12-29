/**
 * The four connector tools for a person signed in from an app
 * (abilityai/trinity-enterprise#1753): the real FastMCP server and a real MCP
 * client, with a stand-in backend. The backend decides who may do what; these
 * cases are about which tools are shown, which agent a call goes to, and what
 * the app is told when the backend says no.
 */
import { describe, it, before, after, beforeEach, afterEach } from "node:test";
import { strict as assert } from "node:assert";
import { createServer as createHttpServer, type IncomingHttpHeaders, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { ListRootsRequestSchema } from "@modelcontextprotocol/sdk/types.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

import { createServer, oneWord } from "./server.js";

const SECRET = "ci-not-a-real-secret-for-sign-in";
const TOKEN = `trinity_sit_a_${"0123456789abcdef".repeat(2)}_${"A".repeat(43)}`;
const KEY = "trinity_mcp_connector-key";
const FOUR = ["ask", "get_result", "list_playbooks", "run_playbook"];
const RUN = "3f2b8c1e-aaaa-4bbb-8ccc-0123456789ab";

const T21 = "You can't use this agent. It may not be shared with you, or its connector may be off.";
const T22 = "The terms changed. Reconnect Trinity to accept them.";
const T23 = "You are signed out of Trinity. Reconnect to continue.";
const T24 = "Trinity is not answering right now. Try again in a minute.";
const N5 = 'You can use several agents. Call this tool again with "agent" set to one of them.';
const N6 = "There is no agent you can use yet. Ask the person who shared an agent with you to turn on its connector. If the agent is yours, turn it on in the agent's settings.";
const N7 = "This agent is not running. Its owner can start it.";
const N7B = "This agent is starting. Try again in a minute.";
const N8 =
  "This agent can't run for you. It works only for people with full access to it, and a share alone does not give that. " +
  "Asking again will not help.";
const N13 = "The run did not finish. It may have done part of the work, so check before you ask again.";

interface Reply { status: number; body: unknown; headers?: Record<string, string> }
interface Seen { method: string; path: string; query: string; headers: IncomingHttpHeaders; body: any }

describe("the connector tools for a person signed in from an app", () => {
  let backend: Server;
  let backendUrl: string;
  let port: number;
  let mcp: { stop: () => Promise<void> } | undefined;
  let clients: Client[] = [];
  let seen: Seen[] = [];
  let agents: string[] | number | undefined = [];
  /** `METHOD tail` → the answer, over the good one. */
  let over: Record<string, Reply | "hang up"> = {};

  before(async () => {
    backend = createHttpServer((req, res) => {
      let raw = "";
      req.on("data", (c) => (raw += c));
      req.on("end", () => {
        const [path, query = ""] = req.url!.split("?");
        const send = ({ status, body, headers }: Reply) =>
          res.writeHead(status, { "Content-Type": "application/json", ...headers }).end(JSON.stringify(body));
        if (path === "/api/mcp/validate") {
          const bearer = (req.headers.authorization ?? "").slice(7);
          seen.push({ method: req.method!, path, query, headers: req.headers, body: null });
          if (bearer === KEY) {
            return send({ status: 200, body: { valid: true, key_id: "k1", user_id: "owner", key_name: "k", agent_name: "bound", scope: "connector" } });
          }
          if (bearer !== TOKEN || req.headers["x-internal-secret"] !== SECRET) return send({ status: 401, body: { detail: "no" } });
          if (query && typeof agents === "number") return send({ status: agents, body: { detail: "no" } });
          return send({ status: 200, body: {
            valid: true, key_id: `signin:${TOKEN.slice(14, 46)}`, user_id: "ana", user_email: "ana@example.com",
            key_name: "claude.ai", agent_name: null, scope: "oauth", user_role: "user", ...(query ? { agents } : {}),
          } });
        }
        seen.push({ method: req.method!, path, query, headers: req.headers, body: raw ? JSON.parse(raw) : null });
        const tail = path.replace(/^\/api\/agents\/[^/]+/, "");
        const set = over[`${req.method} ${tail}`];
        if (set === "hang up") return void req.socket.destroy();
        if (set) return send(set);
        if (tail === "/connector/playbooks") return send({ status: 200, body: [{ name: "report" }] });
        if (tail === "/connector/receipt") return send({ status: 200, body: { state: "in_flight", execution_id: RUN } });
        if (tail === "/connector/result") return send({ status: 200, body: { run_id: RUN, agent: "x", status: "finished", response: "done", message: "Finished." } });
        if (tail === "/chat") return send({ status: 200, body: { response: "hello", run_id: RUN } });
        return send({ status: 200, body: {} });
      });
    });
    await new Promise<void>((r) => backend.listen(0, "127.0.0.1", () => r()));
    backendUrl = `http://127.0.0.1:${(backend.address() as AddressInfo).port}`;
    const probe = createHttpServer();
    await new Promise<void>((r) => probe.listen(0, "127.0.0.1", () => r()));
    port = (probe.address() as AddressInfo).port;
    await new Promise<void>((r) => probe.close(() => r()));
  });
  after(async () => {
    backend.closeAllConnections?.();
    await new Promise<void>((r) => backend.close(() => r()));
  });
  beforeEach(() => {
    seen = [];
    agents = ["atlas"];
    over = {};
  });
  afterEach(async () => {
    for (const c of clients) await c.close().catch(() => {});
    clients = [];
    await mcp?.stop();
    mcp = undefined;
  });

  async function start(inline = false): Promise<void> {
    const { server } = await createServer({
      trinityApiUrl: backendUrl, requireApiKey: true, inlineAuthEnabled: inline, internalApiSecret: SECRET, port,
    });
    await server.start({ transportType: "httpStream", httpStream: { port, host: "127.0.0.1" } });
    mcp = server;
  }
  async function connect(bearer = TOKEN): Promise<Client> {
    const client = new Client({ name: "Claude\n[forged] line", version: "9.9" });
    await client.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${port}/mcp`), {
      requestInit: { headers: { Authorization: `Bearer ${bearer}` } },
    }));
    clients.push(client);
    return client;
  }
  async function call(client: Client, name: string, args: Record<string, unknown> = {}): Promise<any> {
    const result: any = await client.callTool({ name, arguments: args });
    assert.ok(!result.isError, `a refusal is an answer, not a raw error: ${JSON.stringify(result)}`);
    return JSON.parse(result.content[0].text);
  }
  const routes = () => seen.filter((s) => s.path.startsWith("/api/agents/")).map((s) => `${s.method} ${s.path}`);

  for (const inline of [false, true]) {
    it(`sees the four tools and no other, email sign-in ${inline ? "on" : "off"}`, async () => {
      await start(inline);
      const tools = (await (await connect()).listTools()).tools.map((t) => t.name).sort();
      assert.deepEqual(tools, FOUR);
    });
  }

  it("uses the one agent a person has, with the sign-in's own proof on every call", async () => {
    await start();
    const client = await connect();
    assert.deepEqual(await call(client, "list_playbooks"), { agent: "atlas", playbooks: [{ name: "report" }] });
    assert.equal((await call(client, "ask", { message: "hi" })).response, "hello");
    assert.equal((await call(client, "run_playbook", { name: "report", input: "now" })).agent, "atlas");
    assert.equal((await call(client, "get_result", { run_id: RUN })).response, "done");
    assert.deepEqual([...new Set(routes())].sort(), [
      "GET /api/agents/atlas/connector/playbooks", "GET /api/agents/atlas/connector/result", "POST /api/agents/atlas/chat"]);
    for (const s of seen.filter((r) => /^\/api\/(agents|mcp)\//.test(r.path))) {
      assert.equal(s.headers.authorization, `Bearer ${TOKEN}`);
      assert.equal(s.headers["x-internal-secret"], SECRET, s.path);
    }
    assert.equal(seen.find((s) => s.path.endsWith("/chat") && s.body.message === "/report now")?.method, "POST");
  });

  it("asks which one when there are several, and starts nothing", async () => {
    agents = ["atlas", "beta"];
    await start();
    const client = await connect();
    for (const [tool, args] of [["list_playbooks", {}], ["ask", { message: "hi" }], ["run_playbook", { name: "report" }], ["get_result", { run_id: RUN }]] as const) {
      assert.deepEqual(await call(client, tool, args), { error: "agent_required", message: N5, available_agents: ["atlas", "beta"] }, tool);
    }
    assert.deepEqual(routes(), []);
    assert.equal((await call(client, "ask", { message: "hi", agent: "beta" })).agent, "beta");
  });

  it("says what to do when there is none", async () => {
    agents = [];
    await start();
    assert.deepEqual(await call(await connect(), "list_playbooks"), { error: "no_agents_available", message: N6 });
  });

  it("asks for the list only when a call names no agent, and lets the backend judge a named one", async () => {
    agents = ["atlas"];
    await start();
    const client = await connect();
    await call(client, "ask", { message: "hi", agent: "not-on-the-list" });
    assert.deepEqual(routes(), ["POST /api/agents/not-on-the-list/chat"]);
    assert.deepEqual(seen.filter((s) => s.query).length, 0);
    await call(client, "ask", { message: "hi" });
    assert.deepEqual(seen.filter((s) => s.query).map((s) => s.query), ["agents=1"]);
  });

  for (const [status, message, error] of [[503, T24, "trinity_unavailable"], [401, T23, "signed_out"]] as const) {
    it(`a list the backend answers ${status} is said, never taken for "no agents"`, async () => {
      await start();
      const client = await connect();
      agents = status;
      assert.deepEqual(await call(client, "ask", { message: "hi" }), { error, message });
    });
  }

  it("an answer without a list is not an empty one", async () => {
    agents = undefined;
    await start();
    assert.equal((await call(await connect(), "list_playbooks")).message, T24);
  });

  it("run_playbook: a fault while reading the playbooks started nothing, so trying again is fine", async () => {
    over["GET /connector/playbooks"] = { status: 500, body: { detail: "no" } };
    await start();
    assert.equal((await call(await connect(), "run_playbook", { name: "report" })).message, T24);
    assert.deepEqual(routes(), ["GET /api/agents/atlas/connector/playbooks"]);
  });

  it("asks a client that has roots for none", async () => {
    await start();
    let asked = 0;
    const client = new Client({ name: "t", version: "1" }, { capabilities: { roots: { listChanged: true } } });
    client.setRequestHandler(ListRootsRequestSchema, async () => (asked++, { roots: [] }));
    await client.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${port}/mcp`), {
      requestInit: { headers: { Authorization: `Bearer ${TOKEN}` } },
    }));
    clients.push(client);
    await client.listTools();
    await client.sendRootsListChanged();
    await new Promise((r) => setTimeout(r, 600));
    assert.equal(asked, 0);
  });

  it("a receipt names the agent, so the follow-up finds the run", async () => {
    agents = ["atlas", "beta"];
    over["POST /chat"] = { status: 504, body: { detail: "waited long enough" } };
    await start();
    const receipt = await call(await connect(), "ask", { message: "long", agent: "beta" });
    assert.equal(receipt.status, "queued_timeout");
    assert.match(receipt.message, new RegExp(`get_result\\(run_id="${RUN}", agent="beta"\\)`));
  });

  const noAccess: Reply = { status: 404, body: { detail: { code: "sign_in_no_access", message: "Agent not found" } } };
  const CALLS = [
    ["list_playbooks", {}, "GET /connector/playbooks"], ["ask", { message: "x" }, "POST /chat"],
    ["run_playbook", { name: "report" }, "POST /chat"], ["get_result", { run_id: RUN }, "GET /connector/result"],
  ] as const;

  for (const [tool, args, route] of CALLS) {
    const reads = tool === "list_playbooks" || tool === "get_result";
    for (const [what, answer, error, message] of [
      ["no access", noAccess, "no_access", T21],
      ["a route the sign-in does not open", { status: 403, body: { detail: { code: "sign_in_route_not_allowed" } } }, "no_access", T21],
      ["new terms", { status: 403, body: { detail: { code: "terms_required", message: "m" } } }, "terms_required", T22],
      ["a token that ended", { status: 401, body: { detail: "Could not validate credentials" } }, "signed_out", T23],
      ["a check that could not be made", { status: 503, body: { detail: { code: "sign_in_unavailable", message: "m" } }, headers: { "Retry-After": "5" } }, "trinity_unavailable", T24],
      ["an unknown fault", { status: 500, body: { detail: "Traceback: secret/path.py" } }, reads ? "trinity_unavailable" : "run_failed", reads ? T24 : N13],
    ] as Array<[string, Reply, string, string]>) {
      it(`${tool}: ${what} is one sentence and nothing of the backend's`, async () => {
        over[route] = answer;
        await start();
        const said = await call(await connect(), tool, args);
        assert.equal(said.message, message);
        assert.deepEqual(Object.keys(said).sort(), ["agent", "error", "message"]);
        assert.equal(said.error, error);
      });
    }
  }

  for (const [tool, args, route] of CALLS.slice(0, 3)) {
    for (const [code, status, error, message] of [
      ["agent_not_running", 503, "agent_not_running", N7], ["agent_not_running", 404, "agent_not_running", N7],
      ["agent_starting", 503, "agent_starting", N7B],
    ] as const) {
      it(`${tool}: ${code} (${status}) says so, not that a run may have happened`, async () => {
        over[route] = { status, body: { detail: "Agent is not running" }, headers: { "X-Trinity-Error-Code": code } };
        await start();
        assert.deepEqual(await call(await connect(), tool, args), { error, message, agent: "atlas" });
      });
    }
  }

  it("an agent that refuses the platform is not the person signed out", async () => {
    over["GET /connector/playbooks"] = { status: 401, body: { detail: "Agent error" }, headers: { "X-Trinity-Error-Code": "agent_error" } };
    await start();
    assert.equal((await call(await connect(), "list_playbooks", {})).error, "trinity_unavailable");
  });

  it("a turn the agent refused for who it is for", async () => {
    over["POST /chat"] = { status: 403, headers: { "X-Trinity-Error-Code": "turn_refused" }, body: { detail: {
      error: "turn_refused", message: "This agent isn't taking conversations from connected apps right now. Please contact its owner." } } };
    await start();
    const client = await connect();
    assert.deepEqual(await call(client, "ask", { message: "x" }), { error: "turn_refused", message: N8, agent: "atlas" });
    const key: any = await (await connect(KEY)).callTool({ name: "ask", arguments: { message: "x" } });
    assert.match(key.content[0].text, /isn't taking conversations from connected apps/, "a key keeps its own words");
  });

  it("a run that started and failed is never followed by 'try again'", async () => {
    over["POST /chat"] = { status: 503, body: { detail: { error: "network", message: "The run failed or did not finish in this call." } }, headers: { "X-Trinity-Error-Code": "network", "X-Trinity-Execution-Id": RUN } };
    await start();
    const said = await call(await connect(), "ask", { message: "send the mail" });
    assert.equal(said.message, N13);
    assert.doesNotMatch(said.message, /try again/i);
  });

  it("a backend that is gone while reading is T24", async () => {
    over["GET /connector/playbooks"] = "hang up";
    await start();
    assert.equal((await call(await connect(), "list_playbooks")).message, T24);
  });

  it("gate answers, the chat limit and an unknown run are answered as for a connector key", async () => {
    await start();
    const client = await connect();
    over["POST /chat"] = { status: 429, body: { detail: "Too many messages. Try again in an hour." }, headers: { "X-Trinity-Error-Code": "too_many_messages" } };
    assert.equal((await call(client, "ask", { message: "a" })).error, "too_many_messages");
    over["POST /chat"] = { status: 202, body: { status: "pending_approval", request_id: "r1", skills: ["report"], message: "Waiting." } };
    assert.equal((await call(client, "ask", { message: "b" })).status, "pending_approval");
    over["GET /connector/result"] = { status: 404, body: { detail: { code: "run_not_found", message: "Run not found" } } };
    assert.equal((await call(client, "get_result", { run_id: RUN })).error, "run_not_found");
  });

  it("a connector key on the same address keeps its own agent and its own answers", async () => {
    await start();
    const client = await connect(KEY);
    assert.deepEqual((await client.listTools()).tools.map((t) => t.name).sort(), FOUR);
    assert.equal((await call(client, "list_playbooks")).agent, "bound");
    assert.equal((await call(client, "ask", { message: "x", agent: "atlas" })).error, "agent_not_available");
    over["GET /connector/playbooks"] = { status: 500, body: { detail: "no" } };
    const raw: any = await client.callTool({ name: "list_playbooks", arguments: {} });
    assert.equal(raw.isError, true, "unchanged for a key");
    assert.equal(seen.filter((s) => s.query).length, 0);
  });

  it("a client that names itself after a person leaves no address in the log", () => {
    assert.equal(oneWord("ana@example.com"), "ana");
    assert.equal(oneWord("@ana"), "unknown");
    assert.equal(oneWord("claude-code/2.1"), "claude-code/2.1");
  });

  it("one log line per session names the revision and the app, on one line", async () => {
    const lines: string[] = [];
    const log = console.log;
    console.log = (...a: unknown[]) => void lines.push(a.join(" "));
    try {
      await start();
      await connect();
      for (let i = 0; i < 40 && !lines.some((l) => /MCP session opened/.test(l)); i++) await new Promise((r) => setTimeout(r, 50));
    } finally {
      console.log = log;
    }
    const opened = lines.filter((l) => /MCP session opened/.test(l));
    assert.equal(opened.length, 1);
    assert.match(opened[0], /protocol=\d{4}-\d{2}-\d{2}/);
    assert.match(opened[0], /client=Claude/);
    assert.ok(!opened[0].includes("\n") && !opened[0].includes("[forged]"), opened[0]);
    assert.ok(!opened[0].includes(TOKEN));
  });
});
