/**
 * abilityai/trinity-enterprise#1760 — a call that did not work says so on its result.
 *
 * Many tools RETURN a refusal as ordinary text (`{"success": false, "error": ...}`,
 * or an envelope serialised by `toolFailed` / `accessDenied`), so the MCP result
 * carried no `isError` and a client acting on the answer read a refused change as
 * done. The result now carries the call's outcome in `_meta["ai.trinity/outcome"]`
 * (`failed` | `denied`), set where every tool is registered, with the text unchanged.
 *
 * Driven the way a client sees it: a real `createServer` in key mode, a real MCP
 * client holding a person's user-scoped key over the streamable-HTTP transport, and
 * a stub backend answering each route the way the real one refuses.
 *
 * Runner: node:test → `node --import tsx --test src/*.test.ts`.
 */
import { strict as assert } from "node:assert";
import { after, before, describe, it } from "node:test";
import { readdirSync, readFileSync } from "node:fs";
import { createServer as createHttpServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

import { accessDenied } from "./access.js";
import { isFailureEnvelope, toolFailed, toolUnsure, withOutcome, type ToolCallContext } from "./audit.js";
import { anonymousOnly, connectorOrAnonymous, connectorOrSignedIn, createServer } from "./server.js";

const OUTCOME = "ai.trinity/outcome";
const USER_KEY = "trinity_mcp_test_user_key";

/** A long successful answer whose rows read `success: false` (runs that failed). */
const LONG_RUNS = {
  runs: Array.from({ length: 400 }, (_, i) => ({
    id: `run_${i}`,
    success: false,
    error: `step ${i} failed: ${"x".repeat(60)}`,
  })),
};

describe("ent#1760 a call that did not work carries its outcome on the result (real transport)", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  let client: Client;

  before(async () => {
    backend = createHttpServer((req, res) => {
      req.resume();
      req.on("end", () => {
        const send = (status: number, payload: unknown, headers: Record<string, string> = {}) => {
          res.writeHead(status, { "Content-Type": "application/json", ...headers });
          res.end(JSON.stringify(payload));
        };
        const url = req.url ?? "";
        if (url === "/api/mcp/validate") {
          return send(200, {
            valid: true, key_id: "key-user-1", user_id: "owner", user_email: "owner@example.com",
            key_name: "assistant", scope: "user",
          });
        }
        // The event-subscription route's own refusal of an id it does not hold.
        if (url === "/api/event-subscriptions/sub_gone" && req.method === "DELETE") {
          return send(404, { detail: "Event subscription not found" });
        }
        if (url === "/api/event-subscriptions/sub_mine" && req.method === "DELETE") {
          return send(200, { status: "deleted" });
        }
        // A coded refusal (serialised through toolFailed) and an authorization one (accessDenied).
        if (url === "/api/enterprise/workflows/wf_busy/pause") {
          return send(409, { detail: { code: "workflow_already_paused", message: "This workflow is already paused." } });
        }
        if (url === "/api/enterprise/workflows/wf_forbidden/pause") {
          return send(403, { detail: "Only the workflow's owner may pause it." });
        }
        if (url.startsWith("/api/enterprise/workflows/wf_long/runs")) return send(200, LONG_RUNS);
        if (url === "/api/agents/scout/git/pull") return send(403, { detail: "Only the agent's owner may pull." });
        // chat_with_agent: the admission refusal (nothing ran), a 429 after dispatch (unknown),
        // a gate's refusal and a gate's pending approval. Each agent name is one answer.
        const agent = url.match(/^\/api\/agents\/([^/?]+)$/);
        if (agent && req.method === "GET") return send(200, { name: agent[1], owner: "owner", is_shared: false });
        const chat = url.match(/^\/api\/agents\/([^/]+)\/chat$/);
        if (chat?.[1] === "busy") return send(429, { retry_after: 30 }, { "x-trinity-error-code": "capacity" });
        if (chat?.[1] === "limited") return send(429, { detail: "Usage limit reached" });
        if (chat?.[1] === "gated") {
          return send(403, { detail: { status: "refused", code: "skill_gate_refused", message: "Not run: refused by the gate." } },
            { "x-trinity-error-code": "skill_gate_refused" });
        }
        if (chat?.[1] === "waiting") {
          return send(202, { status: "pending_approval", request_id: "r1", message: "Needs approval.", outcome_delivery: "inbox" });
        }
        if (url === "/api/agents/scout/schedules/s1/trigger") return send(409, { detail: "Schedule is already executing" });
        // Systems: a deploy and an apply where some members failed (HTTP 200), restarts that landed partly or not at all.
        if (url === "/api/systems/deploy") {
          return send(200, { status: "partial", system_name: "shop", agents_created: ["shop-a"], prompt_updated: false,
            warnings: [], failed: [{ name: "shop-b", short_name: "b", template: "github:x/y", reason: "Template not found" }] });
        }
        if (url.startsWith("/api/systems/apply")) {
          return send(200, { mode: "apply", dry_run: false, system_name: "shop", status: "partial",
            failed: [{ name: "shop-b", short_name: "b", step: "schedules", reason: "schedule_invalid: bad cron" }] });
        }
        if (url === "/api/systems/half/restart") return send(200, { restarted: ["half-a"], failed: ["half-b"] });
        if (url === "/api/systems/none/restart") return send(200, { restarted: [], failed: ["none-a"] });
        if (url === "/api/rooms" && req.method === "POST") return send(500, { detail: "boom" });
        const fan = url.match(/^\/api\/agents\/([^/]+)\/fan-out$/);
        if (fan) {
          const row = (id: string, status: string) => ({ id, status, ...(status === "failed" ? { error: "It broke." } : {}) });
          // The batch ran out of waiting time: one task failed, none completed. Since #2524 a task still
          // open at the deadline reports `running` and keeps going, so it may yet land.
          if (fan[1] === "fan-late" || fan[1] === "fan-late-dead") {
            const late = fan[1] === "fan-late" ? [row("t1", "failed"), row("t2", "running")] : [row("t1", "failed"), row("t2", "failed")];
            const failedN = late.filter((r) => r.status === "failed").length;
            return send(200, { fan_out_id: "fo2", status: "deadline_exceeded", total: late.length, completed: 0,
              failed: failedN, results: late, pending_approval: 0 });
          }
          const rows = fan[1] === "fan-half" ? [row("t1", "completed"), row("t2", "failed")]
            : fan[1] === "fan-none" ? [row("t1", "failed"), row("t2", "failed")] : [row("t1", "completed"), row("t2", "completed")];
          const completed = rows.filter((r) => r.status === "completed").length;
          return send(200, { fan_out_id: "fo1", status: "completed", total: rows.length, completed,
            failed: rows.length - completed, results: rows, pending_approval: 0 });
        }
        if (url === "/api/internal/audit") return send(200, { status: "logged" });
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
      internalApiSecret: "test-internal-secret",
    });
    await server.start({ transportType: "httpStream", httpStream: { port: mcpPort, host: "127.0.0.1" } });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
    client = new Client({ name: "ent1760", version: "1.0.0" });
    await client.connect(new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: `Bearer ${USER_KEY}` } },
    }));
  });

  after(async () => {
    await client?.close();
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  const call = async (name: string, args: Record<string, unknown>) => {
    const r: any = await client.callTool({ name, arguments: args });
    return { text: r.content.map((c: any) => c.text).join("\n"), outcome: r._meta?.[OUTCOME], isError: r.isError };
  };

  it("a refusal returned as {success: false} text is marked failed, and its text is unchanged", async () => {
    const r = await call("delete_event_subscription", { subscription_id: "sub_gone" });
    assert.equal(r.outcome, "failed");
    assert.ok(!r.isError, "the marker rides in _meta; isError stays what it was for every other client");
    const body = JSON.parse(r.text);
    assert.equal(body.success, false);
    assert.match(body.error, /^API error \(404\): /);
  });

  it("the same tool succeeding carries no outcome", async () => {
    const r = await call("delete_event_subscription", { subscription_id: "sub_mine" });
    assert.equal(r.outcome, undefined);
    assert.equal(JSON.parse(r.text).success, true);
  });

  it("a refusal serialised by toolFailed is marked failed; one by accessDenied is marked denied", async () => {
    const failed = await call("pause_workflow", { workflow_id: "wf_busy" });
    assert.equal(failed.outcome, "failed");
    assert.deepEqual(JSON.parse(failed.text), {
      success: false, error: "This workflow is already paused.", code: "workflow_already_paused",
    });
    const denied = await call("pause_workflow", { workflow_id: "wf_forbidden" });
    assert.equal(denied.outcome, "denied");
    assert.equal(JSON.parse(denied.text).error, "Only the workflow's owner may pause it.");
  });

  it("a refusal returned as {error} with no success field is marked failed (tag_agent, git_pull)", async () => {
    const tag = await call("tag_agent", { agent_name: "scout", tag: "x".repeat(60) });
    assert.deepEqual(JSON.parse(tag.text), { error: "Tag too long (max 50 characters)" });
    assert.equal(tag.outcome, "failed");
    const pull = await call("git_pull", { agent_name: "scout" });
    assert.match(JSON.parse(pull.text).error, /^API error \(403\): /);
    assert.equal(pull.outcome, "failed");
  });

  it("chat_with_agent: a full queue ran nothing (failed); a 429 after dispatch may have run (unsure)", async () => {
    const busy = await call("chat_with_agent", { agent_name: "busy", message: "m" });
    assert.equal(JSON.parse(busy.text).status, "agent_busy");
    assert.equal(busy.outcome, "failed");
    const limited = await call("chat_with_agent", { agent_name: "limited", message: "m" });
    assert.equal(JSON.parse(limited.text).status, "rate_limited");
    assert.equal(limited.outcome, "unsure");
  });

  it("a gate's refusal is failed; its pending approval ran nothing yet and is unsure, never failed", async () => {
    const gated = await call("chat_with_agent", { agent_name: "gated", message: "m" });
    assert.equal(JSON.parse(gated.text).status, "refused");
    assert.equal(gated.outcome, "failed");
    const waiting = await call("chat_with_agent", { agent_name: "waiting", message: "m" });
    assert.equal(JSON.parse(waiting.text).status, "pending_approval");
    assert.equal(waiting.outcome, "unsure");
  });

  it("a schedule already running started nothing new: unsure", async () => {
    const r = await call("trigger_agent_schedule", { agent_name: "scout", schedule_id: "s1" });
    assert.equal(JSON.parse(r.text).status, "already_running");
    assert.equal(r.outcome, "unsure");
  });

  it("a deploy or apply where some members failed, and a restart that landed partly, are unsure; one that restarted nothing failed", async () => {
    const deploy = await call("deploy_system", { manifest: "name: shop\nagents: {}\n" });
    assert.equal(JSON.parse(deploy.text).status, "partial");
    assert.equal(deploy.outcome, "unsure");
    const apply = await call("apply_system", { manifest: "name: shop\nagents: {}\n", dry_run: false });
    assert.equal(JSON.parse(apply.text).status, "partial");
    assert.equal(apply.outcome, "unsure");
    assert.equal((await call("restart_system", { system_name: "half" })).outcome, "unsure");
    assert.equal((await call("restart_system", { system_name: "none" })).outcome, "failed");
  });

  it("fan_out: every task failed is failed; some failed is unsure; all completed is unmarked", async () => {
    const tasks = [{ id: "t1", message: "a" }, { id: "t2", message: "b" }];
    assert.equal((await call("fan_out", { agent_name: "fan-none", tasks })).outcome, "failed");
    assert.equal((await call("fan_out", { agent_name: "fan-half", tasks })).outcome, "unsure");
    assert.equal((await call("fan_out", { agent_name: "fan-all", tasks })).outcome, undefined);
  });

  it("fan_out past its deadline with a task still running is unsure, never failed; one whose every task failed is failed", async () => {
    const tasks = [{ id: "t1", message: "a" }, { id: "t2", message: "b" }];
    const late = await call("fan_out", { agent_name: "fan-late", tasks });
    assert.equal(JSON.parse(late.text).status, "deadline_exceeded");
    assert.equal(late.outcome, "unsure");
    assert.equal((await call("fan_out", { agent_name: "fan-late-dead", tasks })).outcome, "failed");
  });

  it("a room tool's refusal is marked (its helper is handed the call's context)", async () => {
    const r = await call("create_room", { name: "r", agents: ["a", "b"] });
    assert.equal(JSON.parse(r.text).error, "room_request_failed");
    assert.equal(r.outcome, "failed");
  });

  it("a long successful answer whose rows read success: false carries no outcome", async () => {
    const r = await call("list_workflow_runs", { workflow_id: "wf_long" });
    assert.ok(r.text.length > 40_000, "long enough that any reader cuts it");
    assert.equal(r.outcome, undefined);
    assert.equal(JSON.parse(r.text).runs.length, 400);
  });
});

