/**
 * trinity-enterprise#1412 — the client half of "a connector run longer than the
 * tool-call window answers a receipt".
 *
 * Driven through the real `TrinityClient` against a stubbed `fetch`, so the
 * requests it sends (path, method, credential, key) and the way it reads each
 * answer are what is asserted:
 *
 *   - `chat(…, {recovery: "claim"})` ends its wait with `ChatWaitEnded` and
 *     never asks for the executions list (a connector key is refused there);
 *     without the option the #914 lookup is unchanged;
 *   - the keyless chat sends its key, and ends its wait the same way;
 *   - the two receipt reads are reads (GET / the internal POST), bounded, and
 *     answer `undefined` rather than throwing;
 *   - the result read tells a served answer from a route that is not served here.
 *
 * Runner: `node --import tsx --test src/connector-long-runs.test.ts`.
 */
import { afterEach, beforeEach, describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { ChatWaitEnded, TrinityClient } from "./client.js";

const realFetch = globalThis.fetch;
const realEnv = { ...process.env };

type Call = { url: string; method: string; headers: Record<string, string>; body?: any };
type Handler = (call: Call, init: RequestInit) => Promise<Response> | Response;

let calls: Call[] = [];

function stubFetch(routes: Array<[string, Handler]>) {
  calls = [];
  globalThis.fetch = (async (input: unknown, init?: RequestInit) => {
    const url = String(input);
    const call: Call = {
      url,
      method: (init?.method ?? "GET").toUpperCase(),
      headers: Object.fromEntries(
        Object.entries((init?.headers ?? {}) as Record<string, string>).map(([k, v]) => [k.toLowerCase(), v]),
      ),
      body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
    };
    calls.push(call);
    const hit = routes.find(([part]) => url.includes(part));
    if (!hit) throw new Error(`unstubbed fetch: ${url}`);
    return hit[1](call, init ?? {});
  }) as typeof fetch;
}

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

function hangUntilAbort(_call: Call, init: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    (init.signal as AbortSignal).addEventListener("abort", () => {
      const err = new Error("This operation was aborted");
      err.name = "AbortError";
      reject(err);
    });
  });
}

const RUN = "0f8fad5b-d9cb-469f-a165-70867728950e";
const KEY = "mcp:conn:test-key";

beforeEach(() => {
  process.env.MCP_CHAT_TIMEOUT_MS = "20";
  process.env.MCP_RECOVERY_TIMEOUT_MS = "20";
  process.env.INTERNAL_API_SECRET = "unit-secret";
});
afterEach(() => {
  globalThis.fetch = realFetch;
  for (const k of ["MCP_CHAT_TIMEOUT_MS", "MCP_RECOVERY_TIMEOUT_MS", "MCP_INLINE_AUTH_TIMEOUT_MS", "INTERNAL_API_SECRET"]) {
    if (realEnv[k] === undefined) delete process.env[k];
    else process.env[k] = realEnv[k];
  }
});

describe("#1412 chat() with recovery: claim", () => {
  it("ends its wait with ChatWaitEnded and never reads the executions list", async () => {
    stubFetch([["/chat", hangUntilAbort]]);
    const client = new TrinityClient("http://backend:8000", "tok");
    await assert.rejects(
      () => client.chat("agent-a", "long", undefined, { keyId: "k" }, KEY, undefined, undefined, { recovery: "claim" }),
      (err: unknown) => err instanceof ChatWaitEnded && err.waitedMs === 20,
    );
    assert.deepEqual(calls.map((c) => c.url.replace("http://backend:8000", "")), ["/api/agents/agent-a/chat"]);
    assert.equal(calls[0].headers["idempotency-key"], KEY);
  });

  it("the backend's own 504 ends the wait the same way", async () => {
    stubFetch([["/chat", () => json({ detail: "did not complete in time" }, 504)]]);
    const client = new TrinityClient("http://backend:8000", "tok");
    await assert.rejects(
      () => client.chat("agent-a", "long", undefined, undefined, KEY, undefined, undefined, { recovery: "claim" }),
      ChatWaitEnded,
    );
    assert.equal(calls.length, 1);
  });

  it("a 409 before the run has an id says to call again; any other 409 stays an error", async () => {
    const client = new TrinityClient("http://backend:8000", "tok");
    const send = () => client.chat("agent-a", "long", undefined, undefined, KEY, undefined, undefined, { recovery: "claim" });
    stubFetch([["/chat", () => json({ detail: { error: "request_in_progress", execution_id: null } }, 409)]]);
    await assert.rejects(send, /still starting.*again with the same arguments/s);
    stubFetch([["/chat", () => json({ detail: "Agent is busy with another session" }, 409)]]);
    await assert.rejects(send, /API error \(409\)/);
  });

  it("without the option the #914 executions lookup still runs", async () => {
    stubFetch([["/chat", hangUntilAbort], ["/executions?limit=50", () => json([])]]);
    const client = new TrinityClient("http://backend:8000", "tok");
    await assert.rejects(() => client.chat("agent-a", "long"), /no recent execution found/);
    assert.ok(calls.some((c) => c.url.includes("/executions?limit=50")));
  });
});

