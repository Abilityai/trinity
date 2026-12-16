/**
 * trinity-enterprise#1550 — the declared-workflow tools pick their door by the
 * key's scope. The real tools and the real client run; only `fetch` is
 * stubbed, so each assertion is on the request that would leave the server.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { afterEach, beforeEach, describe, it } from "node:test";
import { strict as assert } from "node:assert";
import { z } from "zod";

import { createDeclaredWorkflowTools } from "./declared_workflows.js";
import { TrinityClient } from "../client.js";
import { configureAudit, withAudit } from "../audit.js";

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

const tools = () => createDeclaredWorkflowTools(new TrinityClient("http://backend.test"), true) as any;
const as = (scope: string) => ({ session: { scope, mcpApiKey: `trinity_mcp_${scope}`, executionId: "exec-1", agentName: scope === "agent" ? "alpha" : undefined } });
const B = "/api/enterprise/workflows";
const DEF = { slug: "s", name: "S", stations: [{ key: "a", agent: "alpha", playbook: "/fetch" }] };
const OTHER = ["system", "ops", "portal_delegate", "connector", "some_future_tier"];

const READS: Array<[string, Record<string, unknown>, string]> = [
  ["list_declared_workflows", {}, `GET ${B}`],
  ["get_declared_workflow", { workflow_id: "p1" }, `GET ${B}/p1`],
  ["list_workflow_runs", { workflow_id: "p1", limit: 5 }, `GET ${B}/p1/runs?limit=5`],
  ["get_workflow_run", { run_id: "r1" }, `GET ${B}/runs/r1`],
  ["list_workflow_waiting", {}, `GET ${B}/waiting`], // trinity-enterprise#1553
  // trinity-enterprise#1554
  ["get_workflow_measures", { slug: "release-note" }, `GET ${B}/by-slug/release-note/measures`],
  ["get_workflow_measures", { slug: "release-note", days: 7, version: "2" }, `GET ${B}/by-slug/release-note/measures?days=7&version=2`],
  ["list_workflow_waiting", { workflow_id: "p1" }, `GET ${B}/p1/waiting`],
];
const WRITES: Array<[string, Record<string, unknown>, string]> = [
  ["declare_workflow", DEF, `POST ${B}`],
  ["save_workflow_version", { workflow_id: "p1", ...DEF }, `PUT ${B}/p1`],
  ["approve_workflow_station", { workflow_id: "p1", version_id: "v1", station_key: "a" }, `POST ${B}/p1/versions/v1/stations/a/approve`],
  ["reject_workflow_station", { workflow_id: "p1", version_id: "v1", station_key: "a" }, `POST ${B}/p1/versions/v1/stations/a/reject`],
  ["withdraw_workflow_station", { workflow_id: "p1", version_id: "v1", station_key: "a" }, `POST ${B}/p1/versions/v1/stations/a/withdraw`],
  ["pause_workflow", { workflow_id: "p1" }, `POST ${B}/p1/pause`],
  ["resume_workflow", { workflow_id: "p1" }, `POST ${B}/p1/resume`],
  // trinity-enterprise#1655: archive and restore, never delete
  ["archive_workflow", { workflow_id: "p1" }, `POST ${B}/p1/archive`],
  ["restore_workflow", { workflow_id: "p1" }, `POST ${B}/p1/restore`],
  ["cancel_workflow_run", { run_id: "r1" }, `POST ${B}/runs/r1/cancel`],
  ["retry_workflow_step", { run_id: "r1" }, `POST ${B}/runs/r1/retry`],
  // trinity-enterprise#1553
  ["approve_workflow_step", { run_id: "r1", station_key: "a" }, `POST ${B}/runs/r1/steps/a/approve`],
  ["reject_workflow_step", { run_id: "r1", station_key: "a" }, `POST ${B}/runs/r1/steps/a/reject`],
  ["set_workflow_limits", { workflow_id: "p1", open_runs: 5 }, `PUT ${B}/p1/limits`],
  // trinity-enterprise#1655: the form's reads are a person's own
  ["get_workflow_catalog", {}, `GET ${B}/catalog`],
  ["get_workflow_form", { workflow_id: "p1" }, `GET ${B}/p1/form`],
  ["check_workflow", DEF, `POST ${B}/check`],
  ["check_workflow", { workflow_id: "p1", ...DEF }, `POST ${B}/check?workflow_id=p1`],
];

describe("trinity-enterprise#1550 declared-workflow reads", () => {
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

describe("trinity-enterprise#1655 start_workflow_run: a person, or an agent a person named as one that may start it", () => {
  it("a person's own user key sends exactly the start", async () => {
    const out = JSON.parse(await tools().start_workflow_run.execute({ workflow_id: "p1" }, as("user")));
    assert.notEqual(out.success, false, JSON.stringify(out));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/p1/runs`]);
    assert.equal(sent[0].headers["authorization"], "Bearer trinity_mcp_user");
  });
  it("an agent's own key sends the start with its own key and the turn it is acting in; the backend decides", async () => {
    const out = JSON.parse(await tools().start_workflow_run.execute(
      { workflow_id: "p1", fields: { topic: "x" }, idempotency_key: "k2" }, as("agent")));
    assert.notEqual(out.success, false, JSON.stringify(out));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/p1/runs`]);
    assert.equal(sent[0].headers["authorization"], "Bearer trinity_mcp_agent");
    assert.equal(sent[0].headers["x-trinity-execution-id"], "exec-1");
    assert.equal(sent[0].headers["idempotency-key"], "k2");
    assert.deepEqual(sent[0].body, { fields: { topic: "x" } });
  });
  for (const code of ["agent_not_a_starter", "agent_turn_not_owner", "chain_too_deep", "workflow_paused"]) {
    it(`an agent key's refusal passes through by its code: ${code}`, async () => {
      answer = { status: 403, body: { detail: { code, message: "Refused in plain words." } } };
      const out = JSON.parse(await tools().start_workflow_run.execute({ workflow_id: "p1" }, as("agent")));
      assert.equal(out.success, false);
      assert.equal(out.code, code);
    });
  }
  it("any other scope is refused in the tool, with no request", async () => {
    for (const scope of OTHER) {
      const out = JSON.parse(await tools().start_workflow_run.execute({ workflow_id: "p1" }, as(scope)));
      assert.equal(out.code, "key_not_supported", `${scope}`);
    }
    assert.deepEqual(sent, []);
  });
  it("the description says when an agent may use it", () => {
    const d = tools().start_workflow_run.description;
    assert.match(d, /names? (it|the agent|your agent)[^.]*may start/i);
    assert.match(d, /owner's (own )?turn/i);
    assert.match(d, /`agent_not_a_starter`/);
  });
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

  it("cancel_workflow_run names the stop it was pressed on when it has one (trinity-enterprise#1552 M1)", async () => {
    await tools().cancel_workflow_run.execute({ run_id: "r1", stop_no: 2 }, as("user"));
    assert.deepEqual(sent[0].body, { stop_no: 2 });
    sent = [];
    await tools().cancel_workflow_run.execute({ run_id: "r1" }, as("user"));
    assert.equal(sent[0].body, undefined);
  });

  it("start_workflow_run forwards the idempotency key and the fields as the body", async () => {
    await tools().start_workflow_run.execute({ workflow_id: "p1", fields: { topic: "x" }, idempotency_key: "k1" }, as("user"));
    assert.equal(sent[0].headers["idempotency-key"], "k1");
    assert.deepEqual(sent[0].body, { fields: { topic: "x" } });
  });

  it("save_workflow_version sends the definition without the workflow id in the body", async () => {
    await tools().save_workflow_version.execute({ workflow_id: "p1", ...DEF }, as("user"));
    assert.deepEqual(sent[0].body, DEF);
  });

  it("a backend refusal passes through by its code", async () => {
    answer = { status: 422, body: { detail: { code: "playbook_gated", message: "Gated." } } };
    const out = JSON.parse(await tools().declare_workflow.execute(DEF, as("user")));
    assert.equal(out.success, false);
    assert.equal(out.code, "playbook_gated");
  });
});

describe("trinity-enterprise#1552 recovering a stopped run, and the pause mode", () => {
  it("retry_workflow_step sends the acknowledgement and the idempotency key, nothing else", async () => {
    await tools().retry_workflow_step.execute(
      { run_id: "r1", acknowledge_may_have_acted: true, idempotency_key: "k1" }, as("user"));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/runs/r1/retry`]);
    assert.equal(sent[0].headers["idempotency-key"], "k1");
    assert.deepEqual(sent[0].body, { acknowledge_may_have_acted: true });
  });

  it("retry_workflow_step without the acknowledgement sends an empty body (the backend refuses a may-have-acted stop by name)", async () => {
    await tools().retry_workflow_step.execute({ run_id: "r1" }, as("user"));
    assert.deepEqual(sent[0].body, {});
    assert.equal(sent[0].headers["idempotency-key"], undefined);
  });

  it("a backend refusal of a retry passes through by its code", async () => {
    answer = { status: 409, body: { detail: { code: "may_have_acted_unacknowledged", message: "Acknowledge." } } };
    const out = JSON.parse(await tools().retry_workflow_step.execute({ run_id: "r1" }, as("user")));
    assert.equal(out.success, false);
    assert.equal(out.code, "may_have_acted_unacknowledged");
  });

  it("pause_workflow sends the stated live-steps mode; without one the backend default (finish) applies", async () => {
    await tools().pause_workflow.execute({ workflow_id: "p1", live_steps: "end_now" }, as("user"));
    assert.deepEqual(sent[0].body, { live_steps: "end_now" });
    sent = [];
    await tools().pause_workflow.execute({ workflow_id: "p1" }, as("user"));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/p1/pause`]);
    assert.equal(sent[0].body, undefined);
  });

  it("pause_workflow's mode is one of the two names", () => {
    const params = tools().pause_workflow.parameters;
    assert.equal(params.safeParse({ workflow_id: "p1", live_steps: "finish" }).success, true);
    assert.equal(params.safeParse({ workflow_id: "p1", live_steps: "end_now" }).success, true);
    assert.equal(params.safeParse({ workflow_id: "p1", live_steps: "later" }).success, false);
  });

  it("there is no override tool: overriding a stopped step is a person's act on an interactive session only", () => {
    assert.deepEqual(Object.keys(tools()).filter((n) => /override/.test(n)), []);
  });
});

describe("trinity-enterprise#1550 record_workflow_step_output", () => {
  const args = { run_id: "r1", station_key: "a", output: { verdict: "pass" } };
  it("an agent key records from its own turn: the turn is the request's execution id, never a parameter", async () => {
    const out = JSON.parse(await tools().record_workflow_step_output.execute(args, as("agent")));
    assert.notEqual(out.success, false, JSON.stringify(out));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/runs/r1/steps/a/output`]);
    assert.equal(sent[0].headers["x-trinity-execution-id"], "exec-1");
    assert.deepEqual(sent[0].body, { output: { verdict: "pass" } });
  });
  it("a person's key is refused by name before any request", async () => {
    const out = JSON.parse(await tools().record_workflow_step_output.execute(args, as("user")));
    assert.equal(out.code, "agent_key_only");
    assert.deepEqual(sent, []);
  });
  it("any other scope is refused in the tool, with no request", async () => {
    for (const scope of OTHER) {
      const out = JSON.parse(await tools().record_workflow_step_output.execute(args, as(scope)));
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

describe("trinity-enterprise#1549 the platform-run tools say workflow, never pipeline", () => {
  const HARNESS = "A Trinity workflow is declared by a person and run by the platform; it is not the coding harness's `Workflow` tool.";
  // The only `pipeline` a name or description here may carry is a pointer to
  // the agent-owned pipeline tools (#919), which keep their word.
  const AGENT_OWNED = /list_agent_pipelines|get_agent_pipeline_state|agent-owned pipelines?/gi;

  // Every description string in a tool's parameter schema, nested ones included,
  // read off the JSON Schema the server publishes.
  const paramDescriptions = (schema: z.ZodType): string[] => {
    const out: string[] = [];
    const walk = (n: unknown): void => {
      if (Array.isArray(n)) return n.forEach(walk);
      if (n && typeof n === "object") {
        for (const [k, v] of Object.entries(n)) {
          if (k === "description" && typeof v === "string") out.push(v);
          else walk(v);
        }
      }
    };
    walk(z.toJSONSchema(schema));
    return out;
  };

  it("no tool name, description or parameter description says pipeline, except the pointer to the agent-owned tools", () => {
    const all = Object.values(tools()) as Array<{ name: string; description: string; parameters: z.ZodType }>;
    assert.equal(all.length, 25, "the declared-workflow tools are twenty-five");
    for (const t of all) {
      assert.doesNotMatch(t.name, /pipeline/i, `${t.name}: the name says pipeline`);
      assert.doesNotMatch(t.description.replace(AGENT_OWNED, ""), /pipeline/i, `${t.name}: the description says pipeline`);
      for (const d of paramDescriptions(t.parameters)) {
        assert.doesNotMatch(d.replace(AGENT_OWNED, ""), /pipeline/i, `${t.name}: a parameter description says pipeline: ${d}`);
      }
    }
    // The walk reaches parameter descriptions at all (a schema change that hid
    // them would otherwise pass vacuously).
    assert.ok(paramDescriptions(all.find((t) => t.name === "get_workflow_run")!.parameters).length > 0, "no parameter description was read");
  });

  it("exactly the tools an agent key is shown end by saying a workflow is not the harness's Workflow tool", () => {
    // The agent-visible set is read from each tool's own `canAccess`, the
    // predicate the server lists by, so a tool newly shown to an agent key
    // must carry the clause too.
    const all = Object.values(tools()) as Array<{ name: string; description: string; canAccess: (a: unknown) => boolean }>;
    const agentSees = all.filter((t) => t.canAccess({ scope: "agent", agentName: "alpha" })).map((t) => t.name).sort();
    // The set itself is pinned by tool-visibility.test.ts; here it only must not be empty.
    assert.ok(agentSees.length > 0, "no tool is shown to an agent key: the predicate call is wrong");
    for (const t of all) {
      assert.equal(t.description.endsWith(" " + HARNESS), agentSees.includes(t.name),
        `${t.name}: the clarifying clause must be on exactly the tools an agent key is shown`);
    }
  });
});

describe("trinity-enterprise#1553 approval steps, limits and what waits", () => {
  it("approve_workflow_step forwards the idempotency key and sends no body", async () => {
    await tools().approve_workflow_step.execute({ run_id: "r1", station_key: "gate", idempotency_key: "k-1" }, as("user"));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}/runs/r1/steps/gate/approve`]);
    assert.equal(sent[0].headers["idempotency-key"], "k-1");
    assert.equal(sent[0].body, undefined);
  });

  it("reject_workflow_step sends the reason when one is given, and nothing else", async () => {
    await tools().reject_workflow_step.execute({ run_id: "r1", station_key: "gate", reason: "wrong list" }, as("user"));
    assert.deepEqual(sent[0].body, { reason: "wrong list" });
    sent = [];
    await tools().reject_workflow_step.execute({ run_id: "r1", station_key: "gate" }, as("user"));
    assert.equal(sent[0].body, undefined);
  });

  it("set_workflow_limits sends the named limits without the workflow id", async () => {
    await tools().set_workflow_limits.execute(
      { workflow_id: "p1", waiting_approvals: 4, starts: { count: 20, per: "day" } }, as("user"));
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`PUT ${B}/p1/limits`]);
    assert.deepEqual(sent[0].body, { waiting_approvals: 4, starts: { count: 20, per: "day" } });
  });

  it("the limits' period is one of the two names", () => {
    const schema = tools().set_workflow_limits.parameters as z.ZodType;
    assert.equal(schema.safeParse({ workflow_id: "p1", starts: { count: 5, per: "week" } }).success, false);
    assert.equal(schema.safeParse({ workflow_id: "p1", starts: { count: 5, per: "hour" } }).success, true);
  });

  it("a start that waits comes back as the backend answered: queued, with its position and the limit", async () => {
    answer = { status: 201, body: { run: { id: "r9", state: "queued" }, replayed: false, position: 2, limit: "open_runs" } };
    const out = JSON.parse(await tools().start_workflow_run.execute({ workflow_id: "p1" }, as("user")));
    assert.deepEqual([out.run.state, out.position, out.limit], ["queued", 2, "open_runs"]);
    assert.match(tools().start_workflow_run.description, /`queued`/);
  });

  it("a refused approval passes through by its code", async () => {
    answer = { status: 403, body: { detail: { code: "approver_not_seated", message: "Not seated." } } };
    const out = JSON.parse(await tools().approve_workflow_step.execute({ run_id: "r1", station_key: "gate" }, as("user")));
    assert.equal(out.code, "approver_not_seated", JSON.stringify(out));
  });
});

describe("trinity-enterprise#1553 M5 declaring approval stations and limits", () => {
  const APPROVAL_DEF = {
    slug: "s", name: "S",
    stations: [
      { key: "draft", agent: "alpha", playbook: "/fetch" },
      { key: "gate", kind: "approval", approver: { role: "approver", agent: "alpha" }, after: ["draft"] },
      { key: "send", agent: "alpha", playbook: "/publish", irreversible: true, after: ["gate"] },
    ],
    limits: { open_runs: 2, waiting_approvals: 1, starts: { count: 5, per: "day" } },
  };
  // The MCP layer parses the arguments with the tool's own schema before
  // execute; each case goes through that parse, as a real call does.
  const call = async (name: string, args: Record<string, unknown>) => {
    const t = tools()[name];
    const parsed = (t.parameters as z.ZodType).safeParse(args);
    assert.equal(parsed.success, true, JSON.stringify(parsed.error?.issues ?? null));
    return t.execute(parsed.data, as("user"));
  };

  it("declare_workflow takes an approval station, an irreversible station and a limits block, and sends them unchanged", async () => {
    await call("declare_workflow", APPROVAL_DEF);
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`POST ${B}`]);
    assert.deepEqual(sent[0].body, APPROVAL_DEF);
  });

  it("save_workflow_version takes the same, without the workflow id in the body", async () => {
    await call("save_workflow_version", { workflow_id: "p1", ...APPROVAL_DEF });
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`PUT ${B}/p1`]);
    assert.deepEqual(sent[0].body, APPROVAL_DEF);
  });

  it("the module's refusal of a save that changes the limits passes through by its code", async () => {
    answer = { status: 409, body: { detail: { code: "limits_change_by_save", message: "Use the limits route." } } };
    const out = JSON.parse(await call("save_workflow_version", { workflow_id: "p1", ...APPROVAL_DEF }));
    assert.deepEqual([out.success, out.code, out.error], [false, "limits_change_by_save", "Use the limits route."]);
  });

  it("a station the module refuses is sent, not refused by the tool, and the module's code comes back", async () => {
    answer = { status: 422, body: { detail: { code: "invalid_station", message: "Station gate: no approver." } } };
    const bad = { ...APPROVAL_DEF, stations: [{ key: "gate", kind: "approval" }] };
    const out = JSON.parse(await call("declare_workflow", bad));
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].body, bad);
    assert.equal(out.code, "invalid_station");
  });
});

describe("trinity-enterprise#1551 a station's readable name", () => {
  const shape = (name: unknown) => ({ slug: "s", name: "S", stations: [{ key: "draft", agent: "alpha", playbook: "/fetch", name }] });
  it("declare_workflow takes a station name up to 80 characters and refuses a longer one", () => {
    const params = tools().declare_workflow.parameters as z.ZodType;
    assert.equal(params.safeParse(shape("Draft the post")).success, true);
    assert.equal(params.safeParse(shape("x".repeat(81))).success, false);
    assert.equal(params.safeParse(shape(5)).success, false);
  });
});

describe("trinity-enterprise#1553 L10 the decision and run-read descriptions", () => {
  it("reject_workflow_step names the admin-seat case and the reason bound; both name a changed approver agent", () => {
    const t = tools();
    assert.match(t.reject_workflow_step.description, /admin seat/);
    assert.match(t.reject_workflow_step.description, /`reason_invalid`/);
    for (const name of ["approve_workflow_step", "reject_workflow_step"]) {
      assert.match(t[name].description, /`station_agent_changed`/, name);
    }
  });

  it("get_workflow_run says a stopped run shows whether its stop item is pending or could not be raised", () => {
    assert.match(tools().get_workflow_run.description, /`stop_item`/);
  });
});

describe("trinity-enterprise#1554 get_workflow_measures", () => {
  it("passes a refusal through by name and bounds days in the schema", async () => {
    answer = { status: 422, body: { detail: { code: "version_not_in_workflow", message: "That version is not a version of this workflow." } } };
    const out = JSON.parse(await tools().get_workflow_measures.execute({ slug: "s", version: "9" }, as("user")));
    assert.equal(out.success, false);
    assert.match(JSON.stringify(out), /version_not_in_workflow/);
    const schema = tools().get_workflow_measures.parameters;
    assert.equal(schema.safeParse({ slug: "s", days: 0 }).success, false);
    assert.equal(schema.safeParse({ slug: "s", days: 366 }).success, false);
    assert.equal(schema.safeParse({ slug: "s", days: 90 }).success, true);
  });
});

describe("trinity-enterprise#1655 a step's instructions and fixed values", () => {
  const STEP_DEF = {
    slug: "s", name: "S",
    stations: [
      { key: "a", agent: "alpha", playbook: "/fetch", outputs: { url: "string" } },
      { key: "b", agent: "alpha", playbook: "/summarise", after: ["a"], inputs: { topic: "string" },
        instructions: "Keep it short.",
        with: { tone: { value: "plain" }, url: { from: { step: "a", field: "url" } }, day: { start: "day" } } },
    ],
  };
  for (const tool of ["declare_workflow", "save_workflow_version", "check_workflow"]) {
    it(`${tool}: the station schema takes instructions, with, inputs and outputs`, () => {
      const shape = tools()[tool].parameters as z.ZodObject<any>;
      const parsed = shape.parse({ workflow_id: "p1", ...STEP_DEF }) as any;
      assert.deepEqual(parsed.stations[1].with, STEP_DEF.stations[1].with);
      assert.equal(parsed.stations[1].instructions, "Keep it short.");
      assert.deepEqual(parsed.stations[0].outputs, { url: "string" });
      assert.throws(() => shape.parse({ workflow_id: "p1", ...STEP_DEF,
        stations: [{ ...STEP_DEF.stations[0], with: { x: { value: "a", start: "b" } } }] }));
      assert.throws(() => shape.parse({ workflow_id: "p1", ...STEP_DEF,
        stations: [{ ...STEP_DEF.stations[0], outputs: { url: "text" } }] }));
      assert.throws(() => shape.parse({ workflow_id: "p1", ...STEP_DEF,
        stations: [{ ...STEP_DEF.stations[0], instructions: "x".repeat(1201) }] }));
    });
  }
  it("declare_workflow sends instructions and with through unchanged", async () => {
    await tools().declare_workflow.execute(STEP_DEF, as("user"));
    assert.deepEqual(sent[0].body, STEP_DEF);
  });
  it("check_workflow sends the declaration as the body, the workflow id only in the query", async () => {
    await tools().check_workflow.execute({ workflow_id: "p1", ...STEP_DEF }, as("user"));
    assert.equal(sent[0].path, `${B}/check?workflow_id=p1`);
    assert.deepEqual(sent[0].body, STEP_DEF);
  });
});

describe("start_workflow_run access note (trinity-enterprise#1655)", () => {
  it("says what the backend answers a not-named agent: one uniform 403, never a 404", async () => {
    const { TOOL_ACCESS_POLICY } = await import("../access.js");
    const how = (TOOL_ACCESS_POLICY.start_workflow_run as { how: string }).how;
    assert.match(how, /403/);
    assert.match(how, /agent_not_a_starter/);
    assert.doesNotMatch(how, /404/);
    assert.match(how, /owner's own and running now/);
  });
});

// ent#1549 review item 5: get_workflow_form tells the model to send the
// definition back; the definition below is the real stored shape (the module's
// own `canonical()` at the pinned commit, run on a declaration with a schedule
// and a starter). Sent back verbatim, every key must reach the backend: a
// dropped `schedule` stops the nightly run, a dropped `starters` takes the
// agent's right to start away, and the save still succeeds.
describe("trinity-enterprise#1549 a definition read from get_workflow_form saves back whole", () => {
  const READ_BACK = {
    slug: "nightly", name: "Nightly", stop_owner: null,
    stations: [
      { key: "a", agent: "alpha", playbook: "fetch", after: [], when: null, inputs: {}, outputs: { url: "string" }, check: null },
      { key: "b", agent: "alpha", playbook: "summarise", after: ["a"], when: null, inputs: {}, outputs: {}, check: null },
    ],
    schedule: { cron: "0 9 * * 1-5", enabled: true },
    starters: ["beta"],
  };
  const call = async (name: string, args: Record<string, unknown>) => {
    const t = tools()[name];
    const parsed = (t.parameters as z.ZodType).safeParse(args);
    assert.equal(parsed.success, true, JSON.stringify(parsed.error?.issues ?? null));
    return t.execute(parsed.data, as("user"));
  };

  it("get_workflow_form's definition, sent to save_workflow_version, keeps the schedule and the starters", async () => {
    await call("get_workflow_form", { workflow_id: "p1" });
    await call("save_workflow_version", { workflow_id: "p1", ...READ_BACK });
    assert.deepEqual(sent.map((s) => `${s.method} ${s.path}`), [`GET ${B}/p1/form`, `PUT ${B}/p1`]);
    assert.deepEqual(sent[1].body, READ_BACK);
  });

  it("check_workflow checks the same definition with its schedule and starters", async () => {
    await call("check_workflow", { workflow_id: "p1", ...READ_BACK });
    assert.equal(sent[0].path, `${B}/check?workflow_id=p1`);
    assert.deepEqual(sent[0].body, READ_BACK);
  });

  it("declare_workflow sends a schedule and starters too", async () => {
    await call("declare_workflow", READ_BACK);
    assert.deepEqual(sent[0].body, READ_BACK);
  });

  it("a key the tool does not know is sent, not dropped: the backend refuses it by name", async () => {
    answer = { status: 422, body: { detail: { code: "unknown_key", message: "Unknown keys: later." } } };
    const out = JSON.parse(await call("save_workflow_version", { workflow_id: "p1", ...READ_BACK, later: 1 }));
    assert.deepEqual(sent[0].body, { ...READ_BACK, later: 1 });
    assert.equal(out.code, "unknown_key");
  });

  it("a stop owner named by role travels back as read", async () => {
    const byRole = { ...READ_BACK, stop_owner: { role: "role:7", agent: "alpha" } };
    await call("save_workflow_version", { workflow_id: "p1", ...byRole });
    assert.deepEqual(sent[0].body, byRole);
  });

  it("get_workflow_form and save_workflow_version say the schedule and starters go back with the definition", () => {
    for (const tool of ["get_workflow_form", "save_workflow_version"]) {
      const d = tools()[tool].description as string;
      assert.match(d, /schedule/);
      assert.match(d, /starters/);
    }
  });
});

// ent#1549 review item 9: each description says what the module does.
describe("trinity-enterprise#1549 the workflow tools' descriptions match the module", () => {
  const stationShape = (tool: string) =>
    ((tools()[tool].parameters as z.ZodObject<any>).shape.stations as z.ZodArray<any>).element as z.ZodObject<any>;

  it("cancel_workflow_run says a queued or stopped run is cancelled too, and names what it refuses", () => {
    const d = tools().cancel_workflow_run.description as string;
    assert.doesNotMatch(d, /Refuses a run that is not running/);
    assert.match(d, /running, stopped or queued/);
    assert.match(d, /run_already_ended/);
  });

  for (const tool of ["declare_workflow", "save_workflow_version", "check_workflow"]) {
    it(`${tool}: a station offers no \`fields\` key (the module refuses it; \`outputs\` is the key)`, () => {
      assert.equal("fields" in stationShape(tool).shape, false);
    });
    it(`${tool}: a station's \`when\` states its shape`, () => {
      const d = stationShape(tool).shape.when.description as string;
      assert.match(d, /\{field, equals\}/);
      assert.match(d, /outputs/);
    });
  }

  it("list_declared_workflows lists archived workflows when asked, and only then", async () => {
    await tools().list_declared_workflows.execute({ archived: true }, as("user"));
    await tools().list_declared_workflows.execute({}, as("user"));
    await tools().list_declared_workflows.execute({ archived: false }, as("user"));
    assert.deepEqual(sent.map((s) => s.path), [`${B}?archived=true`, B, B]);
    assert.match(tools().list_declared_workflows.description as string, /archived/);
  });
});

// ent#1549 review item 10: server.ts wraps every tool in withAudit, which
// labels a call by throw/no-throw. These tools return their refusals, so
// without the stamp a refused or failed call was audited `success: true`.
describe("trinity-enterprise#1549 a refused or failed workflow call is audited as one", () => {
  let rows: Array<Record<string, unknown>> = [];
  beforeEach(() => {
    rows = [];
    configureAudit({ apiUrl: "http://audit.test", secret: "test-secret" });
    const backend = globalThis.fetch;
    globalThis.fetch = (async (url: string | URL, init?: RequestInit) => {
      if (String(url).endsWith("/api/internal/audit")) {
        rows.push(JSON.parse(String(init?.body)).details);
        return new Response("{}", { status: 200 });
      }
      return backend(url, init);
    }) as typeof fetch;
  });
  afterEach(() => {
    configureAudit({ apiUrl: "", secret: "" });
  });
  const audited = (name: string): ((p: unknown, ctx: unknown) => Promise<string>) =>
    withAudit(name, tools()[name].execute) as any;

  it("a refusal decided in the tool (an agent key on a person's act) is a denial, and no request is sent", async () => {
    const out = JSON.parse(await audited("save_workflow_version")({ workflow_id: "p1", ...DEF }, as("agent")));
    assert.equal(out.code, "persons_act");
    assert.equal(sent.length, 0);
    assert.deepEqual([rows.length, rows[0].success, rows[0].denied, rows[0].error], [1, false, true, "persons_act"]);
  });

  it("a scope the tools do not take is a denial", async () => {
    await audited("list_declared_workflows")({}, as("ops"));
    assert.deepEqual([rows[0].success, rows[0].denied, rows[0].error], [false, true, "key_not_supported"]);
  });

  it("a backend 403 is a denial, by its code", async () => {
    answer = { status: 403, body: { detail: { code: "agent_not_a_starter", message: "Not named." } } };
    const out = JSON.parse(await audited("start_workflow_run")({ workflow_id: "p1" }, as("agent")));
    assert.equal(out.code, "agent_not_a_starter");
    assert.deepEqual([rows[0].success, rows[0].denied, rows[0].error], [false, true, "HTTP 403: agent_not_a_starter"]);
  });

  it("a backend refusal that is not about who calls (409, 422, 404) is a failure, never a denial", async () => {
    for (const [status, code] of [[409, "limits_change_by_save"], [422, "unknown_key"], [404, "workflow_not_found"]] as const) {
      answer = { status, body: { detail: { code, message: "m" } } };
      await audited("save_workflow_version")({ workflow_id: "p1", ...DEF }, as("user"));
    }
    assert.deepEqual(rows.map((r) => [r.success, "denied" in r, r.error]), [
      [false, false, "HTTP 409: limits_change_by_save"],
      [false, false, "HTTP 422: unknown_key"],
      [false, false, "HTTP 404: workflow_not_found"],
    ]);
  });

  it("a backend error with no code is a failure named by its status", async () => {
    answer = { status: 500, body: { detail: "boom" } };
    await audited("get_workflow_run")({ run_id: "r1" }, as("user"));
    assert.deepEqual([rows[0].success, "denied" in rows[0], rows[0].error], [false, false, "HTTP 500"]);
  });

  it("a call that succeeds stays a success", async () => {
    await audited("get_workflow_run")({ run_id: "r1" }, as("user"));
    assert.deepEqual([rows[0].success, "denied" in rows[0], "error" in rows[0]], [true, false, false]);
  });
});
