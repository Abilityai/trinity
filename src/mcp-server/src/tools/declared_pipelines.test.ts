/**
 * trinity-enterprise#1550 — the declared-pipeline tools pick their door by the
 * key's scope. The real tools and the real client run; only `fetch` is
 * stubbed, so each assertion is on the request that would leave the server.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { afterEach, beforeEach, describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createDeclaredPipelineTools } from "./declared_pipelines.js";
import { TrinityClient } from "../client.js";

type Sent = { method: string; path: string; headers: Record<string, string>; body?: unknown };
let sent: Sent[] = [];
let answer: { status: number; body: unknown } = { status: 200, body: { ok: true } };
const realFetch = globalThis.fetch;

beforeEach(() => {
  sent = [];
  answer = { status: 200, body: { ok: true } };
  globalThis.fetch = (async (url: string | URL, init?: RequestInit) => {
    const u = new URL(String(url));
    sent.push({
      method: String(init?.method ?? "GET"), path: u.pathname + u.search,
      headers: Object.fromEntries(new Headers(init?.headers).entries()),
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    });
    return new Response(JSON.stringify(answer.body), { status: answer.status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
});
afterEach(() => {
  globalThis.fetch = realFetch;
});

const tools = () => createDeclaredPipelineTools(new TrinityClient("http://backend.test"), true) as any;
const as = (scope: string) => ({ session: { scope, mcpApiKey: `trinity_mcp_${scope}`, executionId: "exec-1", agentName: scope === "agent" ? "alpha" : undefined } });
const B = "/api/enterprise/pipelines";
const DEF = { slug: "s", name: "S", stations: [{ key: "a", agent: "alpha", playbook: "/fetch" }] };
const OTHER = ["system", "ops", "portal_delegate", "connector", "some_future_tier"];

const READS: Array<[string, Record<string, unknown>, string]> = [
  ["list_declared_pipelines", {}, `GET ${B}`],
  ["get_declared_pipeline", { pipeline_id: "p1" }, `GET ${B}/p1`],
  ["list_pipeline_runs", { pipeline_id: "p1", limit: 5 }, `GET ${B}/p1/runs?limit=5`],
  ["get_pipeline_run", { run_id: "r1" }, `GET ${B}/runs/r1`],
];
const WRITES: Array<[string, Record<string, unknown>, string]> = [
  ["declare_pipeline", DEF, `POST ${B}`],
  ["save_pipeline_version", { pipeline_id: "p1", ...DEF }, `PUT ${B}/p1`],
  ["approve_pipeline_station", { pipeline_id: "p1", version_id: "v1", station_key: "a" }, `POST ${B}/p1/versions/v1/stations/a/approve`],
  ["reject_pipeline_station", { pipeline_id: "p1", version_id: "v1", station_key: "a" }, `POST ${B}/p1/versions/v1/stations/a/reject`],
  ["withdraw_pipeline_station", { pipeline_id: "p1", version_id: "v1", station_key: "a" }, `POST ${B}/p1/versions/v1/stations/a/withdraw`],
  ["start_pipeline_run", { pipeline_id: "p1" }, `POST ${B}/p1/runs`],
  ["pause_pipeline", { pipeline_id: "p1" }, `POST ${B}/p1/pause`],
  ["resume_pipeline", { pipeline_id: "p1" }, `POST ${B}/p1/resume`],
  ["cancel_pipeline_run", { run_id: "r1" }, `POST ${B}/runs/r1/cancel`],
  ["retry_pipeline_step", { run_id: "r1" }, `POST ${B}/runs/r1/retry`],
];

describe("trinity-enterprise#1550 declared-pipeline reads", () => {
  for (const [tool, args, req] of READS) {
    it(`${tool}: a user key and an agent key each send exactly the read, with their own key`, async () => {
      for (const scope of ["user", "agent"]) {
        sent = [];
        const out = JSON.parse(await tools()[tool].execute(args, as(scope)));
        assert.notEqual(out.success, false, JSON.stringify(out));
        assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [req]);
        assert.equal(sent[0].headers["authorization"], `Bearer trinity_mcp_${scope}`);
      }
    });
    it(`${tool}: any other scope is refused in the tool, with no request`, async () => {
      for (const scope of OTHER) {
        const out = JSON.parse(await tools()[tool].execute(args, as(scope)));
        assert.equal(out.code, "key_not_supported", `${scope}: ${JSON.stringify(out)}`);
      }
      assert.deepEqual(sent, []);
    });
  }
});

describe("trinity-enterprise#1550 a person's acts", () => {
  for (const [tool, args, req] of WRITES) {
    it(`${tool}: a person's own user key sends exactly the act`, async () => {
      const out = JSON.parse(await tools()[tool].execute(args, as("user")));
      assert.notEqual(out.success, false, JSON.stringify(out));
      assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [req]);
      assert.equal(sent[0].headers["authorization"], "Bearer trinity_mcp_user");
    });
    it(`${tool}: an agent key is refused by name before any request`, async () => {
      const out = JSON.parse(await tools()[tool].execute(args, as("agent")));
      assert.equal(out.success, false);
      assert.equal(out.code, "persons_act");
      assert.match(out.error, /a person's act/);
      assert.deepEqual(sent, []);
    });
    it(`${tool}: any other scope is refused in the tool, with no request`, async () => {
      for (const scope of OTHER) {
        const out = JSON.parse(await tools()[tool].execute(args, as(scope)));
        assert.equal(out.code, "key_not_supported", `${scope}`);
      }
      assert.deepEqual(sent, []);
    });
  }

  it("cancel_pipeline_run names the stop it was pressed on when it has one (trinity-enterprise#1552 M1)", async () => {
    await tools().cancel_pipeline_run.execute({ run_id: "r1", stop_no: 2 }, as("user"));
    assert.deepEqual(sent[0].body, { stop_no: 2 });
    sent = [];
    await tools().cancel_pipeline_run.execute({ run_id: "r1" }, as("user"));
    assert.equal(sent[0].body, undefined);
  });

  it("start_pipeline_run forwards the idempotency key and the fields as the body", async () => {
    await tools().start_pipeline_run.execute({ pipeline_id: "p1", fields: { topic: "x" }, idempotency_key: "k1" }, as("user"));
    assert.equal(sent[0].headers["idempotency-key"], "k1");
    assert.deepEqual(sent[0].body, { fields: { topic: "x" } });
  });

  it("save_pipeline_version sends the definition without the pipeline id in the body", async () => {
    await tools().save_pipeline_version.execute({ pipeline_id: "p1", ...DEF }, as("user"));
    assert.deepEqual(sent[0].body, DEF);
  });

  it("a backend refusal passes through by its code", async () => {
    answer = { status: 422, body: { detail: { code: "playbook_gated", message: "Gated." } } };
    const out = JSON.parse(await tools().declare_pipeline.execute(DEF, as("user")));
    assert.equal(out.success, false);
    assert.equal(out.code, "playbook_gated");
  });
});

describe("trinity-enterprise#1552 recovering a stopped run, and the pause mode", () => {
  it("retry_pipeline_step sends the acknowledgement and the idempotency key, nothing else", async () => {
    await tools().retry_pipeline_step.execute(
      { run_id: "r1", acknowledge_may_have_acted: true, idempotency_key: "k1" }, as("user"));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/runs/r1/retry`]);
    assert.equal(sent[0].headers["idempotency-key"], "k1");
    assert.deepEqual(sent[0].body, { acknowledge_may_have_acted: true });
  });

  it("retry_pipeline_step without the acknowledgement sends an empty body (the backend refuses a may-have-acted stop by name)", async () => {
    await tools().retry_pipeline_step.execute({ run_id: "r1" }, as("user"));
    assert.deepEqual(sent[0].body, {});
    assert.equal(sent[0].headers["idempotency-key"], undefined);
  });

  it("a backend refusal of a retry passes through by its code", async () => {
    answer = { status: 409, body: { detail: { code: "may_have_acted_unacknowledged", message: "Acknowledge." } } };
    const out = JSON.parse(await tools().retry_pipeline_step.execute({ run_id: "r1" }, as("user")));
    assert.equal(out.success, false);
    assert.equal(out.code, "may_have_acted_unacknowledged");
  });

  it("pause_pipeline sends the stated live-steps mode; without one the backend default (finish) applies", async () => {
    await tools().pause_pipeline.execute({ pipeline_id: "p1", live_steps: "end_now" }, as("user"));
    assert.deepEqual(sent[0].body, { live_steps: "end_now" });
    sent = [];
    await tools().pause_pipeline.execute({ pipeline_id: "p1" }, as("user"));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/p1/pause`]);
    assert.equal(sent[0].body, undefined);
  });

  it("pause_pipeline's mode is one of the two names", () => {
    const params = tools().pause_pipeline.parameters;
    assert.equal(params.safeParse({ pipeline_id: "p1", live_steps: "finish" }).success, true);
    assert.equal(params.safeParse({ pipeline_id: "p1", live_steps: "end_now" }).success, true);
    assert.equal(params.safeParse({ pipeline_id: "p1", live_steps: "later" }).success, false);
  });

  it("there is no override tool: overriding a stopped step is a person's act on an interactive session only", () => {
    assert.deepEqual(Object.keys(tools()).filter((n) => /override/.test(n)), []);
  });
});

describe("trinity-enterprise#1550 record_pipeline_step_output", () => {
  const args = { run_id: "r1", station_key: "a", output: { verdict: "pass" } };
  it("an agent key records from its own turn: the turn is the request's execution id, never a parameter", async () => {
    const out = JSON.parse(await tools().record_pipeline_step_output.execute(args, as("agent")));
    assert.notEqual(out.success, false, JSON.stringify(out));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/runs/r1/steps/a/output`]);
    assert.equal(sent[0].headers["x-trinity-execution-id"], "exec-1");
    assert.deepEqual(sent[0].body, { output: { verdict: "pass" } });
  });
  it("a person's key is refused by name before any request", async () => {
    const out = JSON.parse(await tools().record_pipeline_step_output.execute(args, as("user")));
    assert.equal(out.code, "agent_key_only");
    assert.deepEqual(sent, []);
  });
  it("any other scope is refused in the tool, with no request", async () => {
    for (const scope of OTHER) {
      const out = JSON.parse(await tools().record_pipeline_step_output.execute(args, as(scope)));
      assert.equal(out.code, "key_not_supported", scope);
    }
    assert.deepEqual(sent, []);
  });
});

describe("trinity-enterprise#1550 every tool description is a contract", () => {
  it("each says what it refuses and that a run step is never re-sent", () => {
    for (const t of Object.values(tools()) as Array<{ name: string; description: string }>) {
      assert.match(t.description, /Refuses/i, `${t.name}: no refusal stated`);
      assert.match(t.description, /never re-sent/, `${t.name}: does not say a run step is never re-sent`);
      assert.match(t.description, /WHO MAY CALL/, `${t.name}: no caller sentence`);
    }
  });
});