describe("ent#1760 which outcome a result carries", () => {
  const run = (execute: (p: unknown, c?: ToolCallContext) => Promise<string>) =>
    withOutcome(execute)({}, {}) as Promise<string | { _meta: Record<string, string> }>;
  const outcomeOf = (r: string | { _meta: Record<string, string> }) => (typeof r === "string" ? undefined : r._meta[OUTCOME]);

  it("an answer a tool marked unsure stays unsure even when its body reads success: false", async () => {
    const r = await run(async (_p, c) => toolUnsure(c, { success: false, status: "partial", message: "Some of it landed." }));
    assert.equal(outcomeOf(r), "unsure");
  });
  it("a refusal stamped by the tool wins over unsure", async () => {
    const r = await run(async (_p, c) => {
      toolUnsure(c, { status: "partial" });
      return toolFailed(c, { error: "Refused." });
    });
    assert.equal(outcomeOf(r), "failed");
  });
  it("#4250 a failure stamped outcomeUnknown is unsure on the result; a denial stamped first still wins", async () => {
    const unknown = await run(async (_p, c) => toolFailed(c, { success: false }, "HTTP 504", { outcomeUnknown: true }));
    assert.equal(outcomeOf(unknown), "unsure");
    const denied = await run(async (_p, c) => {
      accessDenied(c, { success: false }, "HTTP 403");
      return toolFailed(c, { success: false }, "HTTP 504", { outcomeUnknown: true });
    });
    assert.equal(outcomeOf(denied), "denied");
  });
  it("an unmarked {success: false} answer is failed, and an unmarked answer carries nothing", async () => {
    assert.equal(outcomeOf(await run(async () => JSON.stringify({ success: false, error: "no" }))), "failed");
    assert.equal(await run(async () => JSON.stringify({ ok: true })), JSON.stringify({ ok: true }));
  });
});