describe("#1412 the keyless chat", () => {
  it("sends its key in the body and returns the reply", async () => {
    stubFetch([["/mcp-auth/chat", () => json({ agent: "agent-a", response: "hi", execution_id: RUN })]]);
    const out: any = await new TrinityClient("http://backend:8000").inlineConnectorChat("a@example.com", "agent-a", "hello", KEY);
    assert.equal(out.response, "hi");
    assert.deepEqual(calls[0].body, { email: "a@example.com", agent: "agent-a", message: "hello", idempotency_key: KEY });
    assert.equal(calls[0].headers["x-internal-secret"], "unit-secret");
  });

  it("marks a replayed answer", async () => {
    stubFetch([["/mcp-auth/chat", () => json({ agent: "agent-a", response: "hi" }, 200, { "X-Idempotent-Replay": "true" })]]);
    const out: any = await new TrinityClient("http://backend:8000").inlineConnectorChat("a@example.com", "agent-a", "hello", KEY);
    assert.equal(out.idempotent_replay, true);
  });

  it("ends its wait with ChatWaitEnded on its own abort and on the backend's 504", async () => {
    const client = new TrinityClient("http://backend:8000");
    stubFetch([["/mcp-auth/chat", hangUntilAbort]]);
    await assert.rejects(() => client.inlineConnectorChat("a@example.com", "agent-a", "hello", KEY), ChatWaitEnded);
    stubFetch([["/mcp-auth/chat", () => json({ detail: { error: "wait_ended", execution_id: RUN } }, 504)]]);
    await assert.rejects(() => client.inlineConnectorChat("a@example.com", "agent-a", "hello", KEY), ChatWaitEnded);
  });

  it("a 409 for a run in flight is a receipt, not an error", async () => {
    stubFetch([["/mcp-auth/chat", () => json({ detail: { error: "request_in_progress", execution_id: RUN } }, 409)]]);
    const out: any = await new TrinityClient("http://backend:8000").inlineConnectorChat("a@example.com", "agent-a", "hello", KEY);
    assert.deepEqual({ status: out.status, execution_id: out.execution_id }, { status: "queued_timeout", execution_id: RUN });
  });

  it("a 409 before the run has an id says to call again, never a bare failure", async () => {
    stubFetch([["/mcp-auth/chat", () => json({ detail: { error: "request_in_progress", execution_id: null } }, 409)]]);
    await assert.rejects(
      () => new TrinityClient("http://backend:8000").inlineConnectorChat("a@example.com", "agent-a", "hello", KEY),
      /still starting.*again with the same arguments/s,
    );
  });

  it("still names an access refusal", async () => {
    stubFetch([["/mcp-auth/chat", () => json({ detail: "This address cannot access that agent." }, 403)]]);
    await assert.rejects(
      () => new TrinityClient("http://backend:8000").inlineConnectorChat("a@example.com", "agent-a", "hello", KEY),
      /do not have access/,
    );
  });
});

describe("#1412 receipt reads", () => {
  it("the key path is a bounded GET in the caller's own name", async () => {
    stubFetch([["/connector/receipt", () => json({ state: "in_flight", execution_id: RUN })]]);
    const claim = await new TrinityClient("http://backend:8000", "tok").getConnectorReceipt("agent a", KEY);
    assert.deepEqual(claim, { state: "in_flight", execution_id: RUN });
    assert.equal(calls[0].method, "GET");
    assert.equal(calls[0].url, `http://backend:8000/api/agents/agent%20a/connector/receipt?key=${encodeURIComponent(KEY)}`);
    assert.equal(calls[0].headers.authorization, "Bearer tok");
  });

  it("the keyless path posts the verified email with the internal secret", async () => {
    stubFetch([["/mcp-auth/receipt", () => json({ state: "completed", execution_id: RUN })]]);
    const claim = await new TrinityClient("http://backend:8000").getInlineConnectorReceipt("a@example.com", "agent-a", KEY);
    assert.deepEqual(claim, { state: "completed", execution_id: RUN });
    assert.deepEqual(calls[0].body, { email: "a@example.com", agent: "agent-a", idempotency_key: KEY });
    assert.equal(calls[0].headers["x-internal-secret"], "unit-secret");
  });

  it("a refused, hung or malformed read is 'unknown', never a throw", async () => {
    const client = new TrinityClient("http://backend:8000", "tok");
    stubFetch([["/connector/receipt", () => json({ detail: "nope" }, 403)]]);
    assert.equal(await client.getConnectorReceipt("agent-a", KEY), undefined);
    stubFetch([["/connector/receipt", hangUntilAbort]]);
    assert.equal(await client.getConnectorReceipt("agent-a", KEY), undefined);
    stubFetch([["/connector/receipt", () => json({ state: "weird" })]]);
    assert.equal(await client.getConnectorReceipt("agent-a", KEY), undefined);
    stubFetch([["/mcp-auth/receipt", () => json({ detail: "Not Found" }, 404)]]);
    assert.equal(await client.getInlineConnectorReceipt("a@example.com", "agent-a", KEY), undefined);
  });
});

