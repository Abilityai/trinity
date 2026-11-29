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
  it("posts the message and follows a working turn, gathering text and proposals", async () => {
    const { t, calls } = tools([
      { status: "working", conversation_id: "c1", text: "Looking.", proposals: [] },
      { status: "final", conversation_id: "c1", text: "Proposed deleting scout.",
        proposals: [{ proposal_id: "p1", kind: "tool", tool: "delete_agent" }], allowance: { messages_left: 9 } },
    ]);
    const out = JSON.parse(await t.execute({ message: "remove scout", conversation_id: "c0" }, {}));
    assert.deepEqual(calls.map((c) => c.path), ["/api/enterprise/assistant/turn", "/api/enterprise/assistant/turn/continue"]);
    assert.deepEqual(calls[0].body, { message: "remove scout", conversation_id: "c0" });
    assert.deepEqual(calls[1].body, { conversation_id: "c1" });
    assert.equal(out.status, "final");
    assert.equal(out.text, "Looking.\n\nProposed deleting scout.");
    assert.deepEqual(out.proposals, [{ proposal_id: "p1", kind: "tool", tool: "delete_agent" }]);
    assert.deepEqual(out.allowance, { messages_left: 9 });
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
      { status: "final", conversation_id: "c1", text: "Done.", proposals: [{ proposal_id: "p2" }] },
    ]);
    assert.equal(t.parameters.safeParse({ conversation_id: "c1" }).success, true);
    const out = JSON.parse(await t.execute({ conversation_id: "c1" }, {}));
    assert.deepEqual(calls.map((c) => c.path),
      ["/api/enterprise/assistant/turn/continue", "/api/enterprise/assistant/turn/continue"]);
    assert.deepEqual(calls[0].body, { conversation_id: "c1" });
    assert.equal(out.status, "final");
    assert.equal(out.text, "Still building.\n\nDone.");
    assert.deepEqual(out.proposals, [{ proposal_id: "p2" }]);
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
});
