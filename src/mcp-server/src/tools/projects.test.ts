/**
 * trinity-enterprise#661 — the Workspace Projects read tools.
 *
 * Pins the tool-layer contract:
 *   - `list_projects` / `get_project` proxy the agent read routes and never
 *     throw: every refusal comes back as a structured result the agent can
 *     reason about;
 *   - a 404 on the list is an OSS build (not available); a 404 on get is "not a
 *     project you are on" — the backend answers a missing project and one the
 *     agent is not active on identically, and the tool must not add a
 *     distinction the backend deliberately withholds;
 *   - a plain-string 403 is an unlicensed build, a `{code}` 403 is the
 *     agent-key gate — same status, different situations.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createProjectTools } from "./projects.js";
import { ApiError, TrinityClient as RealClient } from "../client.js";
import type { TrinityClient } from "../client.js";

function apiError(status: number, detail: unknown): ApiError {
  return new ApiError(status, JSON.stringify({ detail }));
}

const PROJECT = {
  id: "prj_0123456789abcdef", name: "Q4 launch", goal: "Ship it.", status: "active",
  visibility: "members", steward: null, tracker_url: null,
};

function makeTools(overrides: Partial<TrinityClient> = {}, calls: unknown[][] = []) {
  const fake: Partial<TrinityClient> = {
    getBaseUrl: () => "http://localhost:8000",
    listMyProjects: async () => {
      calls.push(["list"]);
      return [PROJECT];
    },
    getMyProject: async (id: string) => {
      calls.push(["get", id]);
      return { ...PROJECT, members: [], agents: ["a1"], linked_chat_count: 2, linked_room_count: 0 };
    },
    ...overrides,
  };
  return createProjectTools(fake as TrinityClient, false);
}

describe("ent#661 projects — proxy shape", () => {
  it("list_projects returns the enabled:true shape", async () => {
    const out = JSON.parse(await makeTools().list_projects.execute({}, {}));
    assert.equal(out.enabled, true);
    assert.equal(out.count, 1);
    assert.equal(out.projects[0].id, PROJECT.id);
  });

  it("get_project forwards the id and returns the project", async () => {
    const calls: unknown[][] = [];
    const out = JSON.parse(
      await makeTools({}, calls).get_project.execute({ project_id: PROJECT.id }, {}),
    );
    assert.deepEqual(calls[0], ["get", PROJECT.id]);
    assert.equal(out.success, true);
    assert.equal(out.linked_chat_count, 2);
  });
});

describe("ent#661 projects — honest refusals, never a throw", () => {
  it("list: a 404 is an OSS build", async () => {
    const tools = makeTools({ listMyProjects: async () => { throw apiError(404, "Not Found"); } });
    const out = JSON.parse(await tools.list_projects.execute({}, {}));
    assert.equal(out.enabled, false);
    assert.match(out.message, /not available/);
  });

  it("list: a string 403 is unlicensed, a code 403 is the agent-key gate", async () => {
    const unlicensed = makeTools({ listMyProjects: async () => { throw apiError(403, "Enterprise feature 'projects' is not licensed for this instance."); } });
    assert.match(JSON.parse(await unlicensed.list_projects.execute({}, {})).message, /not licensed/);
    const notAgent = makeTools({
      listMyProjects: async () => {
        throw apiError(403, { code: "agent_key_required", message: "x" });
      },
    });
    assert.match(JSON.parse(await notAgent.list_projects.execute({}, {})).message, /for an agent's own key/);
    assert.doesNotMatch(JSON.parse(await notAgent.list_projects.execute({}, {})).message, /pass agent_name/);
  });

  it("create_project: a user key naming an agent is refused act_as_not_offered and nothing is sent (trinity-enterprise#1322)", async () => {
    let called = 0;
    const tools = makeTools({
      createProjectAsAgent: async () => { called += 1; return {}; },
      asAgent: () => { called += 1; return {}; },
    } as unknown as Partial<TrinityClient>);
    const out = JSON.parse(
      await tools.create_project.execute({ name: "P", goal: "G", agent_name: "a1" }, { session: { scope: "user" } as never }),
    );
    assert.equal(out.success, false);
    assert.equal(out.code, "act_as_not_offered");
    assert.doesNotMatch(out.error, /agent context|agent-scoped key/);
    assert.equal(called, 0);
  });

  it("get: a 404 is 'not a project you are on', with no further distinction", async () => {
    const tools = makeTools({
      getMyProject: async () => {
        throw apiError(404, { code: "project_not_found", message: "Project not found." });
      },
    });
    const out = JSON.parse(await tools.get_project.execute({ project_id: "prj_x" }, {}));
    assert.equal(out.success, false);
    assert.equal(out.not_found, true);
  });
});

describe("ent#661 v2 — tasks, log and items", () => {
  it("create_project_task forwards the body without the project id", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectTask: async (pid: string, body: Record<string, unknown>) => {
        calls.push([pid, body]);
        return { id: "T-001", title: body.title };
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(
      await tools.create_project_task.execute({ project_id: "prj_1", title: "Draft" }, {}),
    );
    assert.deepEqual(calls[0], ["prj_1", { title: "Draft" }]);
    assert.equal(out.success, true);
    assert.equal(out.id, "T-001");
  });

  it("a refused done surfaces the backend's code, never a throw", async () => {
    const tools = makeTools({
      updateProjectTask: async () => {
        throw apiError(403, { code: "done_needs_verification", message: "Move it to pending-verification." });
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(
      await tools.update_project_task.execute({ project_id: "prj_1", task_id: "T-001", status: "done" }, {}),
    );
    assert.equal(out.success, false);
    assert.equal(out.code, "done_needs_verification");
    assert.match(out.error, /pending-verification/);
  });

  it("a project the agent is not on reads as not_found", async () => {
    const tools = makeTools({
      addProjectLogEntry: async () => {
        throw apiError(404, { code: "project_not_found", message: "Project not found." });
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(
      await tools.add_project_log_entry.execute({ project_id: "prj_x", kind: "decision", body: "x" }, {}),
    );
    assert.equal(out.not_found, true);
  });

  it("link_to_project sends only kind and target", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      linkToProject: async (pid: string, body: Record<string, unknown>) => {
        calls.push([pid, body]);
        return body;
      },
    } as Partial<TrinityClient>);
    await tools.link_to_project.execute({ project_id: "prj_1", kind: "file", target_id: "f1" }, {});
    assert.deepEqual(calls[0], ["prj_1", { kind: "file", target_id: "f1" }]);
  });
});

describe("ent#661 v2 — the assignee maps to the task's agent field", () => {
  it("create_project_task sends assignee as agent", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectTask: async (pid: string, body: Record<string, unknown>) => {
        calls.push([pid, body]);
        return {};
      },
    } as Partial<TrinityClient>);
    await tools.create_project_task.execute({ project_id: "prj_1", title: "x", assignee: "scout" }, {});
    assert.deepEqual(calls[0], ["prj_1", { title: "x", agent: "scout" }]);
  });
});

describe("ent#661 — the turn id rides every project call; the audience gate's refusal is honest", () => {
  const session = { session: { executionId: "exec-42" } } as never;

  it("each tool forwards the platform-supplied turn id, never a parameter", async () => {
    const turns: unknown[] = [];
    const rec = (i: number) => async (...args: unknown[]) => {
      turns.push(args[i]);
      return i === 0 ? [] : { ok: true };
    };
    const tools = makeTools({
      listMyProjects: rec(0) as never,
      getMyProject: rec(1) as never,
      listProjectTasks: rec(2) as never,
      getProjectLog: rec(2) as never,
      addProjectLogEntry: rec(2) as never,
      readProjectContext: rec(3) as never,
    });
    await tools.list_projects.execute({}, session);
    await tools.get_project.execute({ project_id: PROJECT.id }, session);
    await tools.list_project_tasks.execute({ project_id: PROJECT.id }, session);
    await tools.get_project_log.execute({ project_id: PROJECT.id }, session);
    await tools.add_project_log_entry.execute({ project_id: PROJECT.id, kind: "note", body: "x" }, session);
    await tools.read_project_context.execute({ project_id: PROJECT.id, item_id: "ctx_1" }, session);
    assert.deepEqual(turns, ["exec-42", "exec-42", "exec-42", "exec-42", "exec-42", "exec-42"]);
  });

  it("the client sends it as X-Trinity-Execution-Id, and nothing without one", async () => {
    const client = new RealClient("http://localhost:8000");
    const seen: unknown[] = [];
    (client as unknown as { request: unknown }).request = async (...args: unknown[]) => {
      seen.push(args[5]);
      return { projects: [] };
    };
    await client.listMyProjects("exec-42");
    await client.listMyProjects();
    assert.deepEqual(seen, [{ "X-Trinity-Execution-Id": "exec-42" }, undefined]);
  });

  it("an outside audience is refused in words the agent can act on", async () => {
    const tools = makeTools({
      listMyProjects: async () => {
        throw apiError(403, { code: "external_audience", message: "m" });
      },
    });
    const out = JSON.parse(await tools.list_projects.execute({}, session));
    assert.equal(out.enabled, false);
    assert.match(out.message, /internal conversations/);
  });
});

describe("ent#661 v3 — the steward's tools", () => {
  const session = { session: { executionId: "exec-7" } } as never;

  it("get_steward_digest returns the digest and forwards the turn", async () => {
    const turns: unknown[] = [];
    const tools = makeTools({
      getStewardDigest: (async (turn?: string) => {
        turns.push(turn);
        return [{ project: { id: PROJECT.id }, attention: 2 }];
      }) as never,
    });
    const out = JSON.parse(await tools.get_steward_digest.execute({}, session));
    assert.equal(out.count, 1);
    assert.deepEqual(turns, ["exec-7"]);
  });

  it("set_project_health sends state and note, and a refusal is structured", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      setProjectHealth: (async (id: string, body: unknown, turn?: string) => {
        calls.push([id, body, turn]);
        return { health: { state: "at-risk" } };
      }) as never,
    });
    await tools.set_project_health.execute({ project_id: PROJECT.id, state: "at-risk", note: "late" }, session);
    assert.deepEqual(calls[0], [PROJECT.id, { state: "at-risk", note: "late" }, "exec-7"]);

    const refused = makeTools({
      setProjectHealth: (async () => {
        throw apiError(403, { code: "not_permitted", message: "Only the project's steward or its creator sets its health." });
      }) as never,
    });
    const out = JSON.parse(await refused.set_project_health.execute({ project_id: PROJECT.id, state: "on-track" }, session));
    assert.equal(out.success, false);
    assert.equal(out.code, "not_permitted");
  });

  it("link_to_project accepts an ask", async () => {
    const tools = makeTools();
    const kind = (tools.link_to_project.parameters as { shape: { kind: { options: string[] } } }).shape.kind.options;
    assert.ok(kind.includes("ask"));
  });
});

describe("ent#588 — an agent starts or imports a project (projects.manage)", () => {
  it("create_project sends name and goal, and the tracker only when given", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectAsAgent: async (body: Record<string, unknown>) => {
        calls.push(["create", body]);
        return { ...PROJECT, steward: { kind: "agent", ref: "a1" } };
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.create_project.execute({ name: "Q4 launch", goal: "Ship it." }));
    assert.equal(out.success, true);
    assert.equal(out.project.id, PROJECT.id);
    assert.deepEqual(calls, [["create", { name: "Q4 launch", goal: "Ship it." }]]);
  });

  it("without the grant the named refusal comes back, never a throw", async () => {
    const tools = makeTools({
      createProjectAsAgent: async () => {
        throw apiError(403, { code: "project_management_not_permitted", message: "No project-management permission." });
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.create_project.execute({ name: "x", goal: "y" }));
    assert.equal(out.success, false);
    assert.equal(out.code, "project_management_not_permitted");
  });

  it("create_project and import_project offer no steward: another agent needs an approval (#1194 ruling)", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectAsAgent: async (body: Record<string, unknown>) => { calls.push(["create", body]); return PROJECT; },
      importProjectAsAgent: async (...args: unknown[]) => { calls.push(["import", ...args]); return PROJECT; },
    } as Partial<TrinityClient>);
    assert.equal("steward" in (tools.create_project.parameters as any).shape, false);
    assert.equal("steward" in (tools.import_project.parameters as any).shape, false);
    await tools.create_project.execute({ name: "x", goal: "y", steward: "pm" } as any);
    await tools.import_project.execute({ path: "project_files/q4", steward: "pm" } as any);
    assert.deepEqual(calls[0], ["create", { name: "x", goal: "y" }]);
    assert.deepEqual(calls[1].slice(0, 2), ["import", "project_files/q4"]);
    assert.equal(calls[1].includes("pm"), false);
    assert.match(tools.create_project.description, /owner's approval/);
    assert.doesNotMatch(tools.create_project.description, /propose_project_changes/);
  });

  it("import_project states the folder format and hands over what was left out (trinity#4904)", async () => {
    const answer = {
      id: "prj_1", name: "Q4", imported: { goal: false, tasks: 2, log_entries: 0, decisions: 0 },
      skipped: [{ file: "brief.pdf", reason: "not part of a project folder" }],
    };
    const tools = makeTools({ importProjectAsAgent: async () => answer });
    const out = JSON.parse(await tools.import_project.execute({ path: "project_files/q4" }));
    assert.deepEqual(out.project, answer);
    for (const said of ["## Goal", "tasks/*.md", "log.md", "decisions.md", "Definition of Done", "`skipped`", "import again"]) {
      assert.ok(tools.import_project.description.includes(said), said);
    }
  });

  it("import_project forwards only the path; a second import's 409 is surfaced", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      importProjectAsAgent: async (path: string) => {
        calls.push(["import", path]);
        throw apiError(409, { code: "already_imported", message: "This folder was already imported." });
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.import_project.execute({ path: "project_files/q4" }));
    assert.deepEqual(calls, [["import", "project_files/q4"]]);
    assert.equal(out.success, false);
    assert.equal(out.code, "already_imported");
  });
});

describe("ent#980 — the steward proposes people; the creator approves once", () => {
  it("propose_project_changes forwards only what was given, without the project id", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      proposeProjectChanges: async (projectId: string, body: Record<string, unknown>) => {
        calls.push([projectId, body]);
        return { proposal_id: "ppr_1", state: "pending", waiting_on: "alice@example.com" };
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.propose_project_changes.execute({
      project_id: PROJECT.id,
      members: ["bob@example.com", "role:compliance-lead"],
      task_owners: [{ task_id: "T-001", owner: "bob@example.com" }],
    }));
    assert.equal(out.success, true);
    assert.equal(out.waiting_on, "alice@example.com");
    assert.deepEqual(calls, [[PROJECT.id, {
      members: ["bob@example.com", "role:compliance-lead"],
      task_owners: [{ task_id: "T-001", owner: "bob@example.com" }],
    }]]);
  });

  it("a pending proposal and a missing grant come back as named refusals", async () => {
    for (const [status, code] of [
      [409, "already_pending"], [403, "project_management_not_permitted"],
      // trinity-enterprise#1089: the four primary-contact refusals are relayed by name.
      [422, "primary_unassigned"], [422, "primary_cannot_open_agent"],
      [422, "primary_cannot_open_project"], [422, "primary_cannot_apply"],
    ] as const) {
      const tools = makeTools({
        proposeProjectChanges: async () => {
          throw apiError(status, { code, message: "refused" });
        },
      } as Partial<TrinityClient>);
      const out = JSON.parse(await tools.propose_project_changes.execute({ project_id: PROJECT.id, members: ["b@example.com"] }));
      assert.equal(out.success, false);
      assert.equal(out.code, code);
    }
  });
});

describe("trinity-enterprise#1089 — any agent on the project requests; its primary approves", () => {
  it("forwards remove_members and remove_agents with the other verbs", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      proposeProjectChanges: async (projectId: string, body: Record<string, unknown>) => {
        calls.push([projectId, body]);
        return { proposal_id: "ppr_2", state: "pending", waiting_on: "primary" };
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.propose_project_changes.execute({
      project_id: PROJECT.id,
      members: ["bob@example.com"],
      remove_members: ["carol@example.com"],
      remove_agents: ["scout"],
    }));
    assert.equal(out.success, true);
    assert.equal(out.waiting_on, "primary");
    assert.deepEqual(calls, [[PROJECT.id, {
      members: ["bob@example.com"],
      remove_members: ["carol@example.com"],
      remove_agents: ["scout"],
    }]]);
  });

  it("bounds the removal lists as the backend does (20 members, 10 agents)", () => {
    const shape = makeTools({} as Partial<TrinityClient>).propose_project_changes.parameters;
    const emails = (n: number) => Array.from({ length: n }, (_, i) => `p${i}@example.com`);
    const agents = (n: number) => Array.from({ length: n }, (_, i) => `a${i}`);
    assert.equal(shape.safeParse({ project_id: PROJECT.id, remove_members: emails(20) }).success, true);
    assert.equal(shape.safeParse({ project_id: PROJECT.id, remove_members: emails(21) }).success, false);
    assert.equal(shape.safeParse({ project_id: PROJECT.id, remove_agents: agents(10) }).success, true);
    assert.equal(shape.safeParse({ project_id: PROJECT.id, remove_agents: agents(11) }).success, false);
  });

  it("the description says who decides and what Approve does, within the budget", () => {
    const d = makeTools({} as Partial<TrinityClient>).propose_project_changes.description;
    assert.ok(d.length <= 2048, `${d.length} chars`);
    assert.ok(d.includes(
      "It goes to YOUR primary contact (Agent › Access) as one Inbox decision — not to the project's creator"));
    assert.ok(d.includes(
      "Approve applies it as them, once; anything they couldn't do on the project themselves is reported as not applied, by name"));
    assert.doesNotMatch(d, /As a project's steward/);
    for (const code of ["primary_unassigned", "primary_cannot_open_agent", "primary_cannot_open_project",
      "primary_cannot_apply", "already_pending", "proposal_pending", "project_management_not_permitted"]) {
      assert.ok(d.includes(code), `missing ${code}`);
    }
  });
});


describe("ent#1193 read_project_context", () => {
  it("forwards the item and the offset, and returns the part with its named truncation", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      readProjectContext: (async (pid: string, item: string, offset: number) => {
        calls.push([pid, item, offset]);
        return { id: item, text: "part one", truncated: true, shown_bytes: 8, total_bytes: 20, next_offset: 8 };
      }) as never,
    });
    const first = JSON.parse(await tools.read_project_context.execute({ project_id: PROJECT.id, item_id: "ctx_1" }, {}));
    assert.equal(first.success, true);
    assert.equal(first.truncated, true);
    assert.equal(first.next_offset, 8);
    await tools.read_project_context.execute({ project_id: PROJECT.id, item_id: "ctx_1", offset: 8 }, {});
    assert.deepEqual(calls, [[PROJECT.id, "ctx_1", 0], [PROJECT.id, "ctx_1", 8]]);
  });

  it("a 404 comes back as a structured result, never a throw", async () => {
    const tools = makeTools({
      readProjectContext: (async () => { throw apiError(404, { code: "context_not_found", message: "Not found." }); }) as never,
    });
    const out = JSON.parse(await tools.read_project_context.execute({ project_id: PROJECT.id, item_id: "nope" }, {}));
    assert.equal(out.success, false);
  });

  it("the client calls the agent route with the offset", async () => {
    const client = new RealClient("http://localhost:8000");
    const seen: unknown[] = [];
    (client as unknown as { request: unknown }).request = async (...args: unknown[]) => {
      seen.push([args[0], args[1]]);
      return {};
    };
    await client.readProjectContext("prj_1", "ctx 1", 204800);
    assert.deepEqual(seen, [["GET", "/api/enterprise/projects/agent/projects/prj_1/context/ctx%201?offset=204800"]]);
  });
});

describe("ent#1105 — list_project_executions", () => {
  const session = { session: { executionId: "exec-9" } } as never;

  it("the description fits the cap and carries the pinned sentence", () => {
    const d = makeTools().list_project_executions.description;
    assert.ok(d.length < 2048, `description is ${d.length} chars`);
    assert.ok(d.includes("Rows you cannot open show only the agent and status; open a run with get_execution_result."));
    assert.match(d, /"ended" = completed_at/);
  });

  it("forwards the id, the set filters and the turn; returns the page", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      listProjectExecutions: (async (id: string, filters: unknown, turn?: string) => {
        calls.push([id, filters, turn]);
        return { project_id: id, rows: [{ agent_name: "a1", status: "success", fenced: true }], next_cursor: null };
      }) as never,
    });
    const out = JSON.parse(await tools.list_project_executions.execute(
      { project_id: PROJECT.id, status: "failed", limit: 10, cursor: "c1" }, session));
    assert.equal(out.success, true);
    assert.equal(out.rows[0].fenced, true);
    assert.deepEqual(calls[0], [PROJECT.id, { status: "failed", limit: 10, cursor: "c1" }, "exec-9"]);
  });

  it("the client builds the agent route with an encoded id and only the set params", async () => {
    const client = new RealClient("http://localhost:8000");
    const seen: unknown[][] = [];
    (client as unknown as { request: unknown }).request = async (...args: unknown[]) => {
      seen.push([args[0], args[1], args[5]]);
      return { rows: [] };
    };
    await client.listProjectExecutions("prj/a b", { since: "2026-11-01T00:00:00Z", agent: "a 1", status: undefined, limit: 5 }, "exec-9");
    await client.listProjectExecutions("prj_1");
    const [method, path, headers] = seen[0] as [string, string, unknown];
    assert.equal(method, "GET");
    const [base, query] = path.split("?");
    assert.equal(base, "/api/enterprise/projects/agent/projects/prj%2Fa%20b/executions");
    const q = new URLSearchParams(query);
    assert.equal(q.get("since"), "2026-11-01T00:00:00Z");
    assert.equal(q.get("agent"), "a 1");
    assert.equal(q.get("limit"), "5");
    assert.equal(q.has("status"), false);
    assert.deepEqual(headers, { "X-Trinity-Execution-Id": "exec-9" });
    assert.equal(seen[1][1], "/api/enterprise/projects/agent/projects/prj_1/executions");
  });

  it("task_id takes up to 64 characters, the backend route's bound", () => {
    const params = makeTools().list_project_executions.parameters as unknown as {
      safeParse: (v: unknown) => { success: boolean };
    };
    assert.equal(params.safeParse({ project_id: PROJECT.id, task_id: "t".repeat(64) }).success, true);
    assert.equal(params.safeParse({ project_id: PROJECT.id, task_id: "t".repeat(65) }).success, false);
  });

  it("a live-turn refusal is structured, never a throw", async () => {
    const tools = makeTools({
      listProjectExecutions: (async () => {
        throw apiError(403, { code: "turn_not_live", message: "Runs are listed only inside your own live turn." });
      }) as never,
    });
    const out = JSON.parse(await tools.list_project_executions.execute({ project_id: PROJECT.id }, session));
    assert.equal(out.success, false);
    assert.equal(out.code, "turn_not_live");
  });
});

describe("ent#1232 — task shape: todo, subtasks, blocked-by, tasks for people", () => {
  const TOOL_NAMES = [
    "list_projects", "get_project", "list_project_tasks", "create_project_task", "update_project_task",
    "add_project_task_note", "read_project_context", "get_project_log", "add_project_log_entry",
    "link_to_project", "get_steward_digest", "create_project", "import_project",
    "propose_project_changes", "set_project_health", "start_project_task",
  ] as const;

  it("every project tool description stays under 2048 characters", () => {
    const tools = makeTools({} as Partial<TrinityClient>) as Record<string, { description: string }>;
    for (const name of TOOL_NAMES) {
      const d = tools[name].description;
      assert.ok(d.length < 2048, `${name}: ${d.length} chars`);
    }
  });

  it("list_project_tasks forwards view 'next' to the client, and only when asked", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      listProjectTasks: (async (pid: string, status: string, _turn?: string, view?: string) => {
        calls.push([pid, status, view]);
        return [{ id: "T-002", status: "todo", unblocked: true }];
      }) as never,
    });
    const out = JSON.parse(await tools.list_project_tasks.execute({ project_id: "prj_1", view: "next" }, {}));
    assert.equal(out.count, 1);
    await tools.list_project_tasks.execute({ project_id: "prj_1" }, {});
    assert.deepEqual(calls, [["prj_1", "open", "next"], ["prj_1", "open", undefined]]);
    const shape = tools.list_project_tasks.parameters;
    assert.equal(shape.safeParse({ project_id: "prj_1", view: "next" }).success, true);
    assert.equal(shape.safeParse({ project_id: "prj_1", view: "soon" }).success, false);
  });

  it("the client sends view as its own query parameter, never as a status", async () => {
    const client = new RealClient("http://localhost:8000");
    const seen: unknown[] = [];
    (client as unknown as { request: unknown }).request = async (...args: unknown[]) => {
      seen.push(args[1]);
      return { tasks: [] };
    };
    await client.listProjectTasks("prj_1", "open", undefined, "next");
    await client.listProjectTasks("prj_1", "open");
    assert.deepEqual(seen, [
      "/api/enterprise/projects/agent/projects/prj_1/tasks?status=open&view=next",
      "/api/enterprise/projects/agent/projects/prj_1/tasks?status=open",
    ]);
  });

  it("create_project_task forwards parent, blocked_by and for_person", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectTask: async (pid: string, body: Record<string, unknown>) => {
        calls.push([pid, body]);
        return { id: "T-005" };
      },
    } as Partial<TrinityClient>);
    await tools.create_project_task.execute({
      project_id: "prj_1", title: "Sign the contract", parent: "T-001", blocked_by: ["T-003", "T-004"],
      for_person: true, owner: "alex@example.com",
    } as never, {});
    const parsed = tools.create_project_task.parameters.parse({
      project_id: "prj_1", title: "x", parent: "T-001", blocked_by: ["T-003"], for_person: true,
    });
    assert.deepEqual([parsed.parent, parsed.blocked_by, parsed.for_person], ["T-001", ["T-003"], true]);
    assert.deepEqual(calls[0], ["prj_1", {
      title: "Sign the contract", parent: "T-001", blocked_by: ["T-003", "T-004"],
      for_person: true, owner: "alex@example.com",
    }]);
  });

  it("todo is a status a task can be set to; next is not", () => {
    const shape = makeTools({} as Partial<TrinityClient>).update_project_task.parameters;
    assert.equal(shape.safeParse({ project_id: "prj_1", task_id: "T-001", status: "todo" }).success, true);
    assert.equal(shape.safeParse({ project_id: "prj_1", task_id: "T-001", status: "next" }).success, false);
  });

  it("update_project_task: parent null clears it and is sent as null; links go by add and remove", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      updateProjectTask: async (pid: string, tid: string, body: Record<string, unknown>) => {
        calls.push([pid, tid, body]);
        return { id: tid };
      },
    } as Partial<TrinityClient>);
    const shape = tools.update_project_task.parameters;
    const parsed = shape.parse({ project_id: "prj_1", task_id: "T-002", parent: null, blocked_by_add: ["T-004"] });
    assert.equal(parsed.parent, null);
    assert.deepEqual(parsed.blocked_by_add, ["T-004"]);
    await tools.update_project_task.execute({
      project_id: "prj_1", task_id: "T-002", parent: null, blocked_by_add: ["T-004"], blocked_by_remove: ["T-003"],
    } as never, {});
    assert.deepEqual(calls[0], ["prj_1", "T-002", {
      parent: null, blocked_by_add: ["T-004"], blocked_by_remove: ["T-003"],
    }]);
    assert.equal(JSON.stringify(calls[0][2]).includes('"parent":null'), true);
  });

  it("caps the blocker lists at 20 ids of the form T-NNN, as the backend does", () => {
    const tools = makeTools({} as Partial<TrinityClient>);
    const ids = (n: number) => Array.from({ length: n }, (_, i) => `T-${String(i + 1).padStart(3, "0")}`);
    const create = tools.create_project_task.parameters;
    assert.equal(create.safeParse({ project_id: "p", title: "x", blocked_by: ids(20) }).success, true);
    assert.equal(create.safeParse({ project_id: "p", title: "x", blocked_by: ids(21) }).success, false);
    assert.equal(create.safeParse({ project_id: "p", title: "x", blocked_by: ["T-1; DROP"] }).success, false);
    const update = tools.update_project_task.parameters;
    assert.equal(update.safeParse({ project_id: "p", task_id: "T-001", blocked_by_add: ids(21) }).success, false);
    assert.equal(update.safeParse({ project_id: "p", task_id: "T-001", blocked_by_remove: ids(21) }).success, false);
  });

  it("a circle is refused by name with its path, never a throw", async () => {
    const tools = makeTools({
      updateProjectTask: async () => {
        throw apiError(422, { code: "blocker_cycle", message: "That link would make a circle: T-004 → T-007 → T-004." });
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.update_project_task.execute(
      { project_id: "prj_1", task_id: "T-004", blocked_by_add: ["T-007"] } as never, {}));
    assert.equal(out.success, false);
    assert.equal(out.code, "blocker_cycle");
    assert.match(out.error, /T-004 → T-007 → T-004/);
  });

  it("done without a done claim: the note is sent, and a missing one is refused by name", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      updateProjectTask: async (pid: string, tid: string, body: Record<string, unknown>) => {
        calls.push([pid, tid, body]);
        if (!body.note) {
          throw apiError(422, { code: "done_without_claim_needs_note", message: "Add a note saying how it was finished." });
        }
        return { id: tid, status: "done", closed_without_claim: true };
      },
    } as Partial<TrinityClient>);
    const refused = JSON.parse(await tools.update_project_task.execute(
      { project_id: "prj_1", task_id: "T-005", status: "done" } as never, {}));
    assert.equal(refused.success, false);
    assert.equal(refused.code, "done_without_claim_needs_note");
    const out = JSON.parse(await tools.update_project_task.execute(
      { project_id: "prj_1", task_id: "T-005", status: "done", note: "Shipped by hand." } as never, {}));
    assert.deepEqual(calls[1], ["prj_1", "T-005", { status: "done", note: "Shipped by hand." }]);
    assert.equal(out.closed_without_claim, true);
  });

  it("the descriptions say what done without a done claim means", () => {
    const tools = makeTools({} as Partial<TrinityClient>);
    for (const name of ["update_project_task", "list_project_tasks"] as const) {
      const d = tools[name].description;
      assert.ok(d.includes("its output may not exist; read the note"), `${name}: missing the meaning`);
      assert.ok(d.length < 2048, `${name}: ${d.length} chars`);
    }
    assert.ok(tools.update_project_task.description.includes("done_without_claim_needs_note"));
    assert.ok(tools.update_project_task.description.includes("closed_without_claim"));
    assert.ok(tools.list_project_tasks.description.includes("blockers_closed_without_claim"));
  });

  it("the descriptions name the new rules and their refusals", () => {
    const tools = makeTools({} as Partial<TrinityClient>);
    const create = tools.create_project_task.description;
    for (const word of ["todo", "parent", "blocked_by", "for_person", "one level", "blocker_cycle",
      "only_the_steward_assigns_people", "person_task_has_agent", "person_task_needs_owner"]) {
      assert.ok(create.includes(word), `create_project_task: missing ${word}`);
    }
    const update = tools.update_project_task.description;
    for (const word of ["blocked_by_add", "blocked_by_remove", "parent", "null", "person_marks_done",
      "blocker_cycle", "Finishing every subtask does not finish the parent"]) {
      assert.ok(update.includes(word), `update_project_task: missing ${word}`);
    }
    const list = tools.list_project_tasks.description;
    for (const word of ["view", "next", "waiting_for", "unblocked", "subtasks", "creator", "assigned_to"]) {
      assert.ok(list.includes(word), `list_project_tasks: missing ${word}`);
    }
  });
});

describe("ent#1235 — start_project_task", () => {
  const session = { session: { executionId: "exec-7" } } as never;
  it("sends the agent with the turn and a deterministic Idempotency-Key", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      startProjectTask: (async (pid: string, tid: string, agent: string, turn?: string, key?: string) => {
        calls.push([pid, tid, agent, turn, key]);
        return { state: "proposed", run: { id: "R-1", state: "proposed" } };
      }) as never,
    });
    const args = { project_id: PROJECT.id, task_id: "T-003", agent: "a-worker" };
    const out = JSON.parse(await tools.start_project_task.execute(args, session));
    assert.equal(out.success, true);
    assert.equal(out.state, "proposed");
    assert.equal(out.run.id, "R-1");
    await tools.start_project_task.execute(args, session);
    assert.deepEqual(calls[0].slice(0, 4), [PROJECT.id, "T-003", "a-worker", "exec-7"]);
    assert.ok(String(calls[0][4]).startsWith("mcp:"));
    assert.equal(calls[0][4], calls[1][4], "a retried call carries the same key");
    await tools.start_project_task.execute({ ...args, task_id: "T-004" }, session);
    assert.notEqual(calls[2][4], calls[0][4], "another task is another key");
  });

  it("a refusal comes back structured with its code", async () => {
    const tools = makeTools({
      startProjectTask: (async () => {
        throw apiError(409, { code: "mode_track", message: "In Track a person starts each task's run." });
      }) as never,
    });
    const out = JSON.parse(await tools.start_project_task.execute(
      { project_id: PROJECT.id, task_id: "T-003", agent: "a-worker" }, session));
    assert.equal(out.success, false);
    assert.equal(out.code, "mode_track");
    assert.match(out.error, /In Track/);
  });

  it("the client posts to the run route with both headers", async () => {
    const client = new RealClient("http://backend");
    const seen: unknown[][] = [];
    (client as unknown as { request: (...a: unknown[]) => Promise<unknown> }).request = async (...a: unknown[]) => {
      seen.push(a);
      return { state: "started" };
    };
    await client.startProjectTask("prj_1", "T-003", "a-worker", "exec-9", "mcp:k");
    assert.deepEqual(seen[0], ["POST", "/api/enterprise/projects/agent/projects/prj_1/tasks/T-003/runs",
      { agent: "a-worker" }, false, undefined, { "X-Trinity-Execution-Id": "exec-9", "Idempotency-Key": "mcp:k" }]);
  });

  it("names the modes and the refusals in its description", () => {
    const d = (makeTools({} as Partial<TrinityClient>) as Record<string, { description: string }>)
      .start_project_task.description;
    for (const word of ["Track", "Propose", "Auto", "mode_track", "project_stopped", "task_is_for_a_person",
                        "only_the_steward_starts", "auto_origin_unavailable", "context.run_id"]) {
      assert.ok(d.includes(word), word);
    }
    assert.ok(d.length <= 2048, `start_project_task is ${d.length} characters`);
  });
});

describe("ent#1240 — GitHub refs on create_/update_project_task", () => {
  it("create_project_task forwards refs and drops keys it does not declare", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectTask: async (pid: string, body: Record<string, unknown>) => {
        calls.push([pid, body]);
        return { id: "T-002", refs: [] };
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.create_project_task.execute(
      { project_id: "prj_1", title: "Ship", refs: ["octo/hello#7"], priority: "p0", stray: "x" } as never,
      {},
    ));
    assert.equal(out.success, true);
    assert.deepEqual(calls[0], ["prj_1", { title: "Ship", refs: ["octo/hello#7"] }]);
  });

  it("update_project_task forwards refs_add / refs_remove and nothing undeclared", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      updateProjectTask: async (pid: string, tid: string, body: Record<string, unknown>) => {
        calls.push([pid, tid, body]);
        return { id: tid };
      },
    } as Partial<TrinityClient>);
    await tools.update_project_task.execute(
      { project_id: "prj_1", task_id: "T-001", refs_add: ["https://github.com/octo/hello/pull/9"], refs_remove: ["ref_abc"], priority: "p0", stray: 1 } as never,
      {},
    );
    assert.deepEqual(calls[0], ["prj_1", "T-001", { refs_add: ["https://github.com/octo/hello/pull/9"], refs_remove: ["ref_abc"] }]);
  });

  it("the schemas cap refs at 10 items of 300 characters", () => {
    const tools = makeTools();
    const create = tools.create_project_task.parameters;
    assert.equal(create.safeParse({ project_id: "p", title: "t", refs: Array(10).fill("o/r#1") }).success, true);
    assert.equal(create.safeParse({ project_id: "p", title: "t", refs: Array(11).fill("o/r#1") }).success, false);
    assert.equal(create.safeParse({ project_id: "p", title: "t", refs: ["x".repeat(301)] }).success, false);
    const update = tools.update_project_task.parameters;
    assert.equal(update.safeParse({ project_id: "p", task_id: "T-1", refs_add: Array(11).fill("o/r#1") }).success, false);
    assert.equal(update.safeParse({ project_id: "p", task_id: "T-1", refs_remove: Array(11).fill("ref_x") }).success, false);
  });

  it("both descriptions say refs are read-only and are not a done", () => {
    const tools = makeTools();
    for (const t of [tools.create_project_task, tools.update_project_task]) {
      assert.match(t.description, /never writes to GitHub/);
      assert.match(t.description, /does not finish the task/);
      assert.ok(t.description.length <= 2048, `${t.name} is ${t.description.length} characters`);
    }
  });
});

describe("ent#1233 — a task's milestone", () => {
  it("create and update forward `milestone`; null takes a task out of its milestone", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      createProjectTask: async (pid: string, body: Record<string, unknown>) => {
        calls.push(["create", pid, body]);
        return { id: "T-005", milestone: body.milestone };
      },
      updateProjectTask: async (pid: string, tid: string, body: Record<string, unknown>) => {
        calls.push(["update", pid, tid, body]);
        return { id: tid };
      },
    } as Partial<TrinityClient>);
    await tools.create_project_task.execute({ project_id: "prj_1", title: "Invite", milestone: "ms_abc" } as never, {});
    await tools.update_project_task.execute({ project_id: "prj_1", task_id: "T-005", milestone: null } as never, {});
    assert.deepEqual(calls, [
      ["create", "prj_1", { title: "Invite", milestone: "ms_abc" }],
      ["update", "prj_1", "T-005", { milestone: null }],
    ]);
    assert.equal(tools.update_project_task.parameters.parse(
      { project_id: "p", task_id: "T-001", milestone: null }).milestone, null);
    assert.equal(tools.create_project_task.parameters.safeParse(
      { project_id: "p", title: "x", milestone: "m".repeat(41) }).success, false);
  });

  it("list_project_tasks forwards `milestone`, and the client sends it as its own query parameter", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      listProjectTasks: (async (pid: string, status: string, _turn?: string, view?: string, milestone?: string) => {
        calls.push([pid, status, view, milestone]);
        return [];
      }) as never,
    });
    await tools.list_project_tasks.execute({ project_id: "prj_1", milestone: "ms_abc" }, {});
    await tools.list_project_tasks.execute({ project_id: "prj_1" }, {});
    assert.deepEqual(calls, [["prj_1", "open", undefined, "ms_abc"], ["prj_1", "open", undefined, undefined]]);

    const client = new RealClient("http://localhost:8000");
    const seen: unknown[] = [];
    (client as unknown as { request: unknown }).request = async (...args: unknown[]) => {
      seen.push(args[1]);
      return { tasks: [] };
    };
    await client.listProjectTasks("prj_1", "all", undefined, undefined, "none");
    await client.listProjectTasks("prj_1", "open");
    assert.deepEqual(seen, [
      "/api/enterprise/projects/agent/projects/prj_1/tasks?status=all&milestone=none",
      "/api/enterprise/projects/agent/projects/prj_1/tasks?status=open",
    ]);
  });

  it("get_project passes the milestones through and offers no milestone write tool", async () => {
    const milestones = [{ id: "ms_abc", name: "Beta", state: "in_progress", targets: [] }];
    const tools = makeTools({ getMyProject: async () => ({ ...PROJECT, milestones }) }) as Record<string, unknown>;
    const out = JSON.parse(await (tools.get_project as { execute: (p: unknown, c: unknown) => Promise<string> })
      .execute({ project_id: PROJECT.id }, {}));
    assert.deepEqual(out.milestones, milestones);
    assert.deepEqual(Object.keys(tools).filter((n) => n.includes("milestone")), []);
  });
});

describe("trinity-enterprise#1234 — the steward proposes the kickoff plan; a person approves it once", () => {
  const PLAN = {
    milestones: [{ key: "beta", name: "Beta live", targets: [{ agent: "scout", metric: "partners", target: 10, direction: "up" }] }],
    tasks: [
      { key: "recruit", title: "Recruit design partners", milestone: "beta" },
      { key: "onboard", title: "Onboard them", milestone: "beta", blocked_by: ["recruit"] },
    ],
  };

  it("propose_project_plan passes the plan and note through, without the project id", async () => {
    const calls: unknown[][] = [];
    const tools = makeTools({
      proposeProjectPlan: async (projectId: string, body: Record<string, unknown>) => {
        calls.push([projectId, body]);
        return { proposal_id: "ppr_9", state: "pending", waiting_on: "primary" };
      },
    } as Partial<TrinityClient>);
    const out = JSON.parse(await tools.propose_project_plan.execute({ project_id: PROJECT.id, plan: PLAN, note: "From the goal." }));
    assert.equal(out.success, true);
    assert.equal(out.waiting_on, "primary");
    assert.deepEqual(calls, [[PROJECT.id, { plan: PLAN, note: "From the goal." }]]);
  });

  it("the backend's refusals come back by name", async () => {
    for (const [status, code] of [
      [403, "not_the_steward"], [409, "proposal_pending"], [422, "blocker_cycle"],
      [422, "plan_too_many_tasks"], [422, "primary_cannot_apply"], [422, "plan_needs_goal"],
    ] as const) {
      const tools = makeTools({
        proposeProjectPlan: async () => { throw apiError(status, { code, message: "refused" }); },
      } as Partial<TrinityClient>);
      const out = JSON.parse(await tools.propose_project_plan.execute({ project_id: PROJECT.id, plan: PLAN }));
      assert.equal(out.success, false);
      assert.equal(out.code, code);
    }
  });

  it("bounds the plan as the backend does (12 milestones, 60 tasks)", () => {
    const shape = makeTools({} as Partial<TrinityClient>).propose_project_plan.parameters;
    const tasks = (n: number) => Array.from({ length: n }, (_, i) => ({ key: `t${i}`, title: `T${i}` }));
    const ms = (n: number) => Array.from({ length: n }, (_, i) => ({ key: `m${i}`, name: `M${i}` }));
    assert.equal(shape.safeParse({ project_id: PROJECT.id, plan: { tasks: tasks(60) } }).success, true);
    assert.equal(shape.safeParse({ project_id: PROJECT.id, plan: { tasks: tasks(61) } }).success, false);
    assert.equal(shape.safeParse({ project_id: PROJECT.id, plan: { milestones: ms(13) } }).success, false);
  });

  it("the steward-facing descriptions say the kickoff plan is proposed and approved", () => {
    const t = makeTools({} as Partial<TrinityClient>);
    const d = t.propose_project_plan.description;
    assert.ok(d.length <= 2048, `${d.length} chars`);
    assert.match(d, /Nothing in the plan exists on the project until/);
    assert.match(d, /last_proposal/);
    // ent#1322: create_project_task is listed to user keys, so it names no agent-only tool.
    assert.doesNotMatch(t.create_project_task.description, /propose_project_plan/);
    assert.match(t.create_project_task.description, /proposes the whole plan/);
  });
});