describe("#1412 result reads", () => {
  const keyed = () => new TrinityClient("http://backend:8000", "tok").getConnectorResult("agent-a", RUN);
  const keyless = () => new TrinityClient("http://backend:8000").getInlineConnectorResult("a@example.com", "agent-a", RUN);

  it("a served answer is the result, on both paths", async () => {
    stubFetch([["/connector/result", () => json({ run_id: RUN, agent: "agent-a", status: "finished", response: "42" })]]);
    assert.deepEqual(await keyed(), { kind: "result", body: { run_id: RUN, agent: "agent-a", status: "finished", response: "42" } });
    assert.equal(calls[0].url, `http://backend:8000/api/agents/agent-a/connector/result?run_id=${RUN}`);
    assert.equal(calls[0].method, "GET");

    stubFetch([["/mcp-auth/result", () => json({ run_id: RUN, agent: "agent-a", status: "running" })]]);
    assert.deepEqual(await keyless(), { kind: "result", body: { run_id: RUN, agent: "agent-a", status: "running" } });
    assert.deepEqual(calls[0].body, { email: "a@example.com", agent: "agent-a", run_id: RUN });
  });

  it("the route's own coded 404 is 'not this caller's run'", async () => {
    stubFetch([["/connector/result", () => json({ detail: { code: "run_not_found", message: "Run not found" } }, 404)]]);
    assert.deepEqual(await keyed(), { kind: "not_found" });
    stubFetch([["/mcp-auth/result", () => json({ detail: { code: "run_not_found", message: "Run not found" } }, 404)]]);
    assert.deepEqual(await keyless(), { kind: "not_found" });
  });

  it("a plain-string 404 or 403 is 'not served here'", async () => {
    stubFetch([["/connector/result", () => json({ detail: "Not Found" }, 404)]]);
    assert.deepEqual(await keyed(), { kind: "unavailable" });
    stubFetch([["/connector/result", () => json({ detail: "Not available on this instance." }, 403)]]);
    assert.deepEqual(await keyed(), { kind: "unavailable" });
    stubFetch([["/mcp-auth/result", () => json({ detail: "Not Found" }, 404)]]);
    assert.deepEqual(await keyless(), { kind: "unavailable" });
  });

  it("a plain-string refusal leaves its status and text in the debug log", async () => {
    // "Not served here" is also what a wrong internal secret answers on the
    // keyless path. The caller is told the same thing; the log tells them apart.
    process.env.DEBUG_MCP_CLIENT = "true";
    // The debug switch is read when the module loads: a fresh instance of it.
    const debugClient = await import(`./client.js?debug=${Date.now()}`);
    const lines: string[] = [];
    const realLog = console.log;
    console.log = (...args: unknown[]) => { lines.push(args.map(String).join(" ")); };
    let read: unknown;
    try {
      read = await debugClient.readConnectorResult(
        json({ detail: "Invalid or missing internal API secret" }, 403), "agent-a");
    } finally {
      console.log = realLog;
      delete process.env.DEBUG_MCP_CLIENT;
    }
    assert.deepEqual(read, { kind: "unavailable" });
    const line = lines.find((l) => l.includes("[connector]") && l.includes("agent-a"));
    assert.ok(line, `no debug line for the refusal:\n${lines.join("\n")}`);
    assert.ok(line.includes("403") && line.includes("Invalid or missing internal API secret"), line);
  });

  it("a gate answer keeps its name", async () => {
    stubFetch([["/connector/result", () => json(
      { detail: { status: "refused", code: "skill_refused", message: "Not run: refused." } }, 403,
      { "X-Trinity-Error-Code": "skill_refused" },
    )]]);
    const out: any = await keyed();
    assert.equal(out.kind, "gate");
    assert.deepEqual({ status: out.gate.status, code: out.gate.code }, { status: "refused", code: "skill_refused" });
  });

  it("anything else is an error, and a hung read is bounded", async () => {
    stubFetch([["/connector/result", () => json({ detail: "boom" }, 500)]]);
    await assert.rejects(keyed, /500/);
    stubFetch([["/connector/result", () => json({ detail: "bad key" }, 401)]]);
    await assert.rejects(keyed, /401/);
    process.env.MCP_INLINE_AUTH_TIMEOUT_MS = "20";
    stubFetch([["/connector/result", hangUntilAbort]]);
    await assert.rejects(keyed, /did not respond/);
  });
});
