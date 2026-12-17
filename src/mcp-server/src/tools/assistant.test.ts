/**
 * trinity-enterprise#1424 — `ask_trinity_assistant`, the owner's agent asking the assistant.
 *
 * Drives the real execute() over a fake TrinityClient (requireApiKey=false, the
 * credential_vault.test.ts seam) and pins: the turn is posted with the message
 * and conversation only; a working turn is followed through /turn/continue and
 * its proposals gathered; the follow is bounded; a refusal comes back as itself
 * (entitlement, absent module, the gate's own 403); only user-scoped keys see it.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createAssistantTools, ASSISTANT_SCOPES, FOLLOW_MS } from "./assistant.js";
import { ApiError } from "../client.js";
import type { TrinityClient } from "../client.js";

type Call = { method: string; path: string; body: any };

function tools(answers: Array<unknown>, now: () => number = Date.now) {
  const calls: Call[] = [];
  const fake: Partial<TrinityClient> = {
    getBaseUrl: () => "http://localhost:8000",
    request: (async (method: string, path: string, body?: unknown) => {
      calls.push({ method, path, body });
      const next = answers.shift();
      if (next instanceof Error) throw next;
      return next;
    }) as TrinityClient["request"],
  };
  return { t: createAssistantTools(fake as TrinityClient, false, now).ask_trinity_assistant, calls };
}

describe("ent#1424 ask_trinity_assistant", () => {
  it("posts the message and follows a working turn, gathering its text", async () => {
    const { t, calls } = tools([
      { status: "working", conversation_id: "c1", text: "Looking." },
      { status: "final", conversation_id: "c1", text: "Proposed deleting scout.", allowance: { messages_left: 9 } },
    ]);
    const out = JSON.parse(await t.execute({ message: "remove scout", conversation_id: "c0" }, {}));
    assert.deepEqual(calls.map((c) => c.path), ["/api/enterprise/assistant/turn", "/api/enterprise/assistant/turn/continue"]);
    assert.deepEqual(calls[0].body, { message: "remove scout", conversation_id: "c0" });
    assert.deepEqual(calls[1].body, { conversation_id: "c1" });
    assert.equal(out.status, "final");
    assert.equal(out.text, "Looking.\n\nProposed deleting scout.");
    assert.equal("proposals" in out, false);            // ent#1427: the inbox is gone
    assert.deepEqual(out.allowance, { messages_left: 9 });
  });

  it("ent#1486: sends each step's turn id back on the next continue, and none it was not given", async () => {
    const { t, calls } = tools([
      { status: "working", conversation_id: "c1", text: "", turn: "Tk1-abcdefgh" } as never,
      { status: "working", conversation_id: "c1", text: "", turn: "Tk1-abcdefgh" } as never,
      { status: "working", conversation_id: "c1", text: "" },
      { status: "final", conversation_id: "c1", text: "Done." },
    ]);
    await t.execute({ message: "delete scout", conversation_id: "c1" }, {});
    assert.deepEqual(calls.slice(1).map((c) => c.body), [
      { conversation_id: "c1", turn: "Tk1-abcdefgh" },
      { conversation_id: "c1", turn: "Tk1-abcdefgh" },
      { conversation_id: "c1" },
    ]);
  });

  it("hands back the conversation when the follow runs past its bound", async () => {
    let clock = 0;
    const { t, calls } = tools(
      [{ status: "working", conversation_id: "c1", text: "" }, { status: "working", conversation_id: "c1" }],
      () => clock,
    );
    const pending = t.execute({ message: "build me a team" }, {});
    clock = FOLLOW_MS + 1;
    const out = JSON.parse(await pending);
    assert.equal(out.status, "working");
    assert.equal(out.conversation_id, "c1");
    assert.equal(calls.length, 1);
  });

  it("resumes a conversation with no message: /turn/continue only, so no new counted message", async () => {
    const { t, calls } = tools([
      { status: "working", conversation_id: "c1", text: "Still building." },
      { status: "final", conversation_id: "c1", text: "Done." },
    ]);
    assert.equal(t.parameters.safeParse({ conversation_id: "c1" }).success, true);
    const out = JSON.parse(await t.execute({ conversation_id: "c1" }, {}));
    assert.deepEqual(calls.map((c) => c.path),
      ["/api/enterprise/assistant/turn/continue", "/api/enterprise/assistant/turn/continue"]);
    assert.deepEqual(calls[0].body, { conversation_id: "c1" });
    assert.equal(out.status, "final");
    assert.equal(out.text, "Still building.\n\nDone.");
  });

  it("the hand-back tells the caller to resume without a message", async () => {
    let clock = 0;
    const { t } = tools([{ status: "working", conversation_id: "c1" }], () => clock);
    const pending = t.execute({ message: "build me a team" }, {});
    clock = FOLLOW_MS + 1;
    const out = JSON.parse(await pending);
    assert.match(out.note, /without a message/);
  });

  it("asks for a message or a conversation_id, and calls nothing without one", async () => {
    const { t, calls } = tools([{ status: "final" }]);
    const out = JSON.parse(await t.execute({}, {}));
    assert.equal(out.success, false);
    assert.equal(calls.length, 0);
  });

  it("reports the entitlement gate, an absent module and the gate's refusal as themselves", async () => {
    const cases: Array<[ApiError, string]> = [
      [new ApiError(403, JSON.stringify({ detail: "Feature not entitled: assistant" })), "not_entitled"],
      [new ApiError(404, JSON.stringify({ detail: "Not Found" })), "not_available"],
      [new ApiError(403, JSON.stringify({ detail: "This operation requires an interactive session" })), "not_allowed"],
    ];
    for (const [err, flag] of cases) {
      const { t } = tools([err]);
      const out = JSON.parse(await t.execute({ message: "hi" }, {}));
      assert.equal(out.success, false);
      assert.equal(out[flag], true, flag);
    }
  });

  it("is advertised to user-scoped keys only", () => {
    const { t } = tools([]);
    assert.deepEqual([...ASSISTANT_SCOPES], ["user"]);
    for (const scope of ["agent", "system", "connector", "portal_delegate", "ops", "", undefined]) {
      assert.equal(t.canAccess({ scope }), false, String(scope));
    }
    assert.equal(t.canAccess({ scope: "user" }), true);
  });

  it("refuses a non-user key at call time too", async () => {
    const { t, calls } = tools([{ status: "final" }]);
    const out = await t.execute({ message: "hi" }, { session: { scope: "agent" } as any });
    assert.match(out, /Access denied/);
    assert.equal(calls.length, 0);
  });

  // -- ent#1427: the person's code for big changes ----------------------------------------
  it("sends a code alone to /turn/continue with its conversation, and never echoes it", async () => {
    const { t, calls } = tools([
      { status: "final", conversation_id: "c1", text: "Done: create_agent ran as it was asked." },
    ]);
    const out = await t.execute({ conversation_id: "c1", code: "ABCD-EFGH" }, {});
    assert.deepEqual(calls.map((c) => c.path), ["/api/enterprise/assistant/turn/continue"]);
    assert.deepEqual(calls[0].body, { conversation_id: "c1", code: "ABCD-EFGH" });
    assert.equal(out.includes("ABCD"), false);
    assert.equal(JSON.parse(out).text, "Done: create_agent ran as it was asked.");
  });

  it("refuses a code with a message or without a conversation, and calls nothing", async () => {
    for (const params of [{ code: "ABCD-EFGH" }, { code: "ABCD-EFGH", conversation_id: "c1", message: "go" }]) {
      const { t, calls } = tools([]);
      const out = JSON.parse(await t.execute(params, {}));
      assert.equal(out.success, false);
      assert.equal(calls.length, 0);
      assert.equal(JSON.stringify(out).includes("ABCD"), false);
    }
  });

  it("a refused code comes back as the backend's refusal, without the value", async () => {
    const { t } = tools([new ApiError(422, JSON.stringify({ detail: { code: "sign_in_code",
      message: "That is a sign-in code, not the code for your agent's changes." } }))]);
    const out = JSON.parse(await t.execute({ conversation_id: "c1", code: "482913" }, {}));
    assert.equal(out.success, false);
    assert.equal(out.error.code, "sign_in_code");
    assert.equal(JSON.stringify(out).includes("482913"), false);
  });

  it("names the field `code`, never `name`, so the MCP audit row cannot keep it", () => {
    const shape = (createAssistantTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false)
      .ask_trinity_assistant.parameters as any).shape;
    assert.ok("code" in shape);
    assert.equal("name" in shape, false);
  });
});

describe("ent#1470 the owner's agent can branch on what came back", () => {
  const WAITING = { code_sent_at: "2026-12-03T20:00:00Z", expires_at: "2026-12-03T20:15:00Z", conversation_id: "c1" };

  it("passes a waiting change through as its own status, with when the code mail was sent", async () => {
    const { t } = tools([
      { status: "working", conversation_id: "c1", text: "Asking." },
      { status: "waiting_for_code", conversation_id: "c1", text: "That waits for the person's code.",
        waiting_for_code: WAITING },
    ]);
    const out = JSON.parse(await t.execute({ message: "create an agent scout" }, {}));
    assert.equal(out.success, true);
    assert.equal(out.status, "waiting_for_code");
    assert.deepEqual(out.waiting_for_code, WAITING);
  });

  it("keeps the waiting field on a final answer of another conversation", async () => {
    const { t } = tools([{ status: "final", conversation_id: "c2", text: "Two agents.", waiting_for_code: WAITING }]);
    const out = JSON.parse(await t.execute({ message: "what agents?" }, {}));
    assert.equal(out.status, "final");
    assert.deepEqual(out.waiting_for_code, WAITING);
  });

  it("says nothing waits when nothing does", async () => {
    const { t } = tools([{ status: "final", conversation_id: "c1", text: "ok" }]);
    const out = JSON.parse(await t.execute({ message: "hi" }, {}));
    assert.equal(out.waiting_for_code, null);
  });

  it("an unknown conversation is a named error, not an absent module", async () => {
    for (const params of [{ message: "go on", conversation_id: "nope" }, { conversation_id: "nope" }]) {
      const { t } = tools([new ApiError(404, JSON.stringify({ detail: { code: "conversation_not_found",
        message: "There is no conversation with that conversation_id for your agent." } }))]);
      const out = JSON.parse(await t.execute(params, {}));
      assert.equal(out.success, false);
      assert.equal(out.code, "conversation_not_found");
      assert.equal("not_available" in out, false);
    }
  });

  it("a named refusal of the owner's key passes its code through", async () => {
    const { t } = tools([new ApiError(403, JSON.stringify({ detail: { code: "external_mcp_off",
      message: "External MCP access is off in Settings." } }))]);
    const out = JSON.parse(await t.execute({ message: "hi" }, {}));
    assert.equal(out.code, "external_mcp_off");
    assert.equal(out.not_allowed, true);
  });

  it("names its statuses and the big changes that wait for the code, schedules and instructions among them", () => {
    const d = createAssistantTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false)
      .ask_trinity_assistant.description;
    for (const words of ["waiting_for_code", "code_sent_at", "working", "conversation_not_found",
      "switching one on or off", "instructions", "clearing a canvas"]) {
      assert.ok(d.includes(words), words);
    }
    assert.ok(d.length <= 2048, String(d.length));
  });

  it("keeps no run-at-once list of its own: the instance's list is the one answer (validation KoCjxcdtDifxdt8yGQFLpw)", () => {
    const d = createAssistantTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false)
      .ask_trinity_assistant.description;
    // A small list in words said "canvases" and "skills" ran at once while clear_canvas and
    // unassign_skill_set waited for the code. Only the instance names what runs at once.
    assert.ok(!/run at once:/i.test(d) && !/small changes/i.test(d), d);
    assert.ok(d.includes("instance's own") && d.includes("which changes need the code?"), d);
  });
});

describe("ent#1475 a resume with nothing working answers idle", () => {
  it("passes an idle resume through as its own status, with the last answer as its text", async () => {
    const { t, calls } = tools([{ status: "idle", conversation_id: "c5", cards: [],
      text: "Nothing is working in this conversation, so there is nothing new. Its last answer was:\n\nBuilt Agency." }]);
    const out = JSON.parse(await t.execute({ conversation_id: "c5" }, {}));
    assert.equal(out.success, true);
    assert.equal(out.status, "idle");
    assert.ok(out.text.includes("Built Agency."), out.text);
    assert.equal(calls.length, 1);          // idle is not working: it is not followed again
  });

  it("names `idle` among its statuses and says what its text is", () => {
    const d = createAssistantTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false)
      .ask_trinity_assistant.description;
    assert.ok(d.includes("`idle` (nothing is working in this conversation"), d);
    assert.ok(/`idle`[^)]*last answer[^)]*nothing to pick up/.test(d), d);
    assert.ok(d.length <= 2048, String(d.length));
  });
});

describe("ent#1489 a working answer says where the turn is", () => {
  const STEP1 = ["Preparing the design: step 1 of 3"];
  const STEP2 = ["Preparing the design: step 2 of 3"];

  it("hands back the instance's activity line when the follow runs past its bound", async () => {
    let clock = 0;
    const { t } = tools([{ status: "working", conversation_id: "c1", text: "", activity: STEP1 }], () => clock);
    const pending = t.execute({ message: "build me a content desk from scratch" }, {});
    clock = FOLLOW_MS + 1;
    const out = JSON.parse(await pending);
    assert.equal(out.status, "working");
    assert.deepEqual(out.activity, STEP1);
  });

  it("hands back the latest activity when it stops following after its last step", async () => {
    const answers: unknown[] = [];
    for (let i = 0; i < 40; i += 1) answers.push({ status: "working", conversation_id: "c1", text: "", activity: STEP1 });
    answers.push({ status: "working", conversation_id: "c1", text: "", activity: STEP2 });
    const { t, calls } = tools(answers, () => 0);
    const out = JSON.parse(await t.execute({ conversation_id: "c1" }, {}));
    assert.equal(calls.length, 41);
    assert.equal(out.status, "working");
    assert.deepEqual(out.activity, STEP2);
  });

  it("a finished turn carries no activity", async () => {
    const { t } = tools([
      { status: "working", conversation_id: "c1", text: "", activity: STEP2 },
      // The instance may still send its last activity line with the final answer: it is not handed back.
      { status: "final", conversation_id: "c1", text: "Built Content desk.", activity: STEP2 },
    ]);
    const out = JSON.parse(await t.execute({ message: "build it" }, {}));
    assert.equal(out.status, "final");
    assert.equal(out.activity, null);
  });

  it("names `activity` in its description", () => {
    const d = tools([]).t.description;
    assert.ok(d.includes("`activity`"), d);
  });
});

describe("ent#1490 the owner's agent sends feedback through the assistant", () => {
  const sent = { kind: "bug" as const, summary: "Schedules list shows UTC", details: "Seen on the schedules tab." };

  it("posts kind, summary and details in one call and passes the reference through", async () => {
    const { t, calls } = tools([{ received: true, duplicate: false, reference: "FB-ABCD2345", message: "Received." }]);
    assert.equal(t.parameters.safeParse({ feedback: sent }).success, true);
    const out = JSON.parse(await t.execute({ feedback: sent, conversation_id: "c1" }, {}));
    assert.deepEqual(calls.map((c) => c.path), ["/api/enterprise/assistant/agent/feedback"]);
    assert.deepEqual(calls[0].body, { ...sent, conversation_id: "c1" });
    assert.equal(out.success, true);
    assert.equal(out.received, true);
    assert.equal(out.reference, "FB-ABCD2345");
    assert.equal(JSON.stringify(out).includes("Schedules list"), false);   // never echoed
  });

  it("sends feedback alone: with a message or a code it calls nothing", async () => {
    for (const extra of [{ message: "hi" }, { code: "ABCD-EFGH", conversation_id: "c1" }]) {
      const { t, calls } = tools([]);
      const out = JSON.parse(await t.execute({ feedback: sent, ...extra } as any, {}));
      assert.equal(out.success, false);
      assert.equal(calls.length, 0);
    }
  });

  it("a named refusal (cap, size, DO_NOT_TRACK) passes its code through", async () => {
    for (const code of ["feedback_daily_cap", "feedback_too_long", "do_not_track"]) {
      const status = code === "feedback_daily_cap" ? 429 : code === "feedback_too_long" ? 422 : 403;
      const { t } = tools([new ApiError(status, JSON.stringify({ detail: { code, message: "Nothing was sent." } }))]);
      const out = JSON.parse(await t.execute({ feedback: sent }, {}));
      assert.equal(out.success, false);
      assert.equal(out.code, code);
    }
  });

  it("only takes the three kinds", () => {
    assert.equal(t0().parameters.safeParse({ feedback: { ...sent, kind: "complaint" } }).success, false);
  });

  it("its description says feedback, ideas and bug reports can be sent this way, with a reference back", () => {
    const d = t0().description;
    assert.ok(d.includes("Pass `feedback` alone") && /a bug, idea or feedback/.test(d) && d.includes("`reference`"), d);
    assert.ok(d.length <= 2048, String(d.length));
    const field = (t0().parameters as any).shape.feedback.description as string;
    for (const words of ["`received`", "`reference`", "feedback_too_long", "feedback_daily_cap", "do_not_track"]) {
      assert.ok(field.includes(words), words);
    }
  });
});

function t0() {
  return tools([]).t;
}
