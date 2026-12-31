/**
 * trinity#4986 — `list_event_subscriptions` passes `permission_block_reason`
 * through exactly as the backend sent it: the reason when permissions refuse a
 * subscription's deliveries, null when they do not, and no key at all on a row
 * whose subscriber the caller does not manage (the backend omits it there).
 *
 * Unit cases drive the real tool execute() with a fake TrinityClient
 * (requireApiKey=false → getClient() returns the fake directly).
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createEventTools } from "./events.js";
import type { TrinityClient } from "../client.js";

const ROW = {
  subscriber_agent: "alpha",
  event_type: "report.ready",
  target_message: "go",
  enabled: true,
};

const LISTED = {
  count: 3,
  subscriptions: [
    { ...ROW, id: "s1", source_agent: "bravo", permission_block_reason: "owner_has_no_access" },
    { ...ROW, id: "s2", source_agent: "charlie", permission_block_reason: null },
    // A row the caller does not manage: the backend sends no such key.
    { ...ROW, id: "s3", subscriber_agent: "delta", source_agent: "alpha" },
  ],
};

describe("trinity#4986 list_event_subscriptions", () => {
  it("passes permission_block_reason through, and leaves it absent where the backend did", async () => {
    const calls: unknown[][] = [];
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      listEventSubscriptions: async (...args: unknown[]) => {
        calls.push(args);
        return structuredClone(LISTED) as Awaited<ReturnType<TrinityClient["listEventSubscriptions"]>>;
      },
    };
    const tools = createEventTools(fake as TrinityClient, false);
    const out = JSON.parse(
      await tools.listEventSubscriptions.execute({ direction: "both" }, {
        session: { agentName: "alpha" } as never,
      }),
    );
    assert.deepEqual(calls, [["alpha", "both"]]);
    const byId = Object.fromEntries(out.subscriptions.map((s: { id: string }) => [s.id, s]));
    assert.equal(byId.s1.permission_block_reason, "owner_has_no_access");
    assert.ok("permission_block_reason" in byId.s2, "a null reason is still sent");
    assert.equal(byId.s2.permission_block_reason, null);
    assert.ok(!("permission_block_reason" in byId.s3), "no key where the backend sent none");
  });

  it("says what the reasons mean in the tool description", () => {
    const tools = createEventTools({ getBaseUrl: () => "http://localhost:8000" } as TrinityClient, false);
    const text = tools.listEventSubscriptions.description;
    for (const code of ["owner_has_no_access", "no_permission", "unreadable"]) {
      assert.ok(text.includes(code), code);
    }
  });
});