describe("ent#1760 isFailureEnvelope reads the top level only", () => {
  it("is the top-level {success: false} object, in either spacing", () => {
    assert.equal(isFailureEnvelope(JSON.stringify({ success: false, error: "no" }, null, 2)), true);
    assert.equal(isFailureEnvelope(JSON.stringify({ success: false, error: "no" })), true);
  });
  it("is not a success, a list of failed rows, a nested failure, cut text or plain words", () => {
    assert.equal(isFailureEnvelope(JSON.stringify({ success: true })), false);
    assert.equal(isFailureEnvelope(JSON.stringify([{ success: false }])), false);
    assert.equal(isFailureEnvelope(JSON.stringify({ result: { success: false } })), false);
    assert.equal(isFailureEnvelope(JSON.stringify({ success: false, error: "x" }).slice(0, 20)), false);
    assert.equal(isFailureEnvelope('The run said "success": false and stopped.'), false);
  });
});

/**
 * The net is the marking at registration: any answer whose top level reads `{success: false}`, and
 * any call stamped by `toolFailed` / `accessDenied` / `toolUnsure`. This source guard keeps the
 * other refusal shapes going through the stamp, as far as a pattern scan can see them: in every file
 * under `tools/`, a serialised object literal with a top-level `error`, `ok: false` or `status`
 * "refused" / "failed" / "error" and no `success: false`; a module constant of that shape serialised
 * or spread into a serialised literal; a named `*refusal`; a gate answer; and a stamp handed an
 * explicit `undefined` context. It does not see a refusal built by a helper call or a ternary, a
 * local variable under another name, or one wrapped in another call before it is serialised.
 */
