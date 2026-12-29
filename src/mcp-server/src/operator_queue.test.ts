/**
 * Tests for #1101 — operator-queue agent-scope post-filter.
 *
 * Pins `filterQueueItemsForAgentScope` so a future edit can't silently widen
 * what an agent-scoped key sees in a broad `list_operator_queue` call (the
 * load-bearing gate: the backend filters to the KEY OWNER's accessible agents,
 * so the MCP layer is the only place agent_permissions are enforced).
 *
 * Runner: built-in `node:test`. No new devDependency. Run via:
 *   node --import tsx --test src/*.test.ts
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import {
  filterQueueItemsForAgentScope,
  createOperatorQueueTools,
} from "./tools/operator_queue.js";
import { ApiError, TrinityClient } from "./client.js";
import { SOMETHING_ELSE } from "./types.js";
import type { OperatorAskCreate } from "./types.js";

type Item = { id: string; agent_name: string };

const items: Item[] = [
  { id: "a", agent_name: "self" },
  { id: "b", agent_name: "friend" },
  { id: "c", agent_name: "stranger" },
  { id: "d", agent_name: "self" },
];

describe("#1101 filterQueueItemsForAgentScope", () => {
  it("keeps only items whose agent is in the allowed set (self + permitted)", () => {
    const out = filterQueueItemsForAgentScope(items, new Set(["self", "friend"]));
    assert.deepEqual(out.map((i) => i.id), ["a", "b", "d"]);
  });

  it("a self-only allowed set keeps just the caller's own items", () => {
    const out = filterQueueItemsForAgentScope(items, new Set(["self"]));
    assert.deepEqual(out.map((i) => i.id), ["a", "d"]);
  });

  it("drops every item whose agent is not permitted", () => {
    const out = filterQueueItemsForAgentScope(items, new Set(["nobody"]));
    assert.deepEqual(out, []);
  });

  it("an empty allowed set drops everything", () => {
    assert.deepEqual(filterQueueItemsForAgentScope(items, new Set<string>()), []);
  });

  it("an empty item list returns empty", () => {
    assert.deepEqual(filterQueueItemsForAgentScope([], new Set(["self"])), []);
  });

  it("is a pure filter — does not mutate the input array", () => {
    const snapshot = items.map((i) => ({ ...i }));
    filterQueueItemsForAgentScope(items, new Set(["self"]));
    assert.deepEqual(items, snapshot);
  });

  it("is order-preserving", () => {
    const out = filterQueueItemsForAgentScope(items, new Set(["self", "stranger"]));
    assert.deepEqual(out.map((i) => i.id), ["a", "c", "d"]);
  });
});

// ---------------------------------------------------------------------------
// #1104 — respond_to_operator_queue access gate + proxy behavior.
// Builds the tool with requireApiKey=false so getClient() returns our fake
// client directly. The crux being pinned: an agent-scoped key may NOT resolve
// a non-permitted agent's item, and on denial the write is never attempted.
// ---------------------------------------------------------------------------

function makeRespondTool(fake: Partial<TrinityClient>) {
  const tools = createOperatorQueueTools(fake as unknown as TrinityClient, false);
  return tools.respondToOperatorQueue;
}

const agentCtx = (agentName: string) => ({
  session: { scope: "agent", agentName } as any,
});

describe("#1104 respond_to_operator_queue", () => {
  it("denies an agent-scoped key resolving a non-permitted agent's item — and never writes", async () => {
    let responded = false;
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "stranger" }) as any,
      getPermittedAgents: async () => [],
      respondToOperatorQueueItem: async () => {
        responded = true;
        return {} as any;
      },
    });

    const out = JSON.parse(
      await tool.execute(
        { item_id: "x", response: "approve" },
        agentCtx("self"),
      ),
    );

    assert.equal(out.error, "Access denied");
    assert.equal(responded, false, "respond must not be called when access is denied");
  });

  it("allows an agent to resolve its own item and proxies the response", async () => {
    const calls: Array<{ id: string; body: any }> = [];
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "self" }) as any,
      getPermittedAgents: async () => [],
      respondToOperatorQueueItem: async (id: string, body: any) => {
        calls.push({ id, body });
        return { id, status: "responded", agent_name: "self" } as any;
      },
    });

    const out = JSON.parse(
      await tool.execute(
        { item_id: "item1", response: "approve", response_text: "ok" },
        agentCtx("self"),
      ),
    );

    assert.equal(out.status, "responded");
    assert.deepEqual(calls, [
      { id: "item1", body: { response: "approve", response_text: "ok" } },
    ]);
  });

  it("allows resolving a permitted (non-self) agent's item", async () => {
    let responded = false;
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "friend" }) as any,
      getPermittedAgents: async () => ["friend"],
      respondToOperatorQueueItem: async () => {
        responded = true;
        return { status: "responded" } as any;
      },
    });

    const out = JSON.parse(
      await tool.execute({ item_id: "y", response: "deny" }, agentCtx("self")),
    );

    assert.equal(out.status, "responded");
    assert.equal(responded, true);
  });

  it("surfaces a backend 400 (non-pending item) as a structured error, not a throw", async () => {
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "self" }) as any,
      getPermittedAgents: async () => [],
      respondToOperatorQueueItem: async () => {
        throw new Error("API error (400): Cannot respond to item with status 'responded'");
      },
    });

    const out = JSON.parse(
      await tool.execute({ item_id: "z", response: "approve" }, agentCtx("self")),
    );

    assert.match(out.error, /400/);
    assert.match(out.error, /Cannot respond/);
  });
});

describe("#3242 the reserved (something else) answer", () => {
  it("is the one literal the backend reserves", () => {
    assert.equal(SOMETHING_ELSE, "(something else)");
  });

  it("forwards the literal and the instruction unchanged — the backend decides", async () => {
    const calls: Array<{ id: string; body: unknown }> = [];
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "self" }) as any,
      getPermittedAgents: async () => [],
      respondToOperatorQueueItem: async (id: string, body: any) => {
        calls.push({ id, body });
        return { status: "responded" } as any;
      },
    });
    await tool.execute(
      { item_id: "q", response: SOMETHING_ELSE, response_text: "Use the blue bucket" },
      agentCtx("self"),
    );
    assert.deepEqual(calls, [
      { id: "q", body: { response: SOMETHING_ELSE, response_text: "Use the blue bucket" } },
    ]);
  });

  it("a named 422 surfaces its code beside the kept `error`", async () => {
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "self" }) as any,
      getPermittedAgents: async () => [],
      respondToOperatorQueueItem: async () => {
        throw new ApiError(422, JSON.stringify({ detail: {
          code: "instruction_required", message: "needs response_text" } }));
      },
    });
    const out = JSON.parse(
      await tool.execute({ item_id: "q", response: SOMETHING_ELSE }, agentCtx("self")),
    );
    assert.equal(typeof out.error, "string");
    assert.equal(out.status, 422);
    assert.equal(out.code, "instruction_required");
    assert.equal(out.message, "needs response_text");
    assert.equal(out.success, undefined);
  });

  it("the offered options ride along on a not-offered refusal", async () => {
    const tool = makeRespondTool({
      getOperatorQueueItem: async () => ({ agent_name: "self" }) as any,
      getPermittedAgents: async () => [],
      respondToOperatorQueueItem: async () => {
        throw new ApiError(422, JSON.stringify({ detail: {
          code: "response_not_an_offered_option", message: "no",
          offered_options: ["Approve", "Deny"] } }));
      },
    });
    const out = JSON.parse(
      await tool.execute({ item_id: "q", response: "approved" }, agentCtx("self")),
    );
    assert.deepEqual(out.offered_options, ["Approve", "Deny"]);
  });

  it("every agent-facing description names the literal", () => {
    const tools = createOperatorQueueTools({} as unknown as TrinityClient, false);
    for (const t of [tools.respondToOperatorQueue, tools.getMyAsk, tools.askOperator]) {
      assert.match(t.description, /\(something else\)/, t.name);
    }
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#611 — get_my_ask: an agent reads back its OWN ask by the
// request_id it chose. Self-acting: the identity comes from the key
// (`resolveActingAgent`), so there is no agent parameter to spoof.
// ---------------------------------------------------------------------------

function makeGetMyAsk(fake: Partial<TrinityClient>) {
  return createOperatorQueueTools(fake as unknown as TrinityClient, false).getMyAsk;
}

function recordingClient(result: unknown = { request_id: "r-1", disposition: "cancelled" }) {
  const calls: Array<[string, string]> = [];
  const fake = {
    getMyAsk: async (agentName: string, requestId: string) => {
      calls.push([agentName, requestId]);
      return result;
    },
  } as Partial<TrinityClient>;
  return { fake, calls };
}

describe("trinity-enterprise#611 get_my_ask", () => {
  it("reads the calling agent's own ask — the agent comes from the key", async () => {
    const { fake, calls } = recordingClient();
    const out = JSON.parse(await makeGetMyAsk(fake).execute({ request_id: "r-1" }, agentCtx("self")));
    assert.deepEqual(calls, [["self", "r-1"]]);
    assert.equal(out.disposition, "cancelled");
  });

  it("declares no agent-target parameter beyond the act-as agent_name (ent#1024)", () => {
    const tool = makeGetMyAsk(recordingClient().fake);
    assert.deepEqual(Object.keys((tool.parameters as any).shape).sort(), ["agent_name", "request_id"]);
  });

  it("the system key reads as the agent it was minted for", async () => {
    const { fake, calls } = recordingClient();
    await makeGetMyAsk(fake).execute(
      { request_id: "r-1" },
      { session: { scope: "system", agentName: "trinity-system" } as any },
    );
    assert.deepEqual(calls, [["trinity-system", "r-1"]]);
  });

  for (const session of [
    { scope: "user" },
    { scope: "connector", agentName: "self" },
    { scope: "system" },
  ]) {
    it(`a ${session.scope}-scoped key${"agentName" in session ? " naming an agent" : ""} is refused before any backend call`, async () => {
      const { fake, calls } = recordingClient();
      const out = JSON.parse(await makeGetMyAsk(fake).execute({ request_id: "r-1" }, { session: session as any }));
      assert.equal(out.success, false);
      assert.match(out.error, /agent identity/);
      assert.deepEqual(calls, []);
    });
  }

  it("a backend refusal or a missing ask comes back as a structured error, not a throw", async () => {
    const fake = {
      getMyAsk: async () => {
        throw new Error("API error (404): Ask not found");
      },
    } as Partial<TrinityClient>;
    const out = JSON.parse(await makeGetMyAsk(fake).execute({ request_id: "nope" }, agentCtx("self")));
    assert.match(out.error, /Ask not found/);
  });

  it("the description teaches the rider and the readback's reach", () => {
    const { description } = makeGetMyAsk(recordingClient().fake);
    assert.match(description, /request_id/);
    assert.match(description, /do not re-ask the same action without new information/);
    assert.match(description, /disposition/);
  });
});

describe("trinity-enterprise#611 respond_to_operator_queue is person-only", () => {
  it("the description says an agent's key cannot end an ask", () => {
    const tool = createOperatorQueueTools({} as unknown as TrinityClient, false).respondToOperatorQueue;
    assert.match(tool.description, /user-scoped/);
    // abilityai/trinity-enterprise#719: those keys are not shown the tool either.
    assert.match(tool.description, /Agent-scoped and system-scoped keys can never call it, so their sessions are not shown it/);
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#611 — ask_operator: an agent raises an ask as ITSELF.
// Self-acting like get_my_ask: the agent comes from the key, there is no agent
// parameter, and a backend refusal comes back as its named code, never a throw.
// ---------------------------------------------------------------------------

function makeAskOperator(fake: Partial<TrinityClient>) {
  return createOperatorQueueTools(fake as unknown as TrinityClient, false).askOperator;
}

function raisingClient(result: unknown = { status: "created", request_id: "deploy-1", to_role: "primary" }) {
  const calls: Array<[string, OperatorAskCreate]> = [];
  const fake = {
    raiseAsk: async (agentName: string, body: OperatorAskCreate) => {
      calls.push([agentName, body]);
      return result;
    },
  } as Partial<TrinityClient>;
  return { fake, calls };
}

const ASK = {
  request_id: "deploy-1",
  title: "Deploy the release?",
  type: "approval",
  options: ["approve", "reject"],
  proposal: { release: "v2" },
};

describe("trinity-enterprise#611 ask_operator", () => {
  it("raises the ask as the calling agent — the agent comes from the key", async () => {
    const { fake, calls } = raisingClient();
    const out = JSON.parse(await makeAskOperator(fake).execute(ASK as any, agentCtx("self")));
    assert.deepEqual(calls, [["self", ASK]]);
    assert.equal(out.status, "created");
  });

  it("forwards only the declared fields, whatever else the arguments carry", async () => {
    const { fake, calls } = raisingClient();
    // agent_name naming itself is harmless and never travels in the body (ent#1024).
    const stray = { ...ASK, agent_name: "self", channel: "file", raised_by: "gate" };
    await makeAskOperator(fake).execute(stray as any, agentCtx("self"));
    assert.deepEqual(calls, [["self", ASK]]);
  });

  it("an agent key naming a sibling is refused, and nothing is raised (ent#1024)", async () => {
    const { fake, calls } = raisingClient();
    const out = JSON.parse(await makeAskOperator(fake).execute({ ...ASK, agent_name: "sibling" } as any, agentCtx("self")));
    assert.equal(out.success, false);
    assert.match(out.error, /acts only as 'self'/);
    assert.deepEqual(calls, []);
  });

  it("declares no agent-target parameter beyond the act-as agent_name (ent#1024)", () => {
    const tool = makeAskOperator(raisingClient().fake);
    const keys = Object.keys((tool.parameters as any).shape);
    assert.ok(!keys.some((k) => /agent/.test(k) && k !== "agent_name"), `unexpected agent-shaped parameter: ${keys}`);
    assert.deepEqual(keys.sort(), [
      "agent_name", "context", "expires_at", "options", "priority", "proposal", "question",
      "replaces", "request_id", "supersedes_expired", "title", "to", "type",
    ]);
  });

  it("the system key raises as the agent it was minted for", async () => {
    const { fake, calls } = raisingClient();
    await makeAskOperator(fake).execute(
      ASK as any,
      { session: { scope: "system", agentName: "trinity-system" } as any },
    );
    assert.deepEqual(calls.map((c) => c[0]), ["trinity-system"]);
  });

  for (const session of [
    { scope: "user" },
    { scope: "connector", agentName: "self" },
    { scope: "system" },
  ]) {
    it(`a ${session.scope}-scoped key${"agentName" in session ? " naming an agent" : ""} is refused before any backend call`, async () => {
      const { fake, calls } = raisingClient();
      const out = JSON.parse(await makeAskOperator(fake).execute(ASK as any, { session: session as any }));
      assert.equal(out.success, false);
      assert.match(out.error, /agent identity/);
      assert.deepEqual(calls, []);
    });
  }

  for (const [status, detail] of [
    [422, { code: "reask_requires_link", message: "Link the expired ask.", expired_request_id: "deploy-0" }],
    [429, { code: "queue_full", message: "Too many open asks." }],
  ] as const) {
    it(`a ${status} refusal comes back as its named code and extras, not a throw`, async () => {
      const fake = {
        raiseAsk: async () => {
          throw new ApiError(status, JSON.stringify({ detail }));
        },
      } as Partial<TrinityClient>;
      const out = JSON.parse(await makeAskOperator(fake).execute(ASK as any, agentCtx("self")));
      assert.deepEqual(out, { success: false, status, ...detail });
    });
  }

  it("a validation refusal without a code, or a non-API failure, still comes back structured", async () => {
    const unnamed = {
      raiseAsk: async () => {
        throw new ApiError(422, JSON.stringify({ detail: [{ loc: ["body", "title"], msg: "Field required" }] }));
      },
    } as Partial<TrinityClient>;
    const a = JSON.parse(await makeAskOperator(unnamed).execute(ASK as any, agentCtx("self")));
    assert.equal(a.success, false);
    assert.equal(a.status, 422);
    assert.equal(a.code, "invalid_ask");
    assert.match(a.message, /Field required/);

    const down = { raiseAsk: async () => { throw new Error("socket hang up"); } } as Partial<TrinityClient>;
    const b = JSON.parse(await makeAskOperator(down).execute(ASK as any, agentCtx("self")));
    assert.deepEqual(b, { success: false, error: "socket hang up" });
  });

  it("the description teaches idempotency, the re-ask link and how to learn the outcome", () => {
    const tool = makeAskOperator(raisingClient().fake);
    assert.match(tool.description, /request_id/);
    assert.match(tool.description, /replayed/);
    assert.match(tool.description, /supersedes_expired/);
    assert.match(tool.description, /get_my_ask/);
    assert.match(tool.description, /wakes_on_ending/);
    assert.doesNotMatch(tool.description, /mcp__trinity__/);
  });
});

// ent#661 v3 — the raising turn rides the ask, from the platform header only.
describe("ent#661 ask_operator forwards the turn id", () => {
  it("passes the request's X-Trinity-Execution-Id, never a parameter", async () => {
    const turns: unknown[] = [];
    const fake = {
      raiseAsk: async (_agent: string, _body: OperatorAskCreate, turn?: string) => {
        turns.push(turn);
        return { status: "created" };
      },
    } as Partial<TrinityClient>;
    const ctx = agentCtx("self") as unknown as { session: Record<string, unknown> };
    await makeAskOperator(fake).execute(ASK as any, { session: { ...ctx.session, executionId: "exec-9" } } as any);
    await makeAskOperator(fake).execute({ ...ASK, request_id: "deploy-2" } as any, agentCtx("self"));
    assert.deepEqual(turns, ["exec-9", undefined]);
  });
});

// ---------------------------------------------------------------------------
// #3243 — atomic asks: the authoring rules ride in the tool's own contract,
// and a cap refusal reaches the agent with its code and limit.
// ---------------------------------------------------------------------------

describe("#3243 atomic asks", () => {
  const tools = createOperatorQueueTools({} as unknown as TrinityClient, false);

  it("the ask_operator description carries the five rules and every cap code", () => {
    const d = tools.askOperator.description;
    for (const phrase of [
      "One decision per ask",
      "by default at most 120 (title_too_long)",
      "Options name the choice only",
      "by default at most 5 options, each at most 60 characters",
      "a refusal names the limit in force",
      "Context is for people",
      "too_many_options",
      "option_too_long",
      "invalid_options",
      "lookalike",
      "Fire and park",
    ]) {
      assert.ok(d.includes(phrase), phrase);
    }
  });

  it("the ask_operator description leaves headroom under Claude Code's 2,048 cap", () => {
    // #3234: the client cuts the tail past 2,048. Kept at or under 1,800 so the
    // next rule fits; field detail belongs in the parameter descriptions.
    const d = tools.askOperator.description;
    assert.ok(d.length <= 1800, `ask_operator description is ${d.length} characters`);
    for (const t of [tools.getMyAsk, tools.respondToOperatorQueue]) {
      assert.ok(t.description.length <= 2048, `${t.name} description is ${t.description.length} characters`);
    }
  });

  it("a cap refusal comes back with its code and limit, never as a throw", async () => {
    const fake = {
      raiseAsk: async () => {
        throw new ApiError(422, JSON.stringify({ detail: {
          code: "option_too_long", message: "An option is too long.", limit: 60, index: 0, length: 77,
        } }));
      },
    } as Partial<TrinityClient>;
    const out = JSON.parse(await createOperatorQueueTools(fake as unknown as TrinityClient, false)
      .askOperator.execute({ request_id: "r", title: "t", type: "approval", options: ["x"] } as any,
        agentCtx("self")));
    assert.equal(out.success, false);
    assert.equal(out.code, "option_too_long");
    assert.equal(out.limit, 60);
  });
});

// ---------------------------------------------------------------------------
// #3247 — replace a pending ask instead of re-asking it.
// ---------------------------------------------------------------------------

describe("#3247 ask_operator replaces", () => {
  const tools = createOperatorQueueTools({} as unknown as TrinityClient, false);

  it("forwards replaces to the backend as a declared field", async () => {
    const { fake, calls } = raisingClient();
    const body = { ...ASK, request_id: "deploy-2", replaces: "deploy-1" };
    await makeAskOperator(fake).execute(body as any, agentCtx("self"));
    assert.deepEqual(calls, [["self", body]]);
  });

  for (const [status, detail] of [
    [409, { code: "replaces_ended", message: "It was answered.", replaces: "deploy-1",
            ask_status: "responded", disposition: "answered", disposed_at: "2026-10-05T10:00:00Z" }],
    [409, { code: "already_pending", message: "You already asked this.", request_id: "deploy-1" }],
    [422, { code: "invalid_replaces", message: "replaces must name one of your own pending asks." }],
  ] as const) {
    it(`a ${detail.code} refusal reaches the agent with its extras`, async () => {
      const fake = {
        raiseAsk: async () => { throw new ApiError(status, JSON.stringify({ detail })); },
      } as Partial<TrinityClient>;
      const out = JSON.parse(await makeAskOperator(fake).execute(ASK as any, agentCtx("self")));
      assert.deepEqual(out, { success: false, status, ...detail });
    });
  }

  it("the description carries the rule; the parameter carries the codes", () => {
    const d = tools.askOperator.description;
    assert.ok(d.includes("Never re-ask what is still pending"));
    assert.ok(d.includes("set replaces"));
    // The rule sits right after idempotency, before the long atomic-ask rules.
    assert.ok(d.indexOf("set replaces") < d.indexOf("Write atomic asks"));
    const param = (tools.askOperator.parameters as any).shape.replaces.description as string;
    for (const code of ["replaces_ended", "invalid_replaces", "already_pending", "replaced_by", "supersedes_expired"]) {
      assert.ok(param.includes(code), code);
    }
  });

  it("get_my_ask names who replaced an ask and the link both ways", () => {
    const d = tools.getMyAsk.description;
    assert.ok(d.includes("replaced_by"));
    assert.ok(d.includes("person | timeout | platform | agent"));
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#1367 — a re-raised alert keeps its age: the two queue reads
// name the fields a machine key now gets, and the replaces parameter tells the
// agent what replacing its own pending alert means.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#1367 a re-raised alert's history", () => {
  const tools = createOperatorQueueTools({} as unknown as TrinityClient, false);

  it("both queue reads name first_raised_at and raise_count, inside the client's cap", () => {
    for (const t of [tools.listOperatorQueue, tools.getOperatorQueueItem]) {
      assert.ok(t.description.includes("first_raised_at"), t.name);
      assert.ok(t.description.includes("raise_count"), t.name);
      assert.ok(t.description.length <= 2048, `${t.name} description is ${t.description.length} characters`);
    }
  });

  it("names approval_run where a key reads or answers an ask, and where an agent raises one (trinity-enterprise#1437)", () => {
    // A person's key answers with no card: the tool text IS the card there.
    for (const t of [tools.listOperatorQueue, tools.getOperatorQueueItem, tools.respondToOperatorQueue]) {
      assert.ok(t.description.includes("approval_run"), t.name);
      // The list says it in short, held to 1800 (ent#815): "as the answerer's own turn".
      if (t !== tools.listOperatorQueue) assert.ok(t.description.includes("owner-level access"), t.name);
      assert.ok(t.description.length <= 2048, `${t.name} description is ${t.description.length} characters`);
    }
    // The agent learns it from its receipt; the tool description stays at its cap.
    const requestId = (tools.askOperator.parameters as any).shape.request_id.description as string;
    for (const word of ["approval_run", "approver", "limited", "approval_run_reason", "FIRST option",
      "Workspace chat or the web Chat tab"]) {
      assert.ok(requestId.includes(word), word);
    }
    assert.ok(tools.askOperator.description.length <= 1800);
  });

  it("says a seated primary's or approver's yes runs the proposal too, as their own turn (abilityai/trinity-enterprise#1675)", () => {
    const requestId = (tools.askOperator.parameters as any).shape.request_id.description as string;
    for (const phrase of ["your owner, an admin, or the primary or approver it went to",
      "in a new turn of theirs that can run commands", "answerer_without_access",
      "does not run on the primary's or approver's yes", "requested as that skill"]) {
      assert.ok(requestId.includes(phrase), phrase);
    }
    // A seated person's key answers with no card: the tool text IS the card there.
    for (const t of [tools.getOperatorQueueItem, tools.respondToOperatorQueue]) {
      assert.ok(t.description.includes("the primary or approver"), t.name);
      assert.ok(t.description.length <= 2048, `${t.name} description is ${t.description.length} characters`);
    }
    // The list's text is held to 1800 (ent#815): it points at the item, in short.
    assert.ok(tools.listOperatorQueue.description.includes("as the answerer's own turn"));
    assert.ok(tools.askOperator.description.length <= 1800);
  });

  it("says what not_approvable is where a person reads or answers a queue row (trinity-enterprise#1749)", () => {
    // A person's key reads the row with no card: the tool text IS the card there.
    for (const t of [tools.listOperatorQueue, tools.getOperatorQueueItem, tools.respondToOperatorQueue]) {
      assert.ok(t.description.includes("not_approvable"), t.name);
      assert.ok(t.description.includes("you may not give"), t.name);
      assert.ok(t.description.length <= 2048, `${t.name} description is ${t.description.length} characters`);
    }
    // The reads name its shape; an agent key's read never carries it.
    for (const t of [tools.listOperatorQueue, tools.getOperatorQueueItem]) {
      assert.ok(t.description.includes("{text, options}"), t.name);
    }
    assert.ok(tools.getOperatorQueueItem.description.includes("never on an agent key's read"));
  });

  it("the replaces parameter says a repeated alert keeps its age and stays quiet", () => {
    const param = (tools.askOperator.parameters as any).shape.replaces.description as string;
    assert.ok(param.includes("first raised"));
    assert.ok(param.includes("unless you raise its priority"));
    // a replace is trusted as the same condition, so the text must say what a
    // different one is: a new alert, never a replace
    assert.ok(param.includes("a different condition is a new alert, raised without replaces"));
    // the rule lives in the parameter: the tool description is at its cap
    assert.ok(tools.askOperator.description.length <= 1800);
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#901 — withdraw_ask: an agent ends one of its OWN pending
// asks with a reason and no successor. Self-acting like get_my_ask: the agent
// comes from the key, only {reason} travels, and a refusal comes back as its
// named code, never a throw.
// ---------------------------------------------------------------------------

function withdrawingClient(result: unknown = { status: "withdrawn", request_id: "deploy-1", agent_ending: "withdrawn" }) {
  const calls: Array<[string, string, { reason: string }]> = [];
  const fake = {
    withdrawAsk: async (agentName: string, requestId: string, body: { reason: string }) => {
      calls.push([agentName, requestId, body]);
      return result;
    },
  } as Partial<TrinityClient>;
  return { fake, calls };
}

function makeWithdrawAsk(fake: Partial<TrinityClient>) {
  return createOperatorQueueTools(fake as unknown as TrinityClient, false).withdrawAsk;
}

describe("trinity-enterprise#901 withdraw_ask", () => {
  it("ends the calling agent's own ask — the agent comes from the key", async () => {
    const { fake, calls } = withdrawingClient();
    const out = JSON.parse(await makeWithdrawAsk(fake).execute(
      { request_id: "deploy-1", reason: "The build fixed itself." }, agentCtx("self")));
    assert.deepEqual(calls, [["self", "deploy-1", { reason: "The build fixed itself." }]]);
    assert.equal(out.status, "withdrawn");
  });

  it("forwards only {reason} in the body, whatever else the arguments carry", async () => {
    const { fake, calls } = withdrawingClient();
    const stray = {
      request_id: "deploy-1", reason: "moot", agent_name: "self",
      replaced_by: "x", disposed_by: "person", status: "answered",
    };
    await makeWithdrawAsk(fake).execute(stray as any, agentCtx("self"));
    assert.deepEqual(calls, [["self", "deploy-1", { reason: "moot" }]]);
  });

  it("declares request_id, reason and the act-as agent_name only (ent#1024)", () => {
    const tool = makeWithdrawAsk(withdrawingClient().fake);
    assert.deepEqual(Object.keys((tool.parameters as any).shape).sort(), ["agent_name", "reason", "request_id"]);
  });

  it("sends the withdrawing turn to the backend, and no header without one (trinity-enterprise#1632)", async () => {
    const sent: Array<Record<string, string>> = [];
    const realFetch = globalThis.fetch;
    globalThis.fetch = (async (_url: unknown, init?: RequestInit) => {
      sent.push(Object.fromEntries(new Headers(init?.headers).entries()));
      return new Response(JSON.stringify({ status: "withdrawn" }), {
        status: 200, headers: { "Content-Type": "application/json" } });
    }) as typeof fetch;
    try {
      const tool = createOperatorQueueTools(new TrinityClient("http://backend", "key"), false).withdrawAsk;
      const ctx = agentCtx("self");
      await tool.execute({ request_id: "r-1", reason: "moot" },
        { session: { ...ctx.session, executionId: "exec-9" } as any });
      await tool.execute({ request_id: "r-1", reason: "moot" }, ctx);
    } finally {
      globalThis.fetch = realFetch;
    }
    assert.deepEqual(sent.map((h) => h["x-trinity-execution-id"]), ["exec-9", undefined]);
  });

  it("the system key withdraws as the agent it was minted for", async () => {
    const { fake, calls } = withdrawingClient();
    await makeWithdrawAsk(fake).execute(
      { request_id: "r-1", reason: "moot" },
      { session: { scope: "system", agentName: "trinity-system" } as any },
    );
    assert.deepEqual(calls.map((c) => c[0]), ["trinity-system"]);
  });

  for (const session of [
    { scope: "user" },
    { scope: "connector", agentName: "self" },
    { scope: "system" },
  ]) {
    it(`a ${session.scope}-scoped key${"agentName" in session ? " naming an agent" : ""} is refused before any backend call`, async () => {
      const { fake, calls } = withdrawingClient();
      const out = JSON.parse(await makeWithdrawAsk(fake).execute(
        { request_id: "r-1", reason: "moot" }, { session: session as any }));
      assert.equal(out.success, false);
      assert.match(out.error, /agent identity/);
      assert.deepEqual(calls, []);
    });
  }

  for (const [status, detail] of [
    [404, { code: "ask_not_found", message: "Ask not found." }],
    [409, { code: "ask_ended", message: "It was answered.", request_id: "deploy-1",
            ask_status: "responded", disposition: "answered", disposed_by: "person",
            disposed_at: "2026-10-14T10:00:00Z", replaced_by: null }],
    [422, { code: "invalid_reason", message: "Give a one-line reason.", limit: 500 }],
  ] as const) {
    it(`a ${detail.code} refusal reaches the agent with its extras, not a throw`, async () => {
      const fake = {
        withdrawAsk: async () => { throw new ApiError(status, JSON.stringify({ detail })); },
      } as Partial<TrinityClient>;
      const out = JSON.parse(await makeWithdrawAsk(fake).execute(
        { request_id: "deploy-1", reason: "moot" }, agentCtx("self")));
      assert.deepEqual(out, { success: false, status, ...detail });
    });
  }

  it("the description teaches the refusals, the replay and where the answer is", () => {
    const d = makeWithdrawAsk(withdrawingClient().fake).description;
    for (const phrase of ["ask_ended", "get_my_ask", "replayed", "ask_not_found", "invalid_reason", "replaces"]) {
      assert.ok(d.includes(phrase), phrase);
    }
    assert.ok(d.length <= 2048, `withdraw_ask description is ${d.length} characters`);
  });

  it("ask_operator, get_my_ask and respond_to_operator_queue name the withdraw", () => {
    const tools = createOperatorQueueTools({} as unknown as TrinityClient, false);
    const ask = tools.askOperator.description;
    assert.ok(ask.includes("if nothing is needed any more, withdraw_ask"));
    assert.ok(ask.length <= 1800, `ask_operator description is ${ask.length} characters`);
    assert.ok(tools.getMyAsk.description.includes("withdraw_ask"));
    assert.ok(tools.getMyAsk.description.includes("agent_ending"));
    assert.ok(tools.respondToOperatorQueue.description.includes("withdraw_ask"));
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#1007 — ask_operator may address a canon role by id:
// `to: role:<id>`. The schema admits the four kinds or a well-formed role id
// (the backend's ROLE_ID_RE, `role:` prefix lower-case); the parameter's
// description teaches the three named refusals a role id can earn; the tool
// description keeps its headroom and the declared field set is unchanged.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#1007 ask_operator to a canon role", () => {
  const tool = makeAskOperator(raisingClient().fake);
  const schema = tool.parameters as any;

  for (const to of ["role:a", "role:head-of-sales", "role:Head_Of.Sales-1", "role:" + "x".repeat(64),
                    "primary", "approver", "viewer", "operator"]) {
    it(`accepts to=${JSON.stringify(to)}`, () => {
      assert.equal(schema.safeParse({ ...ASK, to }).success, true);
    });
  }

  for (const to of ["role:", "role:-x", "Role:x", "role:x\n", "role:" + "x".repeat(65), "role:x y", "boss", ""]) {
    it(`rejects to=${JSON.stringify(to)}`, () => {
      assert.equal(schema.safeParse({ ...ASK, to }).success, false);
    });
  }

  it("forwards the role id to the backend unchanged — the backend canonicalises and resolves", async () => {
    const { fake, calls } = raisingClient({ status: "created", request_id: "deploy-1", to_role: "role:head-of-sales" });
    const body: OperatorAskCreate = { ...(ASK as any), to: "role:Head-of-sales" };
    const out = JSON.parse(await makeAskOperator(fake).execute(body, agentCtx("self")));
    assert.deepEqual(calls, [["self", body]]);
    assert.equal(out.to_role, "role:head-of-sales");
  });

  for (const [status, detail] of [
    [422, { code: "role_unavailable", message: "Canon roles cannot be addressed here.", role: "role:head-of-sales" }],
    [503, { code: "role_unavailable", message: "Try again in a few minutes.", role: "primary" }],
    [422, { code: "role_unassigned", message: "Nobody fills Head of sales.", role: "role:head-of-sales" }],
    [422, { code: "role_cannot_open_agent", message: "They cannot open self.", role: "role:head-of-sales" }],
  ] as const) {
    it(`a ${status} ${detail.code} refusal reaches the agent with the role, never a person`, async () => {
      const fake = {
        raiseAsk: async () => { throw new ApiError(status, JSON.stringify({ detail })); },
      } as Partial<TrinityClient>;
      const out = JSON.parse(await makeAskOperator(fake).execute({ ...ASK, to: "role:head-of-sales" } as any, agentCtx("self")));
      assert.deepEqual(out, { success: false, status, ...detail });
    });
  }

  it("the `to` parameter teaches the role-id form, its three refusals and whose roster answers", () => {
    const d = schema.shape.to.description as string;
    assert.ok(d.includes("role:<id>"), d);
    for (const code of ["role_unavailable", "role_unassigned", "role_cannot_open_agent"]) {
      assert.ok(d.includes(code), code);
    }
    assert.match(d, /your own roster/);
    // An agent may hold the seat: what is missing is a person.
    assert.ok(d.includes("role_unassigned (no person fills the role"), d);
    assert.ok(!d.includes("nobody is seated"), d);
  });

  it("the tool description keeps its headroom and the field set is unchanged", () => {
    assert.ok(tool.description.length <= 1800, `ask_operator description is ${tool.description.length} characters`);
    // trinity-enterprise#1024: `agent_name` is the admin act-as parameter.
    assert.deepEqual(Object.keys(schema.shape).sort(), [
      "agent_name", "context", "expires_at", "options", "priority", "proposal", "question",
      "replaces", "request_id", "supersedes_expired", "title", "to", "type",
    ]);
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#1134 — ask_operator may address the turn's project:
// `to: "project"`. The backend resolves who that reaches (the project's
// steward, else its creator) from the platform's turn; the schema admits the
// word, the parameter teaches the three named refusals, the tool description
// keeps its headroom.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#1134 ask_operator to the project", () => {
  const tool = makeAskOperator(raisingClient().fake);
  const schema = tool.parameters as any;

  it('accepts to="project"', () => {
    assert.equal(schema.safeParse({ ...ASK, to: "project" }).success, true);
  });

  for (const to of ["Project", "projects", "project:x", "role:project "]) {
    it(`rejects to=${JSON.stringify(to)}`, () => {
      assert.equal(schema.safeParse({ ...ASK, to }).success, false);
    });
  }

  it("forwards the word to the backend unchanged — the backend resolves the person", async () => {
    const { fake, calls } = raisingClient({ status: "created", request_id: "deploy-1", to_role: "project" });
    const body: OperatorAskCreate = { ...(ASK as any), to: "project" };
    const out = JSON.parse(await makeAskOperator(fake).execute(body, agentCtx("self")));
    assert.deepEqual(calls, [["self", body]]);
    assert.equal(out.to_role, "project");
  });

  for (const code of ["project_unavailable", "not_in_project_turn", "project_unreachable"]) {
    it(`a ${code} refusal reaches the agent by name, never a person`, async () => {
      const detail = { code, message: "Address primary or operator instead.", role: "project" };
      const fake = {
        raiseAsk: async () => { throw new ApiError(422, JSON.stringify({ detail })); },
      } as Partial<TrinityClient>;
      const out = JSON.parse(await makeAskOperator(fake).execute({ ...ASK, to: "project" } as any, agentCtx("self")));
      assert.deepEqual(out, { success: false, status: 422, ...detail });
    });
  }

  it("the `to` parameter teaches the project target and its three refusals", () => {
    const d = schema.shape.to.description as string;
    assert.match(d, /Or project\b/);
    assert.match(d, /steward, else its creator/);
    for (const code of ["project_unavailable", "not_in_project_turn", "project_unreachable"]) {
      assert.ok(d.includes(code), code);
    }
  });

  it("the tool description keeps its headroom", () => {
    assert.ok(tool.description.length <= 1800, `ask_operator description is ${tool.description.length} characters`);
  });
});

// ---------------------------------------------------------------------------
// trinity-enterprise#1066 — ask_for_credential: an agent asks the person of the
// conversation for a secret BY NAME. The ask is a `credential` ask addressed to
// primary; the value is typed into the masked field in the person's Workspace
// and never travels through this tool, its arguments or its receipt.
// ---------------------------------------------------------------------------

describe("trinity-enterprise#1066 ask_for_credential", () => {
  const makeTool = (fake: Partial<TrinityClient>) =>
    (createOperatorQueueTools(fake as unknown as TrinityClient, false) as any).askForCredential;

  it("raises a credential ask by name, as the calling agent, addressed to the person", async () => {
    const { fake, calls } = raisingClient({ status: "created", request_id: "x" });
    const out = JSON.parse(await makeTool(fake).execute(
      { name: "OP_SERVICE_ACCOUNT_TOKEN", why: "To open your vault.", request_id: "cred-1" },
      agentCtx("self"),
    ));
    assert.equal(out.status, "created");
    assert.deepEqual(calls, [["self", {
      request_id: "cred-1",
      type: "credential",
      title: "Needs OP_SERVICE_ACCOUNT_TOKEN",
      question: "To open your vault.",
      context: { credential_name: "OP_SERVICE_ACCOUNT_TOKEN" },
      to: "primary",
    }]]);
  });

  it("without a request_id, a retry in the same turn is the same ask; another turn is a new one", async () => {
    const { fake, calls } = raisingClient();
    const tool = makeTool(fake);
    const inTurn = (id: string) => ({ session: { scope: "agent", agentName: "self", executionId: id } as any });
    await tool.execute({ name: "API_KEY", why: "w" }, inTurn("exec-1"));
    await tool.execute({ name: "API_KEY", why: "w" }, inTurn("exec-1"));
    await tool.execute({ name: "API_KEY", why: "w" }, inTurn("exec-2"));
    const ids = calls.map((c) => c[1].request_id);
    assert.equal(ids[0], ids[1]);
    assert.notEqual(ids[0], ids[2]);
    for (const id of ids) assert.match(id, /^[A-Za-z0-9._:-]{1,256}$/);
  });

  it("forwards the turn id so the ask reaches the person of the conversation", async () => {
    const turns: unknown[] = [];
    const fake = {
      raiseAsk: async (_a: string, _b: OperatorAskCreate, turn?: string) => { turns.push(turn); return {}; },
    } as Partial<TrinityClient>;
    await makeTool(fake).execute(
      { name: "API_KEY", why: "w" },
      { session: { scope: "agent", agentName: "self", executionId: "exec-9" } as any },
    );
    assert.deepEqual(turns, ["exec-9"]);
  });

  it("declares name, why, request_id, expires_at and destination only — no value, no agent, no options", () => {
    const keys = Object.keys(makeTool(raisingClient().fake).parameters.shape).sort();
    assert.deepEqual(keys, ["destination", "expires_at", "name", "request_id", "why"]);
  });

  // trinity-enterprise#1109 — a destination: the value lands on another
  // instance, in the agent it is for, under the key the asking agent holds
  // for it (named, never carried).
  it("a destination travels as context.credential_destination with its three declared fields only", async () => {
    const { fake, calls } = raisingClient({ status: "created", request_id: "cred-d" });
    await makeTool(fake).execute(
      {
        name: "TELEGRAM_BOT_TOKEN", why: "For the digest.", request_id: "cred-d",
        destination: { instance_url: "https://member.example.com", agent_name: "lopez-digest", key_env: "MEMBER_KEY", key: "trinity_mcp_leak" },
      } as any,
      agentCtx("self"),
    );
    assert.deepEqual(calls[0][1].context, {
      credential_name: "TELEGRAM_BOT_TOKEN",
      credential_destination: { instance_url: "https://member.example.com", agent_name: "lopez-digest", key_env: "MEMBER_KEY" },
    });
    assert.doesNotMatch(JSON.stringify(calls), /trinity_mcp_leak/);
  });

  it("without a destination the context carries the name only, as before", async () => {
    const { fake, calls } = raisingClient();
    await makeTool(fake).execute({ name: "API_KEY", why: "w" }, agentCtx("self"));
    assert.deepEqual(calls[0][1].context, { credential_name: "API_KEY" });
  });

  it("the destination refusals come back named", async () => {
    const detail = { code: "destination_url_invalid", message: "bad url", reason: "endpoint_not_https" };
    const fake = { raiseAsk: async () => { throw new ApiError(422, JSON.stringify({ detail })); } } as Partial<TrinityClient>;
    const out = JSON.parse(await makeTool(fake).execute(
      { name: "API_KEY", why: "w", destination: { instance_url: "http://x", agent_name: "a", key_env: "K" } },
      agentCtx("self"),
    ));
    assert.deepEqual(out, { success: false, status: 422, ...detail });
  });

  it("stray arguments never travel — a value smuggled in is dropped", async () => {
    const { fake, calls } = raisingClient();
    await makeTool(fake).execute(
      { name: "API_KEY", why: "w", request_id: "r", value: "sk-secret", agent_name: "sibling", options: ["a"] } as any,
      agentCtx("self"),
    );
    const sent = JSON.stringify(calls);
    assert.doesNotMatch(sent, /sk-secret|sibling|options/);
  });

  it("a non-agent key is refused before any backend call", async () => {
    const { fake, calls } = raisingClient();
    const out = JSON.parse(await makeTool(fake).execute({ name: "API_KEY", why: "w" }, { session: { scope: "user" } as any }));
    assert.equal(out.success, false);
    assert.deepEqual(calls, []);
  });

  for (const detail of [
    { code: "no_person", message: "A credential ask must reach exactly one person." },
    { code: "role_cannot_open_agent", message: "Nobody would see this ask.", role: "primary" },
    { code: "invalid_credential_name", message: "bad name", reason: "reserved" },
  ]) {
    it(`a ${detail.code} refusal comes back named, not as a throw`, async () => {
      const fake = { raiseAsk: async () => { throw new ApiError(422, JSON.stringify({ detail })); } } as Partial<TrinityClient>;
      const out = JSON.parse(await makeTool(fake).execute({ name: "API_KEY", why: "w" }, agentCtx("self")));
      assert.deepEqual(out, { success: false, status: 422, ...detail });
    });
  }

  // trinity-enterprise#1158 — destination.instance: the registered instance by
  // name; the platform delivers under the key stored for it.
  const destinationSchema = () => (makeTool(raisingClient().fake).parameters as any).shape.destination;

  for (const [label, dest] of [
    ["instance shape", { instance: "instance-x", agent_name: "digest" }],
    ["key_env shape", { instance_url: "https://remote.example.com", agent_name: "digest", key_env: "REMOTE_KEY" }],
  ] as const) {
    it(`the destination schema accepts the ${label}`, () => {
      assert.equal(destinationSchema().safeParse(dest).success, true);
    });
  }

  for (const [label, dest] of [
    ["both shapes", { instance: "instance-x", instance_url: "https://remote.example.com", agent_name: "digest", key_env: "K" }],
    ["instance with key_env", { instance: "instance-x", agent_name: "digest", key_env: "K" }],
    ["instance with instance_url", { instance: "instance-x", instance_url: "https://remote.example.com", agent_name: "digest" }],
    ["instance without agent_name", { instance: "instance-x" }],
    ["key_env shape missing key_env", { instance_url: "https://remote.example.com", agent_name: "digest" }],
    ["neither shape", { agent_name: "digest" }],
    ["empty instance", { instance: "", agent_name: "digest" }],
    ["instance over 200 characters", { instance: "x".repeat(201), agent_name: "digest" }],
  ] as const) {
    it(`the destination schema refuses ${label}`, () => {
      assert.equal(destinationSchema().safeParse(dest).success, false);
    });
  }

  it("an instance destination travels with instance and agent_name only", async () => {
    const { fake, calls } = raisingClient({ status: "created", request_id: "cred-i" });
    await makeTool(fake).execute(
      {
        name: "TELEGRAM_BOT_TOKEN", why: "For the digest.", request_id: "cred-i",
        destination: { instance: "instance-x", agent_name: "digest", key: "trinity_mcp_leak", instance_url: undefined },
      } as any,
      agentCtx("self"),
    );
    assert.deepEqual(calls[0][1].context, {
      credential_name: "TELEGRAM_BOT_TOKEN",
      credential_destination: { instance: "instance-x", agent_name: "digest" },
    });
    assert.doesNotMatch(JSON.stringify(calls), /trinity_mcp_leak|key_env|instance_url/);
  });

  it("the destination description leads with instance and lists the raise refusals", () => {
    const d: string = destinationSchema().description;
    assert.ok(d.indexOf("instance") < d.indexOf("key_env"), "instance is named before key_env");
    assert.match(d, /Settings → Integrations → Outbound A2A endpoints/);
    assert.match(d, /you never hold it/);
    assert.doesNotMatch(d, /its own credential is never used here/);
    for (const code of [
      "destination_invalid", "destination_instance_invalid", "destination_agent_invalid",
      "destination_outbound_disabled", "destination_not_approved", "destination_instance_no_credential",
      "destination_url_invalid", "destination_key_env_invalid", "destination_key_env_missing",
      "instance_moved", "destination_unreadable", "destination_key_refused",
    ]) assert.match(d, new RegExp(code), code);
    assert.ok(d.length <= 2048, `destination description is ${d.length} characters`);
  });

  it("the description says: only in a conversation with the person, never in a plain message, by name only", () => {
    const d: string = makeTool(raisingClient().fake).description;
    assert.ok(d.length <= 2048, `ask_for_credential description is ${d.length} characters`);
    assert.match(d, /only in a conversation with the person/i);
    assert.match(d, /masked/i);
    assert.match(d, /never ask for (a|the) (secret|value) in a (plain )?message/i);
    assert.match(d, /never repeat/i);
    assert.match(d, /no_person/);
    assert.match(d, /role_cannot_open_agent/);
    // #4599: the platform picks the reader (the primary, else the owner); the
    // text used to say the ask reaches "the person of the current chat".
    assert.match(d, /your primary person, else your owner/);
    assert.doesNotMatch(d, /person of the current chat/);
    assert.match(d, /could not check/);
    assert.match(d, /get_my_ask/);
    assert.doesNotMatch(d, /mcp__trinity__/);
  });
});
