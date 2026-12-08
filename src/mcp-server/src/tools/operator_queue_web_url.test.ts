/**
 * OPS-001-LINK — the ask's web_url reaches the agent.
 *
 * ask_operator's receipt and get_my_ask's readback carry the backend's
 * web_url (the page that shows that one ask and answers it). The tools pass it
 * through unchanged, and their descriptions tell the agent to use it when it
 * tells a person about the ask anywhere else.
 *
 * Runner: node:test (npm test).
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createOperatorQueueTools } from "./operator_queue.js";
import type { TrinityClient } from "../client.js";

const LINK = "https://trinity.example.com/operations?tab=needs-response&item=abc123";
const agentCtx = { session: { scope: "agent", agentName: "self" } as any };

function tools(fake: Partial<TrinityClient>) {
  return createOperatorQueueTools(fake as unknown as TrinityClient, false);
}

describe("OPS-001-LINK web_url on asks", () => {
  it("ask_operator returns the receipt's web_url unchanged", async () => {
    const t = tools({
      raiseAsk: async () => ({ status: "created", id: "abc123", request_id: "r1", web_url: LINK }) as any,
    });
    const out = JSON.parse(await t.askOperator.execute(
      { request_id: "r1", type: "approval", title: "t", options: ["Approve"] } as any, agentCtx));
    assert.equal(out.web_url, LINK);
  });

  it("get_my_ask returns the readback's web_url unchanged", async () => {
    const t = tools({
      getMyAsk: async () => ({ id: "abc123", request_id: "r1", status: "pending", web_url: LINK }) as any,
    });
    const out = JSON.parse(await t.getMyAsk.execute({ request_id: "r1" }, agentCtx));
    assert.equal(out.web_url, LINK);
  });

  it("a null web_url (no FRONTEND_URL) stays null, never a guessed link", async () => {
    const t = tools({
      raiseAsk: async () => ({ status: "created", id: "abc123", request_id: "r1", web_url: null }) as any,
    });
    const out = JSON.parse(await t.askOperator.execute(
      { request_id: "r1", type: "approval", title: "t", options: ["Approve"] } as any, agentCtx));
    assert.equal(out.web_url, null);
  });

  it("both descriptions tell the agent to link the ask with web_url", () => {
    const t = tools({});
    for (const tool of [t.askOperator, t.getMyAsk]) {
      assert.match(tool.description, /web_url/);
    }
    assert.ok(t.askOperator.description.length <= 1800, `ask_operator description is ${t.askOperator.description.length} characters`);
    assert.ok(t.getMyAsk.description.length <= 2048);
  });
});