describe("ent#1760 no tool returns a refusal that bypasses the mark", () => {
  const TOOLS = join(dirname(fileURLToPath(import.meta.url)), "tools");
  // Never listed to a person's own key, the one a confirmed change is made with, so their answers
  // never reach a card: the keyless sign-in tools (anonymous sessions only) and the connector tools
  // (connector keys, anonymous sessions, and people signed in from an app). Pinned to the
  // registration lines that make it true, and to what those gates answer for such a key.
  const NOT_A_PERSONS_TOOL: Record<string, string> = {
    "auth.ts": "addAllTools(authGroup, anonymousOnly)",
    "connector.ts": "addAllTools(connectorGroup, inlineAuthEnabled ? connectorOrAnonymous : connectorOrSignedIn)",
  };
  const files: (readonly [string, string])[] = [];
  const walk = (dir: string, prefix: string) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const name = prefix + entry.name;
      if (entry.isDirectory()) walk(join(dir, entry.name), `${name}/`);
      else if (name.endsWith(".ts") && !name.endsWith(".test.ts") && !(name in NOT_A_PERSONS_TOOL)) {
        files.push([name, readFileSync(join(dir, entry.name), "utf8")]);
      }
    }
  };
  walk(TOOLS, "");

  /** Top-level keys (with their raw value text) of the object literal that opens at `src[at] === "{"`. */
  const topLevel = (src: string, at: number): Map<string, string> => {
    const keys = new Map<string, string>();
    let depth = 0;
    let quote = "";
    let start = at + 1;
    const entry = (end: number) => {
      const text = src.slice(start, end).trim();
      const m = text.match(/^(?:"([^"]+)"|([A-Za-z_$][\w$]*))\s*(?::([\s\S]*))?$/);
      if (m) keys.set(m[1] ?? m[2], (m[3] ?? "<shorthand>").trim());
    };
    for (let i = at; i < src.length; i++) {
      const c = src[i];
      if (quote) {
        if (c === "\\") i++;
        else if (c === quote) quote = "";
        continue;
      }
      if (c === '"' || c === "'" || c === "`") quote = c;
      else if ("{[(".includes(c)) depth++;
      else if ("}])".includes(c)) {
        if (--depth === 0) {
          entry(i);
          break;
        }
      } else if (c === "," && depth === 1) {
        entry(i);
        start = i + 1;
      }
    }
    return keys;
  };
  const line = (src: string, at: number) => src.slice(0, at).split("\n").length;

  it("every serialised refusal goes through toolFailed / accessDenied, or is a {success: false} envelope", () => {
    const offenders: string[] = [];
    let literals = 0;
    const refusalShaped = (keys: Map<string, string>) =>
      keys.get("success") !== "false" &&
      (keys.has("error") || keys.get("ok") === "false" || /^["'`](refused|failed|error)["'`]$/.test(keys.get("status") ?? ""));
    const constants = new Map<string, string>();   // module constant → file, for the refusal-shaped ones
    for (const [name, src] of files) {
      for (const m of src.matchAll(/JSON\.stringify\(\s*\{/g)) {
        literals++;
        const keys = topLevel(src, m.index! + m[0].length - 1);
        if (refusalShaped(keys)) offenders.push(`${name}:${line(src, m.index!)} {${[...keys.keys()].join(", ")}}`);
      }
      // A refusal held in a module constant (`const NOT_ENABLED = { error: ... }`) and serialised later.
      for (const m of src.matchAll(/^(?:export )?(?:const|let|var) (\w+)(?::[^=]+)? = \{/gm)) {
        if (!refusalShaped(topLevel(src, m.index! + m[0].length - 1))) continue;
        constants.set(m[1], name);
        // serialised as it is, or spread into a literal that is
        const use = new RegExp(`JSON\\.stringify\\(\\s*(?:\\{[^}]*\\.\\.\\.)?${m[1]}\\b`, "g");
        for (const u of src.matchAll(use)) offenders.push(`${name}:${line(src, u.index!)} JSON.stringify(${m[1]}`);
      }
      // The stamp needs the call's context: an explicit `undefined` writes nothing.
      for (const m of src.matchAll(/\b(?:toolFailed|toolUnsure|accessDenied)\(\s*undefined\b/g)) {
        offenders.push(`${name}:${line(src, m.index!)} ${m[0]}`);
      }
      // A refusal object built elsewhere (a chain-depth or named refusal, a gate's answer).
      for (const m of src.matchAll(/JSON\.stringify\(\s*\w*[rR]efusal\b|isGateResult\([^)]*\)\)\s*return JSON\.stringify\(/g)) {
        offenders.push(`${name}:${line(src, m.index!)} ${m[0]}`);
      }
    }
    assert.ok(literals > 100, `the guard must see the tool modules' serialised answers, saw ${literals}`);
    assert.deepEqual(offenders, [], `a returned refusal that bypasses the outcome mark (use toolFailed / accessDenied):\n${offenders.join("\n")}`);
  });

  it("the files it leaves out are the ones no person's key is shown", () => {
    const server = readFileSync(join(TOOLS, "..", "server.ts"), "utf8");
    for (const [file, registration] of Object.entries(NOT_A_PERSONS_TOOL)) {
      assert.ok(readdirSync(TOOLS).includes(file), file);
      assert.ok(server.includes(registration), `${file}: ${registration}`);
    }
    for (const gate of [anonymousOnly, connectorOrAnonymous, connectorOrSignedIn]) {
      assert.equal(gate({ scope: "user" }), false, gate.name);
    }
  });
});
