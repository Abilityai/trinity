/**
 * #4060 — keyed MCP sessions survive an MCP server restart.
 *
 * The restart cases run a REAL fastmcp server behind the session front, stop
 * it, start a fresh one on the same port with the same secret, and drive a real
 * `StreamableHTTPClientTransport` client across the gap — the shape that broke
 * every connected client on every redeploy. The Trinity backend is a stub; what
 * is under test is solely the session layer.
 */
import { strict as assert } from "node:assert";
import { after, afterEach, before, beforeEach, describe, it } from "node:test";
import http, { createServer as createHttpServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

import { createServer } from "./server.js";
import {
  bearerKey,
  createSessionIdCodec,
  idPrefix,
  offBoxAlwaysOpen,
  parsedPath,
  REVIVE_MAX_AGE_MS,
  PEER_CLASS_HEADER,
  startWithSessionFront,
  type SessionFront,
  type SessionFrontOptions,
} from "./session-front.js";
import { OFF_MESSAGE, REASON_NO_SECRET, type PeerClass, type SignInSource, type Verdict } from "./external-access.js";

/** The Cloudflare request headers, as a literal: a name dropped from the source must fail a case, not remove one. */
const CLOUDFLARE_HEADERS = ["cf-connecting-ip", "cf-ray", "cdn-loop"];

/** ent#1101 — a verdict source for the #4060 cases, which are about sessions, not the gate. */
const alwaysOn = { cached: () => ({ kind: "on", source: "test" }) as Verdict, verdict: async () => ({ kind: "on", source: "test" }) as Verdict };
const alwaysOff = { cached: () => ({ kind: "off", source: "default" }) as Verdict, verdict: async () => ({ kind: "off", source: "default" }) as Verdict };

const SECRET = "test-internal-secret-4060";
const KEY_A = "trinity_mcp_key_a";
const KEY_B = "trinity_mcp_key_b";
const KEY_C = "trinity_mcp_key_c";

// ---------------------------------------------------------------------------
// The id codec
// ---------------------------------------------------------------------------

describe("#4060 the listener capture still has something to capture", () => {
  it("mcp-proxy creates its server through the default http import with a request listener", async () => {
    // startWithSessionFront swaps `http.createServer` for the duration of
    // `start()`. If a library upgrade stops calling it this way, revival turns
    // itself off (fail closed) — and this test says why.
    const { readFileSync, readdirSync } = await import("node:fs");
    const dir = new URL("../node_modules/mcp-proxy/dist/", import.meta.url);
    const src = readdirSync(dir).filter((f) => f.endsWith(".mjs")).map((f) => readFileSync(new URL(f, dir), "utf8")).join("\n");
    assert.match(src, /^import http from "http";/m);
    assert.match(src, /http\.createServer\(requestListener\)/);
  });
});

describe("#4060 signed session ids", () => {
  const codec = createSessionIdCodec(SECRET);
  const now = Date.UTC(2026, 9, 28);

  it("verifies only for the key it was issued to", () => {
    const id = codec.issue(KEY_A, now);
    assert.equal(codec.verify(id, KEY_A), Math.floor(now / 1000) * 1000);
    assert.equal(codec.verify(id, KEY_B), undefined);
  });

  it("is useless under another instance secret", () => {
    const id = codec.issue(KEY_A, now);
    assert.equal(createSessionIdCodec("another-secret").verify(id, KEY_A), undefined);
  });

  it("refuses a tampered, truncated, re-prefixed or non-canonical id", () => {
    const id = codec.issue(KEY_A, now);
    const [p, rand, issued, tag] = id.split(".");
    const flip = (s: string) => (s[0] === "A" ? "B" : "A") + s.slice(1);
    const forged = [
      [p, flip(rand), issued, tag],
      [p, rand, flip(issued), tag],
      [p, rand, issued, flip(tag)],
      ["t2", rand, issued, tag],
      [p, rand, issued],
      [p, rand, issued, tag, "x"],
      [p, rand + "=", issued, tag],
      [p, rand, issued, tag.slice(0, -1)],
    ].map((parts) => parts.join("."));
    // Node's base64url decoder ignores the unused low bits of the last char:
    // a different string can decode to the SAME bytes. It must not verify.
    const last = tag.at(-1)!;
    const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    const twin = alphabet[(alphabet.indexOf(last) ^ 1) % 64];
    forged.push([p, rand, issued, tag.slice(0, -1) + twin].join("."));
    for (const f of forged) assert.equal(codec.verify(f, KEY_A), undefined, f);
    assert.equal(codec.verify(crypto.randomUUID(), KEY_A), undefined, "a raw UUID is not ours");
  });

  it("logs only an 8-character prefix", () => {
    const id = codec.issue(KEY_A, now);
    assert.equal(idPrefix(id).length, 8);
    assert.ok(!idPrefix(id).includes(id.split(".")[3]));
  });

  it("applies server.ts's exact keyed/keyless predicate", () => {
    assert.equal(bearerKey(`Bearer ${KEY_A}`), KEY_A);
    assert.equal(bearerKey("Basic abc"), undefined, "a non-Bearer header is the anonymous tier");
    assert.equal(bearerKey("bearer abc"), undefined);
    assert.equal(bearerKey(undefined), undefined);
  });
});

// ---------------------------------------------------------------------------
// Real servers across a restart
// ---------------------------------------------------------------------------

describe("#4060 keyed sessions survive a restart (real transport)", () => {
  let backend: Server;
  let backendUrl: string;
  let port: number;
  let mcp: { stop: () => Promise<void> } | undefined;
  let front: SessionFront;
  let validateCalls = 0;
  let revoked = new Set<string>();
  let auditRows: any[] = [];

  const users: Record<string, string> = { [KEY_A]: "42", [KEY_B]: "43", [KEY_C]: "44" };

  before(async () => {
    backend = createHttpServer((req, res) => {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const send = (status: number, payload: unknown) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(payload));
        };
        if (req.url === "/api/mcp/validate") {
          validateCalls++;
          const key = bearerKey(req.headers.authorization);
          if (!key || !users[key] || revoked.has(key)) return send(401, { detail: "invalid" });
          return send(200, {
            valid: true,
            key_id: `id-${users[key]}`,
            user_id: users[key],
            user_email: `user${users[key]}@example.com`,
            key_name: `key-${users[key]}`,
            scope: "user",
          });
        }
        if (req.url === "/api/internal/audit") {
          auditRows.push(JSON.parse(body || "{}"));
          return send(200, {});
        }
        if (req.url === "/api/agents") return send(200, []);
        return send(200, {});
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
    await mcp?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  beforeEach(() => {
    revoked = new Set();
    auditRows = [];
  });

  async function start(secret = SECRET, extra: Partial<SessionFrontOptions> = {}): Promise<void> {
    const { server } = await createServer({
      trinityApiUrl: backendUrl,
      requireApiKey: true,
      inlineAuthEnabled: true,
      internalApiSecret: secret,
      port,
    });
    front = await startWithSessionFront(
      () => server.start({ transportType: "httpStream", httpStream: { port, host: "127.0.0.1" } }),
      { secret, host: "127.0.0.1", port, externalAccess: alwaysOn, ...extra }
    );
    server.on("disconnect", (event: any) => front.innerClosed(event?.session?.sessionId));
    mcp = server;
  }

  async function restart(secret = SECRET, extra: Partial<SessionFrontOptions> = {}): Promise<void> {
    await mcp?.stop();
    mcp = undefined;
    await new Promise((r) => setTimeout(r, 150)); // let pooled client sockets see the close
    await start(secret, extra);
  }

  /** One JSON-RPC POST on a fresh connection (no pooled socket across restarts). */
  function rpc(method: string, opts: { sessionId?: string; key?: string; authorization?: string; params?: unknown } = {}): Promise<{ status: number; sessionId?: string; body: string; headers: http.IncomingHttpHeaders }> {
    return new Promise((resolve, reject) => {
      const headers: Record<string, string> = {
        "content-type": "application/json",
        accept: "application/json, text/event-stream",
        "mcp-protocol-version": "2025-06-18",
      };
      if (opts.sessionId) headers["mcp-session-id"] = opts.sessionId;
      if (opts.key) headers.authorization = `Bearer ${opts.key}`;
      if (opts.authorization) headers.authorization = opts.authorization;
      const body = method === "initialize"
        ? { jsonrpc: "2.0", id: 1, method, params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } } }
        : { jsonrpc: "2.0", id: 1, method, params: opts.params ?? {} };
      const req = http.request({ host: "127.0.0.1", port, path: "/mcp", method: "POST", headers, agent: false }, (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, sessionId: res.headers["mcp-session-id"] as string | undefined, body: data, headers: res.headers }));
      });
      req.on("error", reject);
      req.end(JSON.stringify(body));
    });
  }

  async function keyedSession(key: string): Promise<string> {
    const init = await rpc("initialize", { key });
    assert.equal(init.status, 200, init.body);
    assert.ok(init.sessionId?.startsWith("t1."), `a keyed session gets a signed id, got ${init.sessionId}`);
    await rpc("notifications/initialized", { key, sessionId: init.sessionId });
    return init.sessionId!;
  }

  const toolNames = (body: string): string[] => {
    const data = body.split("\n").find((l) => l.startsWith("data:"));
    return (JSON.parse(data ? data.slice(5) : body).result?.tools ?? []).map((t: any) => t.name);
  };

  it("a real client keeps its session id and its next tool call succeeds after a restart", async () => {
    await start();
    assert.equal(front.active, true, "the listener was captured");
    const client = new Client({ name: "restart-client", version: "1.0.0" });
    const transport = new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${port}/mcp`), {
      requestInit: { headers: { Authorization: `Bearer ${KEY_A}` } },
    });
    await client.connect(transport);
    const before = transport.sessionId;
    assert.ok(before?.startsWith("t1."));
    const toolsBefore = (await client.listTools()).tools.map((t) => t.name).sort();
    await client.callTool({ name: "list_agents", arguments: {} });

    await restart();
    const validationsBefore = validateCalls;
    const result: any = await client.callTool({ name: "list_agents", arguments: {} });
    assert.ok(!result.isError, JSON.stringify(result));
    assert.equal(transport.sessionId, before, "the client never noticed: same session id");
    assert.deepEqual((await client.listTools()).tools.map((t) => t.name).sort(), toolsBefore, "the key's tool list");

    const revivals = auditRows.filter((r) => r.event_action === "session_revived");
    assert.equal(revivals.length, 1, "one revival, then the revived session is reused");
    assert.equal(revivals[0].event_type, "mcp_operation");
    assert.equal(revivals[0].mcp_key_name, "key-42");
    assert.equal(revivals[0].target_id, idPrefix(before!));
    assert.ok(!JSON.stringify(revivals[0]).includes(before!), "the full session id is never audited");
    assert.ok(validateCalls > validationsBefore, "every request still re-validates the key");
    await client.close();
  });

  it("refuses a revived id to another key, to no key, and to a tampered id", async () => {
    const x = await keyedSession(KEY_A);
    await restart();
    assert.equal((await rpc("tools/list", { key: KEY_B, sessionId: x })).status, 404, "another valid key");
    assert.equal((await rpc("tools/list", { sessionId: x })).status !== 200, true, "no key");
    const tampered = x.slice(0, -2) + (x.at(-2) === "A" ? "B" : "A") + x.at(-1);
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: tampered })).status, 404, "tampered");
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: crypto.randomUUID() })).status, 404, "a client-chosen id");
    // The rightful key still gets it back.
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: x })).status, 200);
    assert.equal((await rpc("tools/list", { key: KEY_B, sessionId: x })).status, 404, "bound once revived");
  });

  it("binds a LIVE session to its key (another valid key used to take it over)", async () => {
    const x = await keyedSession(KEY_A);
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: x })).status, 200);
    assert.equal((await rpc("tools/list", { key: KEY_B, sessionId: x })).status, 404);
    assert.equal((await rpc("tools/call", { key: KEY_B, sessionId: x, params: { name: "list_agents", arguments: {} } })).status, 404);
  });

  it("never revives an anonymous session", async () => {
    const init = await rpc("initialize");
    assert.equal(init.status, 200, init.body);
    assert.ok(init.sessionId && !init.sessionId.startsWith("t1."), "a keyless session is never signed");
    assert.equal((await rpc("tools/list", { sessionId: init.sessionId })).status, 200);
    await restart();
    assert.equal((await rpc("tools/list", { sessionId: init.sessionId })).status, 404);
    assert.equal((await rpc("tools/list", { sessionId: init.sessionId, key: KEY_A })).status, 404, "nor with a key");
  });

  it("a revoked key fails on a revived session exactly as on a fresh one", async () => {
    const x = await keyedSession(KEY_C);
    await restart();
    revoked.add(KEY_C);
    const fresh = await rpc("initialize", { key: KEY_C });
    const revived = await rpc("tools/list", { key: KEY_C, sessionId: x });
    assert.equal(revived.status, fresh.status);
    assert.notEqual(revived.status, 200);
    assert.notEqual(revived.status, 404, "an auth failure, not a lost session");
  });

  /** The inner (library) session for the most recent keyed session. */
  const latestInnerSession = (): any => {
    const sessions: any[] = (mcp as any).sessions;
    return sessions[sessions.length - 1];
  };

  it("never shows a keyed client its inner session id, and never accepts one directly", async () => {
    const x = await keyedSession(KEY_A);
    const res = await rpc("tools/list", { key: KEY_A, sessionId: x });
    assert.equal(res.status, 200);
    assert.ok(res.sessionId === undefined || res.sessionId === x, `got ${res.sessionId}`);
    const innerId: string = latestInnerSession().sessionId;
    assert.ok(innerId && innerId !== x);
    assert.equal((await rpc("tools/list", { sessionId: innerId })).status, 404, "keyless with the inner id");
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: innerId })).status, 404, "keyed with the inner id");
  });

  it("revives a session the library dropped (idle reap) without a restart", async () => {
    const x = await keyedSession(KEY_A);
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: x })).status, 200);
    const session = latestInnerSession();
    const reaped = session.sessionId;
    await session.close(); // what mcp-proxy's idle reaper does; fastmcp emits `disconnect`
    await new Promise((r) => setTimeout(r, 100));
    const res = await rpc("tools/list", { key: KEY_A, sessionId: x });
    assert.equal(res.status, 200, res.body);
    assert.notEqual(latestInnerSession().sessionId, reaped, "a fresh inner session");
  });

  it("does not revive an explicitly deleted session in the same process", async () => {
    const x = await keyedSession(KEY_A);
    const del = await new Promise<number>((resolve) => {
      http.request({ host: "127.0.0.1", port, path: "/mcp", method: "DELETE", headers: { authorization: `Bearer ${KEY_A}`, "mcp-session-id": x, "mcp-protocol-version": "2025-06-18" }, agent: false }, (r) => { r.resume(); resolve(r.statusCode ?? 0); }).end();
    });
    assert.equal(del, 200);
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: x })).status, 404);
  });

  it("refuses an id past the maximum age", async () => {
    const old = createSessionIdCodec(SECRET).issue(KEY_A, Date.now() - REVIVE_MAX_AGE_MS - 60_000);
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: old })).status, 404);
  });

  it("rejects a request carrying two session ids", async () => {
    const x = await keyedSession(KEY_A);
    const status = await new Promise<number>((resolve) => {
      const req = http.request({ host: "127.0.0.1", port, path: "/mcp", method: "POST", agent: false, headers: [
        "content-type", "application/json", "accept", "application/json, text/event-stream",
        "authorization", `Bearer ${KEY_A}`, "mcp-session-id", x, "mcp-session-id", crypto.randomUUID(),
      ] as any }, (r) => { r.resume(); resolve(r.statusCode ?? 0); });
      req.end(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list", params: {} }));
    });
    assert.equal(status, 400);
  });

  it("with no secret, behaves exactly as before: a restart loses the session", async () => {
    await restart("");
    assert.equal(front.active, false);
    const init = await rpc("initialize", { key: KEY_A });
    assert.ok(init.sessionId && !init.sessionId.startsWith("t1."));
    await restart("");
    assert.equal((await rpc("tools/list", { key: KEY_A, sessionId: init.sessionId })).status, 404);
    await restart();
  });

  it("ent#1101: the nonce-marked revival requests run BEFORE the external-access gate", async () => {
    // The classifier calls exactly the synthetic (nonce-marked) requests
    // off-box, with the switch OFF. Were the gate ahead of the nonce check,
    // the revival initialize would be refused and the client would get 404.
    const id = await keyedSession(KEY_A);
    await restart(SECRET, {
      externalAccess: alwaysOff,
      classifyPeer: (req) => ("x-trinity-session-front" in req.headers ? "off-box" : "on-box"),
    });
    const r = await rpc("tools/list", { key: KEY_A, sessionId: id });
    assert.equal(r.status, 200, r.body);
    await restart();
  });

  it("tool lists stay per key on revival", async () => {
    const x = await keyedSession(KEY_A);
    const listed = toolNames((await rpc("tools/list", { key: KEY_A, sessionId: x })).body);
    await restart();
    assert.deepEqual(toolNames((await rpc("tools/list", { key: KEY_A, sessionId: x })).body).sort(), listed.sort());
  });

  // -------------------------------------------------------------------------
  // ent#1101 — the gate over the REAL fastmcp server: an allowlist on the
  // parsed path. mcp-proxy routes on `new URL(req.url, "http://localhost")
  // .pathname`, which resolves dot segments, percent-encoded dots and
  // absolute-form targets, and it serves the legacy SSE transport at `/sse` +
  // `/messages` beside `/mcp`; a raw-string match on `/mcp` let every one of
  // those spellings through. The stub listener below answers every path, so
  // only the real server can prove the door is shut.
  // -------------------------------------------------------------------------

  describe("ent#1101 off-box requests are refused on the PARSED path, as an allowlist (real fastmcp server)", () => {
    let verdict: Verdict = { kind: "off", source: "default" };
    const switchable = { cached: () => verdict, verdict: async () => verdict };
    /** The peer class comes from a test header: one server serves on-box set-up and off-box probes. */
    const peerByHeader = (req: http.IncomingMessage): PeerClass => (req.headers["x-test-peer"] === "off-box" ? "off-box" : "on-box");

    before(async () => {
      verdict = { kind: "off", source: "default" };
      await restart(SECRET, { externalAccess: switchable, classifyPeer: peerByHeader });
    });

    const initBody = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } } });

    function raw(method: string, path: string, peer: PeerClass, headers: Record<string, string> = {}, body = initBody): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: string }> {
      return new Promise((resolve, reject) => {
        // A refusal is answered by the gate itself; a request wrongly let
        // through reaches mcp-proxy, and `GET /sse` then streams forever.
        const signal = AbortSignal.timeout(2000);
        const req = http.request(
          {
            host: "127.0.0.1",
            port,
            path,
            method,
            agent: false,
            signal,
            headers: {
              "content-type": "application/json",
              accept: "application/json, text/event-stream",
              "mcp-protocol-version": "2025-06-18",
              authorization: `Bearer ${KEY_A}`,
              "x-test-peer": peer,
              ...headers,
            },
          },
          (res) => {
            let data = "";
            res.on("data", (c) => {
              data += c;
              // An SSE stream has no end: the first event is the proof.
              if (res.headers["content-type"]?.startsWith("text/event-stream") && data.includes("\n\n")) res.destroy();
            });
            res.on("end", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: data }));
            res.on("close", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: data }));
          }
        );
        req.on("error", (err) => {
          if (signal.aborted) reject(new assert.AssertionError({ message: `${method} ${path} (${peer}): no answer from the gate within 2000 ms — let through instead of refused` }));
          else reject(err);
        });
        req.end(method === "GET" || method === "HEAD" || method === "DELETE" ? undefined : body);
      });
    }

    /** Every spelling the validator drove past the raw-string gate, plus the SSE transport. */
    const BYPASS_SPELLINGS: Array<[string, string]> = [
      ["POST", "/x/../mcp"],
      ["POST", "/./mcp"],
      ["POST", "/%2e/mcp"],
      ["POST", "http://127.0.0.1/mcp"],
      ["GET", "/sse"],
      ["POST", "/messages?sessionId=x"],
      ["POST", "/mcpx"],
      ["GET", "/ping"],
    ];

    it("on-box + off: /mcp and its dot-segment spelling both reach the real server (the resolver is real)", async () => {
      const init = await raw("POST", "/mcp", "on-box");
      assert.equal(init.status, 200, init.body);
      const sid = init.headers["mcp-session-id"] as string;
      assert.ok(sid?.startsWith("t1."));
      const viaDots = await raw("POST", "/x/../mcp", "on-box", { "mcp-session-id": sid }, JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }));
      assert.equal(viaDots.status, 200, `mcp-proxy routes /x/../mcp to /mcp: ${viaDots.body}`);
      assert.equal(viaDots.headers["x-trinity-refusal"], undefined);
    });

    it("off-box + off: every bypass spelling and the SSE transport are refused 403 with the refusal header", async () => {
      for (const [method, path] of BYPASS_SPELLINGS) {
        const r = await raw(method, path, "off-box");
        assert.equal(r.status, 403, `${method} ${path} → ${r.status} ${r.body.slice(0, 120)}`);
        assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off", `${method} ${path}`);
        assert.equal(r.headers["mcp-session-id"], undefined, `${method} ${path}: no session was created`);
        assert.deepEqual(JSON.parse(r.body), { jsonrpc: "2.0", error: { code: -32003, message: OFF_MESSAGE }, id: null }, `${method} ${path}`);
      }
      const plain = await raw("POST", "/mcp", "off-box");
      assert.equal(plain.status, 403);
    });

    it("off-box + off: DELETE on the parsed /mcp passes (session clean-up, T4) and the health path passes", async () => {
      const init = await raw("POST", "/mcp", "on-box");
      assert.equal(init.status, 200, init.body);
      const sid = init.headers["mcp-session-id"] as string;
      const del = await raw("DELETE", "/mcp", "off-box", { "mcp-session-id": sid });
      assert.equal(del.status, 200, `DELETE /mcp → ${del.status} ${del.body}`);
      assert.equal(del.headers["x-trinity-refusal"], undefined);
      const health = await raw("GET", "/health", "off-box");
      assert.equal(health.status, 200, health.body);
      assert.equal(health.headers["x-trinity-refusal"], undefined);
      assert.match(health.body, /Ok/);
      assert.equal((await raw("HEAD", "/health", "off-box")).status, 200, "the Dockerfile healthcheck is a wget --spider (HEAD)");
    });

    it("off-box + unverified: the same spellings are 503 + Retry-After", async () => {
      verdict = { kind: "unverified", reason: REASON_NO_SECRET };
      try {
        for (const [method, path] of [...BYPASS_SPELLINGS, ["POST", "/mcp"] as [string, string]]) {
          const r = await raw(method, path, "off-box");
          assert.equal(r.status, 503, `${method} ${path} → ${r.status}`);
          assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_unverified", `${method} ${path}`);
          assert.equal(r.headers["retry-after"], "5", `${method} ${path}`);
          assert.equal(r.headers["mcp-session-id"], undefined, `${method} ${path}`);
        }
        assert.equal((await raw("GET", "/health", "off-box")).status, 200, "the healthcheck never waits on the backend");
      } finally {
        verdict = { kind: "off", source: "default" };
      }
    });

    it("off-box + on: /mcp passes", async () => {
      verdict = { kind: "on", source: "settings" };
      try {
        const init = await raw("POST", "/mcp", "off-box");
        assert.equal(init.status, 200, init.body);
        assert.ok((init.headers["mcp-session-id"] as string)?.startsWith("t1."));
      } finally {
        verdict = { kind: "off", source: "default" };
      }
    });

    it("on-box + a Cloudflare header: refused like an off-box caller while off, served while on", async () => {
      for (const name of CLOUDFLARE_HEADERS) {
        for (const [method, path] of [...BYPASS_SPELLINGS, ["POST", "/mcp"] as [string, string]]) {
          const r = await raw(method, path, "on-box", { [name]: "x" });
          assert.equal(r.status, 403, `${name}: ${method} ${path} → ${r.status} ${r.body.slice(0, 120)}`);
          assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off", `${name}: ${method} ${path}`);
          assert.equal(r.headers["mcp-session-id"], undefined, `${name}: ${method} ${path}: no session was created`);
        }
      }
      const health = await raw("GET", "/health", "on-box", { "cf-ray": "x" });
      assert.equal(health.status, 200, health.body);
      assert.equal(health.headers["x-trinity-refusal"], undefined);
      verdict = { kind: "on", source: "settings" };
      try {
        const init = await raw("POST", "/mcp", "on-box", { "cf-ray": "x" });
        assert.equal(init.status, 200, init.body);
        const sid = init.headers["mcp-session-id"] as string;
        assert.ok(sid?.startsWith("t1."));
        verdict = { kind: "off", source: "default" };
        const del = await raw("DELETE", "/mcp", "on-box", { "cf-ray": "x", "mcp-session-id": sid });
        assert.equal(del.status, 200, `DELETE /mcp → ${del.status} ${del.body}`);
      } finally {
        verdict = { kind: "off", source: "default" };
      }
    });
  });
});

