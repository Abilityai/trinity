/**
 * Signing in to the MCP server as a person (abilityai/trinity-enterprise#1752),
 * driven through the real FastMCP server, the real session front and the real
 * external-access gate, with a stand-in backend.
 *
 * The stand-in peer rule reads a test header, so one server can be asked from
 * outside and from the agent network. A case about the server's OWN answer is
 * asked from the agent network, where the front adds and refuses nothing.
 */
import { describe, it, before, after, beforeEach, afterEach } from "node:test";
import { strict as assert } from "node:assert";
import http, { createServer as createHttpServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { spawn } from "node:child_process";
import { networkInterfaces } from "node:os";
import { fileURLToPath } from "node:url";

import { createServer } from "./server.js";
import { startWithSessionFront, type SessionFront } from "./session-front.js";
import { classifyPeer, ExternalAccessGate } from "./external-access.js";
import { TrinityClient } from "./client.js";
import { createConnectorTools } from "./tools/connector.js";

const SECRET = "ci-not-a-real-secret-for-sign-in";
const GRANT = "0123456789abcdef0123456789abcdef";
const OTHER_GRANT = "f".repeat(32);
const access = (secretChar: string, grant = GRANT) => `trinity_sit_a_${grant}_${secretChar.repeat(43)}`;
const KEY = "trinity_mcp_agent-key";
const POINTER = "https://trinity.example.com/.well-known/oauth-protected-resource/mcp";
const OFFER = { host: "trinity.example.com", resource: "https://trinity.example.com/mcp", metadata_url: POINTER };

interface Seen { method: string; url: string; headers: http.IncomingHttpHeaders }

describe("signing in to the MCP server", () => {
  let backend: Server;
  let backendUrl: string;
  let port: number;
  let mcp: { stop: () => Promise<void> } | undefined;
  let front: SessionFront;
  let seen: Seen[] = [];
  /** Token or key → the scope it answers with. */
  let valid: Record<string, "oauth" | "agent" | "user"> = {};
  let signIn: unknown = [OFFER];
  let chatFails = false;
  let validateAs: "normal" | "hang" | "500" | "redirect" | "garbage" = "normal";

  before(async () => {
    backend = createHttpServer((req, res) => {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const send = (status: number, payload: unknown, headers: Record<string, string> = {}) =>
          res.writeHead(status, { "Content-Type": "application/json", ...headers }).end(JSON.stringify(payload));
        seen.push({ method: req.method!, url: req.url!, headers: req.headers });
        if (req.url === "/api/mcp/validate") {
          if (validateAs === "hang") return;
          if (validateAs === "500") return send(500, {});
          if (validateAs === "redirect") return send(307, {}, { Location: `${backendUrl}/elsewhere` });
          if (validateAs === "garbage") return res.writeHead(200).end("<html>");
          const bearer = (req.headers.authorization ?? "").slice(7);
          const scope = valid[bearer];
          if (!scope) return send(401, { detail: "no" });
          if (scope === "oauth" && req.headers["x-internal-secret"] !== SECRET) return send(401, { detail: "no" });
          return send(200, {
            valid: true, key_id: scope === "oauth" ? `signin:${bearer.slice(14, 46)}` : "k1", user_id: "ana",
            user_email: "ana@example.com", key_name: scope === "oauth" ? "claude.ai" : "key",
            agent_name: scope === "agent" ? "helper" : null, scope, user_role: "user",
          });
        }
        if (req.url === "/api/internal/mcp-external-access") {
          const answer: Record<string, unknown> = { enabled: true, source: "settings" };
          if (signIn !== undefined) answer.sign_in = signIn;
          return send(200, answer);
        }
        if (chatFails && /\/chat$/.test(req.url!)) return send(500, {});
        return send(200, req.url === "/api/agents" ? [] : {});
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
    valid = { [access("A")]: "oauth", [KEY]: "agent" };
    signIn = [OFFER];
    validateAs = "normal";
    chatFails = false;
  });
  afterEach(async () => {
    await mcp?.stop();
    mcp = undefined;
  });

  async function start(opts: { inline?: boolean; cold?: boolean } = {}): Promise<void> {
    const { server } = await createServer({
      trinityApiUrl: backendUrl, requireApiKey: true, inlineAuthEnabled: opts.inline ?? false,
      internalApiSecret: SECRET, port, validateTimeoutMs: 300,
    });
    const gate = new ExternalAccessGate({ trinityApiUrl: backendUrl, internalSecret: SECRET, log: () => {}, ttlMs: opts.cold ? -1 : undefined });
    await gate.prefetch();
    front = await startWithSessionFront(
      () => server.start({ transportType: "httpStream", httpStream: { port, host: "127.0.0.1" } }),
      {
        secret: SECRET, host: "127.0.0.1", port, externalAccess: gate, signIn: gate,
        classifyPeer: (req) => (req.headers["x-test-inside"] ? "on-box" : "off-box"),
      }
    );
    server.on("disconnect", (event: any) => front.innerClosed(event?.session?.sessionId));
    mcp = server;
  }

  async function restart(): Promise<void> {
    await mcp?.stop();
    mcp = undefined;
    await new Promise((r) => setTimeout(r, 150));
    await start();
  }

  interface Ask { bearer?: string; sessionId?: string; inside?: boolean; host?: string; verb?: string; path?: string }
  interface Answer { status: number; headers: http.IncomingHttpHeaders; body: string }

  /** One request on a fresh connection. A stream that opens is closed at once. */
  function ask(method: string, opts: Ask = {}): Promise<Answer> {
    const verb = opts.verb ?? "POST";
    return new Promise((resolve, reject) => {
      const headers: Record<string, string> = {
        host: opts.host ?? "trinity.example.com",
        "content-type": "application/json",
        accept: verb === "GET" ? "text/event-stream" : "application/json, text/event-stream",
        "mcp-protocol-version": "2025-06-18",
      };
      if (opts.bearer !== undefined) headers.authorization = `Bearer ${opts.bearer}`;
      if (opts.sessionId) headers["mcp-session-id"] = opts.sessionId;
      if (opts.inside) headers["x-test-inside"] = "1";
      const req = http.request({ host: "127.0.0.1", port, path: opts.path ?? "/mcp", method: verb, headers, agent: false }, (res) => {
        let body = "";
        const done = () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body });
        if (verb === "GET" && res.statusCode === 200) {
          done();
          return req.destroy();
        }
        res.on("data", (c) => (body += c));
        res.on("end", done);
      });
      req.on("error", reject);
      req.setTimeout(4_000, () => req.destroy(new Error(`no answer to ${verb} ${method}`)));
      if (verb !== "POST") return req.end();
      req.end(JSON.stringify(method === "initialize"
        ? { jsonrpc: "2.0", id: 1, method, params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } } }
        : { jsonrpc: "2.0", id: 1, method, params: {} }));
    });
  }

  async function session(bearer: string, opts: Ask = {}): Promise<string> {
    const init = await ask("initialize", { bearer, ...opts });
    assert.equal(init.status, 200, init.body);
    const sessionId = init.headers["mcp-session-id"] as string;
    await ask("notifications/initialized", { bearer, sessionId, ...opts });
    return sessionId;
  }

  const challenge = (a: Answer) => a.headers["www-authenticate"] as string | undefined;

  describe("a caller without a credential", () => {
    it("is pointed at the sign-in of the address it came in on", async () => {
      await start();
      for (const [verb, path] of [["POST", "/mcp"], ["GET", "/mcp"], ["GET", "/sse"]]) {
        const answer = await ask("initialize", { verb, path });
        assert.equal(answer.status, 401, `${verb} ${path}`);
        assert.equal(challenge(answer), `Bearer resource_metadata="${POINTER}"`, `${verb} ${path}`);
      }
      assert.equal((await ask("initialize", { host: "TRINITY.example.com:443" })).headers["www-authenticate"],
        `Bearer resource_metadata="${POINTER}"`);
    });

    it("is pointed there too when the offer has to be asked for first", async () => {
      await start({ cold: true, inline: true });
      const answer = await ask("initialize");
      assert.equal(answer.status, 401);
      assert.equal(challenge(answer), `Bearer resource_metadata="${POINTER}"`);
    });

    it("gets the pointer, not an anonymous session, when email sign-in is on too", async () => {
      await start({ inline: true });
      const answer = await ask("initialize");
      assert.equal(answer.status, 401);
      assert.ok(challenge(answer)?.includes(POINTER));
      assert.equal(answer.headers["mcp-session-id"], undefined);
    });

    it("keeps email sign-in where no sign-in is offered: no offer, another address, the agent network", async () => {
      await start({ inline: true });
      assert.equal((await ask("initialize", { host: "elsewhere.example.com" })).status, 200);
      assert.equal((await ask("initialize", { inside: true })).status, 200);
      await mcp?.stop();
      for (const none of [[], undefined]) {
        signIn = none;
        await new Promise((r) => setTimeout(r, 150));
        await start({ inline: true });
        assert.equal((await ask("initialize")).status, 200, JSON.stringify(none));
        await mcp?.stop();
        mcp = undefined;
      }
    });

    it("is told to try again, never given an anonymous session, while the offer is not known", async () => {
      signIn = null;
      await start({ inline: true });
      const answer = await ask("initialize");
      assert.equal(answer.status, 503);
      assert.ok(answer.headers["retry-after"]);
      assert.equal(answer.headers["mcp-session-id"], undefined);
      assert.equal((await ask("initialize", { inside: true })).status, 200, "an agent is never asked");
    });

    it("may still send a preflight and read health", async () => {
      await start();
      assert.notEqual((await ask("", { verb: "OPTIONS" })).status, 401);
      assert.equal((await ask("", { verb: "GET", path: "/health" })).status, 200);
    });
  });

  describe("a credential that is refused", () => {
    it("is answered 401 with the pointer on every verb, to an outside caller", async () => {
      await start();
      for (const verb of ["POST", "GET", "DELETE"]) {
        for (const sessionId of [undefined, "00000000-0000-0000-0000-000000000000"]) {
          const answer = await ask("initialize", { verb, sessionId, bearer: access("X") });
          if (verb !== "POST" && sessionId) continue; // an unknown session is 404 before any credential is read
          assert.equal(answer.status, 401, `${verb} ${sessionId}`);
          assert.equal(challenge(answer), `Bearer error="invalid_token", resource_metadata="${POINTER}"`, verb);
        }
      }
    });

    it("gives an agent with a stale key the plain 401, and so does an address without sign-in", async () => {
      await start();
      for (const opts of [{ inside: true }, { host: "elsewhere.example.com" }]) {
        const answer = await ask("initialize", { bearer: "trinity_mcp_stale", ...opts });
        assert.equal(answer.status, 401);
        assert.ok(!String(challenge(answer)).includes("resource_metadata"), String(challenge(answer)));
      }
    });

    it("is answered 503, not 401, when the backend cannot say: key or token, from the agent network", async () => {
      await start();
      for (const how of ["500", "hang", "garbage"] as const) {
        validateAs = how;
        for (const bearer of [KEY, access("A")]) {
          const answer = await ask("initialize", { bearer, inside: true });
          assert.equal(answer.status, 503, `${how} ${bearer.slice(0, 12)}`);
          assert.ok(answer.headers["retry-after"], how);
          assert.match(answer.body, /Trinity is not answering right now/);
          assert.ok(!answer.body.includes(bearer) && !answer.body.includes(backendUrl));
        }
      }
    });
  });

  it("points at sign-in only in a 401", async () => {
    await start();
    const sessionId = await session(access("A"));
    assert.equal((await ask("tools/list", { bearer: KEY, sessionId })).headers["www-authenticate"], undefined, "404");
    validateAs = "500";
    const silent = await ask("initialize", { bearer: access("A") });
    assert.equal(silent.status, 503);
    assert.equal(challenge(silent), undefined);
  });

  describe("a session", () => {
    it("is opened by a token, as that person, with no tool of an operator", async () => {
      await start();
      const sessionId = await session(access("A"));
      const tools = await ask("tools/list", { bearer: access("A"), sessionId });
      assert.equal(tools.status, 200);
      for (const name of ["list_agents", "chat_with_agent", "create_agent", "request_login"]) {
        assert.ok(!tools.body.includes(`"${name}"`), name);
      }
    });

    it("survives the hourly token replacement", async () => {
      await start();
      const sessionId = await session(access("A"));
      valid = { [access("B")]: "oauth" };
      assert.equal((await ask("tools/list", { bearer: access("B"), sessionId })).status, 200);
    });

    it("survives a restart and a replacement at once", async () => {
      await start();
      const sessionId = await session(access("A"));
      valid = { [access("B")]: "oauth" };
      await restart();
      assert.equal((await ask("tools/list", { bearer: access("B"), sessionId })).status, 200);
    });

    it("does not open to the same grant with a wrong secret, on any verb, and stays open for the person", async () => {
      await start();
      const sessionId = await session(access("A"));
      for (const verb of ["POST", "GET", "DELETE"]) {
        const answer = await ask("tools/list", { verb, bearer: access("X"), sessionId });
        assert.equal(answer.status, 401, verb);
        assert.ok(challenge(answer)?.includes(POINTER), verb);
      }
      assert.equal((await ask("tools/list", { bearer: access("A"), sessionId })).status, 200);
    });

    it("is not found by another grant, a key, or the grant id sent as a bearer", async () => {
      valid[access("A", OTHER_GRANT)] = "oauth";
      await start();
      const sessionId = await session(access("A"));
      for (const bearer of [access("A", OTHER_GRANT), KEY, `signin:${GRANT}`, `trinity_sit_r_${GRANT}_${"A".repeat(43)}`]) {
        assert.equal((await ask("tools/list", { bearer, sessionId })).status, 404, bearer.slice(0, 14));
      }
    });

    it("points at sign-in when the token ended while the server was down", async () => {
      await start();
      const sessionId = await session(access("A"));
      valid = {};
      await restart();
      const answer = await ask("tools/list", { bearer: access("A"), sessionId });
      assert.equal(answer.status, 401);
      assert.ok(challenge(answer)?.includes(`resource_metadata="${POINTER}"`));
    });
  });

  describe("the proof that this server is asking", () => {
    const sent = (url: RegExp) => seen.filter((s) => url.test(s.url)).map((s) => s.headers["x-internal-secret"]);

    it("goes with a token and never with a key, at validate", async () => {
      await start();
      seen = [];
      await ask("initialize", { bearer: access("A") });
      assert.deepEqual(sent(/validate/), [SECRET]);
      seen = [];
      await ask("initialize", { bearer: KEY });
      assert.deepEqual(sent(/validate/), [undefined]);
    });

    it("does not follow a redirect with a token", async () => {
      await start();
      validateAs = "redirect";
      assert.equal((await ask("initialize", { bearer: access("A"), inside: true })).status, 503);
      assert.deepEqual(sent(/elsewhere/), []);
    });

    for (const [name, call, url] of [
      ["playbooks", (c: TrinityClient) => c.getConnectorPlaybooks("helper"), /playbooks/],
      ["chat", (c: TrinityClient) => c.chat("helper", "hi", undefined, { keyId: `signin:${GRANT}`, keyName: "приклад.example" }, "k", undefined, undefined, { recovery: "claim" }), /chat/],
      ["receipt", (c: TrinityClient) => c.getConnectorReceipt("helper", "k"), /receipt/],
      ["result", (c: TrinityClient) => c.getConnectorResult("helper", "r1"), /result/],
    ] as const) {
      it(`goes with a token and never with a key: ${name}`, async () => {
        await start();
        for (const [bearer, want] of [[access("A"), SECRET], [KEY, undefined]] as const) {
          seen = [];
          const client = new TrinityClient(backendUrl);
          client.setToken(bearer);
          await Promise.resolve(call(client)).catch(() => {});
          if (bearer === KEY && name === "chat") continue; // the host name below is not a key's name
          assert.deepEqual(sent(url), [want], bearer.slice(0, 14));
        }
      });
    }

    it("goes only to the backend this server was given", async () => {
      await start();
      const other = createHttpServer((req, res) => {
        seen.push({ method: req.method!, url: `/other${req.url}`, headers: req.headers });
        res.writeHead(200, { "Content-Type": "application/json" }).end("{}");
      });
      await new Promise<void>((r) => other.listen(0, "127.0.0.1", () => r()));
      const client = new TrinityClient(`http://127.0.0.1:${(other.address() as AddressInfo).port}`);
      client.setToken(access("A"));
      await client.getConnectorResult("helper", "r1").catch(() => {});
      await new Promise<void>((r) => other.close(() => r()));
      assert.deepEqual(sent(/^\/other/), [undefined]);
    });

    it("sends no key headers for a sign-in", async () => {
      await start();
      const client = new TrinityClient(backendUrl);
      client.setToken(access("A"));
      await client.chat("helper", "hi", undefined, { keyId: `signin:${GRANT}`, keyName: "приклад.example" }).catch(() => {});
      const chat = seen.find((s) => /chat/.test(s.url));
      assert.ok(chat, "the message was sent");
      assert.equal(chat!.headers["x-mcp-key-id"], undefined);
      assert.equal(chat!.headers["x-mcp-key-name"], undefined);
    });
  });

  it("keeps two people's repeated calls apart by grant, not by the app both use", async () => {
    await start();
    chatFails = true; // an occurrence that failed keeps its retry key
    const tools = createConnectorTools(new TrinityClient(backendUrl), true);
    const keys: unknown[] = [];
    for (const grant of [GRANT, OTHER_GRANT, GRANT]) {
      seen = [];
      await tools.ask.execute({ message: "hi" } as any, { session: {
        userId: "x", keyName: "claude.ai", keyId: `signin:${grant}`, agentName: "helper", scope: "oauth", mcpApiKey: access("A", grant),
      } } as any).catch(() => {});
      keys.push(seen.find((s) => /chat/.test(s.url))?.headers["idempotency-key"]);
    }
    assert.ok(keys[0] && keys[1] && keys[0] !== keys[1], String(keys));
    assert.equal(keys[2], keys[0], "the same person's repeat is the same occurrence");
  });

  it("is wired in the real entry point", async (t) => {
    const outside = Object.values(networkInterfaces()).flat()
      .find((i) => i?.family === "IPv4" && !i.internal && classifyPeer(i.address) === "off-box")?.address;
    if (!outside) return t.skip("this machine has no address that counts as outside");
    const child = spawn(process.execPath, ["--import", "tsx", fileURLToPath(new URL("./index.ts", import.meta.url))], {
      env: { ...process.env, TRINITY_API_URL: backendUrl, INTERNAL_API_SECRET: SECRET, MCP_PORT: String(port),
        MCP_REQUIRE_API_KEY: "true", MCP_INLINE_AUTH_ENABLED: "true", MCP_TRANSPORT: "httpStream", MCP_HOST: "0.0.0.0" },
      stdio: "ignore",
    });
    try {
      let status = 0, pointer: string | null = null;
      for (let i = 0; i < 100 && !status; i++) {
        await new Promise((r) => setTimeout(r, 100));
        // `fetch` does not let a caller name the host, so this asks with http.
        await new Promise<void>((resolve) => {
          const req = http.request({ host: outside, port, path: "/mcp", method: "POST", agent: false,
            headers: { host: "trinity.example.com", "content-type": "application/json" } }, (res) => {
            status = res.statusCode ?? 0;
            pointer = (res.headers["www-authenticate"] as string) ?? null;
            res.resume();
            res.on("end", resolve);
          });
          req.on("error", () => resolve());
          req.end("{}");
        });
      }
      assert.equal(status, 401);
      assert.equal(pointer, `Bearer resource_metadata="${POINTER}"`);
    } finally {
      child.kill("SIGKILL");
    }
  });
});