// ---------------------------------------------------------------------------
// ent#1101 — the external-access gate, over the real captured http listener
// ---------------------------------------------------------------------------

describe("ent#1101 off-box requests are refused while external access is off (stub listener behind the real captured http.createServer)", () => {
  let srv: Server | undefined;
  let port = 0;
  const seen: Array<{ method?: string; url?: string; headers: http.IncomingHttpHeaders; raw: string[]; body: string }> = [];

  /** `peer: "socket"` leaves the peer rule to the real `classifyPeer` (the test client is loopback, so on-box). */
  async function boot(o: { secret?: string; verdict: Verdict | (() => Verdict | undefined); peer: PeerClass | "socket" | ((req: http.IncomingMessage) => PeerClass); asyncVerdict?: () => Promise<Verdict>; signIn?: SignInSource }): Promise<SessionFront> {
    const cached = typeof o.verdict === "function" ? o.verdict : () => o.verdict as Verdict;
    const source = { cached, verdict: o.asyncVerdict ?? (async () => cached()!) };
    return startWithSessionFront(
      async () => {
        srv = http.createServer((req, res) => {
          let body = "";
          req.on("data", (c) => (body += c));
          req.on("end", () => {
            seen.push({ method: req.method, url: req.url, headers: req.headers, raw: req.rawHeaders, body });
            res.writeHead(200, { "content-type": "application/json" }).end("{}");
          });
        });
        await new Promise<void>((r) => srv!.listen(0, "127.0.0.1", () => r()));
        port = (srv!.address() as AddressInfo).port;
      },
      {
        secret: o.secret ?? SECRET, host: "127.0.0.1", port: 0, externalAccess: source, signIn: o.signIn,
        classifyPeer: o.peer === "socket" ? undefined : typeof o.peer === "function" ? o.peer : () => o.peer as PeerClass,
      }
    );
  }

  afterEach(async () => {
    if (srv) await new Promise<void>((r) => srv!.close(() => r()));
    srv = undefined;
    seen.length = 0;
  });

  // `timeoutMs` bounds a request the gate must answer itself: a refusal that
  // is wrongly passed through reaches the inner stub and may never answer, so
  // without a bound the case hangs until the file timeout instead of failing.
  function hit(method: string, path: string, headers: Record<string, string> = {}, body = '{"jsonrpc":"2.0","id":1,"method":"ping"}', timeoutMs?: number): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: string }> {
    return new Promise((resolve, reject) => {
      const signal = timeoutMs === undefined ? undefined : AbortSignal.timeout(timeoutMs);
      const req = http.request({ host: "127.0.0.1", port, path, method, headers: { "content-type": "application/json", ...headers }, agent: false, signal }, (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: data }));
      });
      req.on("error", (err) => {
        if (signal?.aborted) {
          reject(new assert.AssertionError({ message: `${method} ${path}: no answer from the gate within ${timeoutMs} ms — the request was let through instead of refused` }));
        } else {
          reject(err);
        }
      });
      req.end(method === "GET" || method === "HEAD" || method === "DELETE" ? undefined : body);
    });
  }

  const REFUSAL_BOUND_MS = 2000;
  const off: Verdict = { kind: "off", source: "default" };
  const on: Verdict = { kind: "on", source: "settings" };
  const unverified: Verdict = { kind: "unverified", reason: REASON_NO_SECRET };

  it("off-box + off → 403, the named refusal header and the exact JSON-RPC body", async () => {
    await boot({ verdict: off, peer: "off-box" });
    const r = await hit("POST", "/mcp", {}, undefined, REFUSAL_BOUND_MS);
    assert.equal(r.status, 403);
    assert.equal(r.headers["content-type"], "application/json");
    assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off");
    assert.deepEqual(JSON.parse(r.body), { jsonrpc: "2.0", error: { code: -32003, message: OFF_MESSAGE }, id: null });
    assert.match(OFF_MESSAGE, /Settings → MCP Keys → External MCP access/);
    assert.equal(seen.length, 0, "never reached the inner listener");
  });

  it("off-box + unverified → 503 + Retry-After: 5, naming the reason", async () => {
    await boot({ verdict: unverified, peer: "off-box" });
    const r = await hit("POST", "/mcp", {}, undefined, REFUSAL_BOUND_MS);
    assert.equal(r.status, 503);
    assert.equal(r.headers["retry-after"], "5");
    assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_unverified");
    assert.match(JSON.parse(r.body).error.message, /INTERNAL_API_SECRET is not set/);
    assert.equal(seen.length, 0);
  });

  it("on-box + off → passes (agents are never asked)", async () => {
    await boot({ verdict: off, peer: "on-box" });
    assert.equal((await hit("POST", "/mcp")).status, 200);
    assert.equal(seen.length, 1);
  });

  it("off-box + on → passes", async () => {
    await boot({ verdict: on, peer: "off-box" });
    assert.equal((await hit("POST", "/mcp")).status, 200);
    assert.equal(seen[0]?.url, "/mcp");
  });

  it("DELETE passes while off (a client may clean its session up after a toggle-off)", async () => {
    await boot({ verdict: off, peer: "off-box" });
    assert.equal((await hit("DELETE", "/mcp", { "mcp-session-id": "x" })).status, 200);
    assert.equal(seen[0]?.method, "DELETE");
  });

  it("is an allowlist on the PARSED path: everything off-box is refused except GET/HEAD on the health path and DELETE on /mcp", async () => {
    await boot({ verdict: off, peer: "off-box" });
    const refused: Array<[string, string, Record<string, string>?]> = [
      ["GET", "/mcp", { accept: "text/event-stream" }],
      ["POST", "/mcp/sub"],
      ["POST", "/mcp?x=1"],
      ["POST", "/mcpx"],
      ["POST", "/sse"],
      ["GET", "/sse"],
      ["POST", "/messages?sessionId=x"],
      ["POST", "/x/../mcp"],
      ["POST", "/./mcp"],
      ["POST", "/%2e/mcp"],
      ["POST", "http://127.0.0.1/mcp"],
      ["POST", "//evil/mcp"],
      ["POST", "/health"],
      ["POST", "/health/../mcp"],
      ["DELETE", "/mcpx"],
      ["DELETE", "/mcp/sub"],
      ["GET", "/ping"],
      ["OPTIONS", "/mcp"],
      ["GET", "/"],
    ];
    for (const [method, path, headers] of refused) {
      const r = await hit(method, path, headers, undefined, REFUSAL_BOUND_MS);
      assert.equal(r.status, 403, `${method} ${path} → ${r.status}`);
      assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off", `${method} ${path}`);
    }
    assert.equal(seen.length, 0, "none reached the inner listener");
    assert.equal((await hit("GET", "/health")).status, 200);
    assert.equal((await hit("HEAD", "/health")).status, 200);
    assert.equal((await hit("GET", "/health?probe=1")).status, 200, "the query is not part of the path");
    assert.equal((await hit("DELETE", "/mcp", { "mcp-session-id": "x" })).status, 200);
    assert.equal((await hit("DELETE", "/x/../mcp", { "mcp-session-id": "x" })).status, 200, "DELETE is decided on the parsed path too");
    assert.equal(seen.length, 5);
  });

  it("an unparsable request target is refused, never forwarded", () => {
    // Node's parser lets these through to the listener; WHATWG URL does not parse them.
    for (const target of ["http://[::1/mcp", "http://a:b@/mcp"]) {
      assert.equal(parsedPath(target), undefined, target);
      assert.equal(offBoxAlwaysOpen("DELETE", target), false, target);
      assert.equal(offBoxAlwaysOpen("GET", target), false, target);
    }
    assert.equal(parsedPath("/x/../mcp"), "/mcp");
    assert.equal(parsedPath("/%2e/mcp"), "/mcp");
    assert.equal(parsedPath("http://h/mcp?x=1"), "/mcp");
    assert.equal(parsedPath(undefined), "/");
    assert.equal(offBoxAlwaysOpen("GET", "/health"), true);
    assert.equal(offBoxAlwaysOpen("HEAD", "/health"), true);
    assert.equal(offBoxAlwaysOpen("POST", "/health"), false);
    assert.equal(offBoxAlwaysOpen("DELETE", "/mcp"), true);
    assert.equal(offBoxAlwaysOpen("DELETE", "/mcp/"), false);
    assert.equal(offBoxAlwaysOpen("POST", "/mcp"), false);
    assert.equal(offBoxAlwaysOpen(undefined, "/health"), false);
  });

  it("strips an incoming x-trinity-peer-class and sets its own on the forwarded request", async () => {
    await boot({ verdict: on, peer: "off-box" });
    await hit("POST", "/mcp", { [PEER_CLASS_HEADER]: "on-box" });
    assert.equal(seen[0].headers[PEER_CLASS_HEADER], "off-box");
    const rawNames = seen[0].raw.filter((_, i) => i % 2 === 0).map((n) => n.toLowerCase());
    assert.equal(rawNames.filter((n) => n === PEER_CLASS_HEADER).length, 1, "exactly one copy");
    seen.length = 0;
    await hit("GET", "/health");
    assert.equal(seen[0].headers[PEER_CLASS_HEADER], "off-box", "stamped on every forwarded request");
  });

  it("the listener is captured with secret '' too: the gate runs without session revival", async () => {
    const front = await boot({ secret: "", verdict: off, peer: "off-box" });
    assert.equal(front.active, false);
    assert.equal((await hit("POST", "/mcp")).status, 403);
    assert.equal((await hit("GET", "/health")).status, 200);
  });

  it("a stale cache waits for the verdict and still delivers the body to the inner listener", async () => {
    let resolveVerdict!: (v: Verdict) => void;
    await boot({ verdict: () => undefined, peer: "off-box", asyncVerdict: () => new Promise<Verdict>((r) => (resolveVerdict = r)) });
    const pending = hit("POST", "/mcp", {}, '{"jsonrpc":"2.0","id":7,"method":"ping"}');
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(seen.length, 0, "held until the verdict arrives");
    resolveVerdict(on);
    assert.equal((await pending).status, 200);
    assert.equal(seen[0].body, '{"jsonrpc":"2.0","id":7,"method":"ping"}');
    const refused = hit("POST", "/mcp");
    await new Promise((r) => setTimeout(r, 20));
    resolveVerdict(off);
    assert.equal((await refused).status, 403);
  });

  // -------------------------------------------------------------------------
  // A request that came through Cloudflare is an outside caller, whatever
  // address it arrives from. A tunnel route that reaches this server under a
  // name other than the pinned ones arrives from the agent network; the
  // headers Cloudflare adds are the second signal. It can only restrict.
  // -------------------------------------------------------------------------

  describe("an inside peer that carries a Cloudflare request header is an outside caller", () => {
    /** Every `console.warn` line while `fn` runs. */
    async function warnings(fn: () => Promise<void>): Promise<string[]> {
      const lines: string[] = [];
      const original = console.warn;
      console.warn = (...args: unknown[]) => void lines.push(args.map(String).join(" "));
      try {
        await fn();
      } finally {
        console.warn = original;
      }
      return lines;
    }

    for (const name of CLOUDFLARE_HEADERS) {
      it(`on-box + ${name} + off → 403 with the named refusal, never forwarded`, async () => {
        await boot({ verdict: off, peer: "on-box" });
        const r = await hit("POST", "/mcp", { [name]: "x" }, undefined, REFUSAL_BOUND_MS);
        assert.equal(r.status, 403);
        assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off");
        assert.deepEqual(JSON.parse(r.body), { jsonrpc: "2.0", error: { code: -32003, message: OFF_MESSAGE }, id: null });
        assert.equal(seen.length, 0, "never reached the inner listener");
      });
    }

    it("the header name is matched in any case, and its value is not read (empty, or a loopback address)", async () => {
      await boot({ verdict: off, peer: "on-box" });
      for (const headers of [{ "CF-Ray": "" }, { "Cf-Connecting-Ip": "127.0.0.1" }, { "CDN-Loop": "not-cloudflare" }] as Array<Record<string, string>>) {
        const r = await hit("POST", "/mcp", headers, undefined, REFUSAL_BOUND_MS);
        assert.equal(r.status, 403, JSON.stringify(headers));
      }
      assert.equal(seen.length, 0);
    });

    it("on-box + a header + on → served, and forwarded as an off-box request", async () => {
      await boot({ verdict: on, peer: "on-box" });
      assert.equal((await hit("POST", "/mcp", { "cf-connecting-ip": "203.0.113.9" })).status, 200);
      assert.equal(seen.length, 1);
      assert.equal(seen[0].headers[PEER_CLASS_HEADER], "off-box");
    });

    it("on-box + a header + unverified → 503 + Retry-After, as for any outside caller", async () => {
      await boot({ verdict: unverified, peer: "on-box" });
      const r = await hit("POST", "/mcp", { "cdn-loop": "cloudflare" }, undefined, REFUSAL_BOUND_MS);
      assert.equal(r.status, 503);
      assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_unverified");
      assert.equal(r.headers["retry-after"], "5");
      assert.equal(seen.length, 0);
    });

    it("on-box without any of them + off → served as an inside caller, as before", async () => {
      await boot({ verdict: off, peer: "on-box" });
      const r = await hit("POST", "/mcp", { "x-forwarded-for": "203.0.113.9", "x-real-ip": "203.0.113.9", "cf-visitor": "{}" });
      assert.equal(r.status, 200);
      assert.equal(seen[0].headers[PEER_CLASS_HEADER], "on-box");
    });

    it("an off-box peer stays off-box with or without the headers: no header turns it into an inside caller", async () => {
      await boot({ verdict: off, peer: "off-box" });
      for (const headers of [{}, { "cf-ray": "x" }, { "cf-connecting-ip": "127.0.0.1", "cdn-loop": "cloudflare" }] as Array<Record<string, string>>) {
        const r = await hit("POST", "/mcp", headers, undefined, REFUSAL_BOUND_MS);
        assert.equal(r.status, 403, JSON.stringify(headers));
        assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off");
      }
      assert.equal(seen.length, 0);
    });

    it("on-box + a header + off: GET and HEAD /health and DELETE /mcp stay open", async () => {
      await boot({ verdict: off, peer: "on-box" });
      const cf = { "cf-ray": "x" };
      assert.equal((await hit("GET", "/health", cf)).status, 200);
      assert.equal((await hit("HEAD", "/health", cf)).status, 200);
      assert.equal((await hit("DELETE", "/mcp", { ...cf, "mcp-session-id": "x" })).status, 200);
      assert.equal(seen.length, 3);
      assert.equal((await hit("POST", "/health", cf, undefined, REFUSAL_BOUND_MS)).status, 403, "only the probe and the session clean-up");
      assert.equal((await hit("DELETE", "/mcpx", cf, undefined, REFUSAL_BOUND_MS)).status, 403);
      assert.equal(seen.length, 3);
    });

    it("the real peer rule: a loopback caller is inside, and the same caller with a header is outside", async () => {
      await boot({ verdict: off, peer: "socket" });
      assert.equal((await hit("POST", "/mcp")).status, 200, "loopback is on-box by the socket address");
      assert.equal(seen[0].headers[PEER_CLASS_HEADER], "on-box");
      const r = await hit("POST", "/mcp", { "cf-ray": "x" }, undefined, REFUSAL_BOUND_MS);
      assert.equal(r.status, 403);
      assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off");
      assert.equal(seen.length, 1);
    });

    it("warns once per inside address, naming the header and never its value", async () => {
      const lines = await warnings(async () => {
        await boot({ verdict: off, peer: "on-box" });
        await hit("POST", "/mcp", { "cf-connecting-ip": "203.0.113.77" }, undefined, REFUSAL_BOUND_MS);
        await hit("POST", "/mcp", { "cf-ray": "8f0a1b2c3d4e5f60-FRA" }, undefined, REFUSAL_BOUND_MS);
        await hit("GET", "/health", { "cdn-loop": "cloudflare; loops=1" });
      });
      const about = lines.filter((l) => /Cloudflare/.test(l));
      assert.equal(about.length, 1, `one line, got: ${JSON.stringify(lines)}`);
      // "Cloudflare header" is the phrase the docs tell an operator to grep the log for.
      assert.match(about[0], /Cloudflare header cf-connecting-ip/);
      assert.match(about[0], /External MCP access/);
      assert.match(about[0], /Logged once per address, for the first 8 addresses after a start/);
      for (const value of ["203.0.113.77", "8f0a1b2c3d4e5f60", "loops=1"]) assert.ok(!about[0].includes(value), `the line carries no header value (${value})`);
    });

    it("warns for each distinct inside address, for the first 8 after a start, then stays silent and still refuses", async () => {
      const peerAt = (req: http.IncomingMessage): PeerClass => {
        Object.defineProperty(req.socket, "remoteAddress", { value: String(req.headers["x-test-addr"]), configurable: true });
        return "on-box";
      };
      const send = (n: number) => hit("POST", "/mcp", { "x-test-addr": `172.28.0.${n}`, "cf-ray": "x" }, undefined, REFUSAL_BOUND_MS);
      const statuses: number[] = [];
      const lines = await warnings(async () => {
        await boot({ verdict: off, peer: peerAt });
        // An agent's health probe comes first: it must not use up the line of a route that is set up wrong.
        await hit("GET", "/health", { "x-test-addr": "172.28.0.10", "cf-ray": "x" });
        for (const n of [11, 11, 10, 12, 13, 14, 15, 16, 17, 18, 19, 11]) statuses.push((await send(n)).status);
      });
      const named = lines.filter((l) => /Cloudflare header/.test(l)).map((l) => /inside address \(([^)]*)\)/.exec(l)?.[1]);
      assert.deepEqual(named, [10, 11, 12, 13, 14, 15, 16, 17].map((n) => `172.28.0.${n}`));
      assert.deepEqual(new Set(statuses), new Set([403]), "the refusal does not depend on the line");
    });

    it("does not warn for an inside caller without the headers, nor for an off-box peer that carries them", async () => {
      const lines = await warnings(async () => {
        await boot({ verdict: on, peer: (req) => (req.headers["x-test-peer"] === "off-box" ? "off-box" : "on-box") });
        await hit("POST", "/mcp");
        await hit("POST", "/mcp", { "x-test-peer": "off-box", "cf-ray": "x" });
      });
      assert.deepEqual(lines.filter((l) => /Cloudflare/.test(l)), []);
      assert.equal(seen.length, 2);
    });

    it("warns while the switch is on too: the route is set up wrong either way", async () => {
      const lines = await warnings(async () => {
        await boot({ verdict: on, peer: "on-box" });
        assert.equal((await hit("POST", "/mcp", { "cf-ray": "x" })).status, 200);
      });
      assert.equal(lines.filter((l) => /Cloudflare/.test(l)).length, 1);
    });

    it("a refusal by the header is not reported as a Docker bridge peer, and leaves that warning for a real one", async () => {
      // The socket address is given by a test header: the client is always loopback.
      const peerAt = (req: http.IncomingMessage): PeerClass => {
        const addr = String(req.headers["x-test-addr"] ?? "172.28.0.7");
        Object.defineProperty(req.socket, "remoteAddress", { value: addr, configurable: true });
        return addr === "172.28.0.1" ? "off-box" : "on-box";
      };
      const lines = await warnings(async () => {
        await boot({ verdict: off, peer: peerAt });
        assert.equal((await hit("POST", "/mcp", { "cf-ray": "x" }, undefined, REFUSAL_BOUND_MS)).status, 403);
      });
      assert.equal(lines.filter((l) => /Cloudflare/.test(l)).length, 1);
      assert.match(lines.find((l) => /Cloudflare/.test(l))!, /172\.28\.0\.7/, "the line names the socket address");
      assert.deepEqual(lines.filter((l) => /Docker bridge/.test(l)), [], "an agent-network address is not a bridge gateway");
      const later = await warnings(async () => {
        assert.equal((await hit("POST", "/mcp", { "x-test-addr": "172.28.0.1" }, undefined, REFUSAL_BOUND_MS)).status, 403);
      });
      assert.equal(later.filter((l) => /Docker bridge/.test(l)).length, 1, "the bridge warning is still there for a gateway peer");
    });

    it("on-box + a header with a stale cache: held until the verdict arrives, then refused or served by it", async () => {
      let resolveVerdict!: (v: Verdict) => void;
      await boot({ verdict: () => undefined, peer: "on-box", asyncVerdict: () => new Promise<Verdict>((r) => (resolveVerdict = r)) });
      const refused = hit("POST", "/mcp", { "cf-ray": "x" });
      await new Promise((r) => setTimeout(r, 50));
      assert.equal(seen.length, 0, "held, not passed as an inside caller");
      resolveVerdict(off);
      assert.equal((await refused).status, 403);
      const served = hit("POST", "/mcp", { "cf-ray": "x" }, '{"jsonrpc":"2.0","id":9,"method":"ping"}');
      await new Promise((r) => setTimeout(r, 20));
      resolveVerdict(on);
      assert.equal((await served).status, 200);
      assert.equal(seen[0].body, '{"jsonrpc":"2.0","id":9,"method":"ping"}');
      assert.equal((await hit("POST", "/mcp")).status, 200, "without the header nothing is asked");
    });

    it("a header behind more than 1,000 other header lines still counts, whatever this node version does past its default count (22.23.0 and 24.16.0 drop the lines and serve, 22.24 and 24.19 answer 431)", async () => {
      // 1,100 short lines stay under node's 16 KiB header size limit, which answers 431 by itself.
      // `host` goes first: sent last (node's default) a version that drops lines would drop it too, and answer 400 for that.
      const filler = { host: "127.0.0.1", ...Object.fromEntries(Array.from({ length: 1100 }, (_, i) => [`f${i}`, "1"])) };
      await boot({ verdict: off, peer: "socket" });
      const r = await hit("POST", "/mcp", { ...filler, "cf-ray": "x" }, undefined, REFUSAL_BOUND_MS);
      assert.equal(r.status, 403, "the header is the last line of a long request");
      assert.equal(r.headers["x-trinity-refusal"], "external_mcp_access_off");
      assert.equal(seen.length, 0);
      assert.equal((await hit("POST", "/mcp", filler)).status, 200, "the same long request without the header is an inside caller");
      assert.ok(seen[0].raw.length / 2 > 1100, `every header line reached the listener, got ${seen[0].raw.length / 2}`);
    });

    it("the header sent twice on the wire still counts", async () => {
      await boot({ verdict: off, peer: "on-box" });
      const twice = { "cf-ray": ["8f0a1b2c3d4e5f60-FRA", "8f0a1b2c3d4e5f61-FRA"] } as unknown as Record<string, string>;
      assert.equal((await hit("POST", "/mcp", twice, undefined, REFUSAL_BOUND_MS)).status, 403);
    });

    it("warns on the first such request even when it is one the gate leaves open", async () => {
      const lines = await warnings(async () => {
        await boot({ verdict: off, peer: "on-box" });
        assert.equal((await hit("GET", "/health", { "cdn-loop": "cloudflare; loops=1" })).status, 200);
      });
      assert.equal(lines.filter((l) => /Cloudflare header cdn-loop/.test(l)).length, 1, "a route set up wrong shows on a health probe too");
    });

    it("a header refusal on the held path and on a failed read is not reported as a Docker bridge peer either", async () => {
      const peerAt = (req: http.IncomingMessage): PeerClass => {
        const addr = String(req.headers["x-test-addr"] ?? "172.28.0.7");
        Object.defineProperty(req.socket, "remoteAddress", { value: addr, configurable: true });
        return addr === "172.28.0.1" ? "off-box" : "on-box";
      };
      let settle!: { resolve: (v: Verdict) => void; reject: (e: Error) => void };
      const lines = await warnings(async () => {
        await boot({ verdict: () => undefined, peer: peerAt, asyncVerdict: () => new Promise<Verdict>((resolve, reject) => (settle = { resolve, reject })) });
        const held = hit("POST", "/mcp", { "cf-ray": "x" });
        await new Promise((r) => setTimeout(r, 30));
        settle.resolve(off);
        assert.equal((await held).status, 403);
        const failed = hit("POST", "/mcp", { "cf-ray": "x" });
        await new Promise((r) => setTimeout(r, 30));
        settle.reject(new Error("backend unreachable"));
        assert.equal((await failed).status, 503);
      });
      assert.deepEqual(lines.filter((l) => /Docker bridge/.test(l)), []);
      const later = await warnings(async () => {
        const gateway = hit("POST", "/mcp", { "x-test-addr": "172.28.0.1" });
        await new Promise((r) => setTimeout(r, 30));
        settle.resolve(off);
        assert.equal((await gateway).status, 403);
      });
      assert.equal(later.filter((l) => /Docker bridge/.test(l)).length, 1, "still there for a gateway peer");
    });

    it("gets the sign-in pointer of an outside caller: a call without a credential is answered 401 here", async () => {
      const pointer = "https://trinity.example.com/.well-known/oauth-protected-resource/mcp";
      await boot({ verdict: on, peer: "on-box", signIn: { signInAt: () => pointer } });
      const r = await hit("POST", "/mcp", { "cf-ray": "x" }, undefined, REFUSAL_BOUND_MS);
      assert.equal(r.status, 401);
      assert.equal(r.headers["www-authenticate"], `Bearer resource_metadata="${pointer}"`);
      assert.equal(seen.length, 0);
      assert.equal((await hit("POST", "/mcp")).status, 200, "an inside caller without the headers is never pointed anywhere");
      assert.equal(seen.length, 1);
    });
  });

  it("a failed listener capture refuses to start", async () => {
    await assert.rejects(
      startWithSessionFront(async () => {
        srv = http.createServer(); // no request listener to wrap
      }, { secret: SECRET, host: "127.0.0.1", port: 0, externalAccess: alwaysOn }),
      /refusing to serve \/mcp without the external-access gate/
    );
    await assert.rejects(
      startWithSessionFront(async () => {}, { secret: SECRET, host: "127.0.0.1", port: 0, externalAccess: alwaysOn }),
      /could not wrap the MCP HTTP listener/
    );
  });
});
