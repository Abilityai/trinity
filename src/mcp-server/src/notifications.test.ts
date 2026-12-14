/**
 * Notification threads — send_notification forwards a dedup key, and
 * resolve_notification lets an agent close its OWN notifications.
 *
 * The backend scopes both to the calling agent's key; these pin that the tools
 * forward what the agent gave (and nothing it did not), and that
 * resolve_notification refuses a call naming both or neither target before any
 * request is made.
 *
 * Runner: built-in node:test → `node --import tsx --test src/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createNotificationTools } from "./tools/notifications.js";
import type { TrinityClient } from "./client.js";

function makeTools(calls: { create: any[]; resolve: any[] }) {
  const fake: Partial<TrinityClient> = {
    getBaseUrl: () => "http://localhost:8000",
    createNotification: async (data: any) => {
      calls.create.push(data);
      return {
        id: "notif_new", agent_name: "a", notification_type: data.notification_type, title: data.title,
        priority: "normal", status: "pending", created_at: "now", thread_key: data.thread_key,
        superseded_ids: data.thread_key ? ["notif_old"] : null,
      } as any;
    },
    resolveNotifications: async (data: any) => {
      calls.resolve.push(data);
      return { resolved: 1, notification_ids: ["notif_old"] };
    },
  } as any;
  return createNotificationTools(fake as unknown as TrinityClient, false);
}

describe("send_notification thread_key", () => {
  it("forwards thread_key and reports what it superseded", async () => {
    const calls = { create: [] as any[], resolve: [] as any[] };
    const tools = makeTools(calls);
    const out = JSON.parse(await tools.sendNotification.execute(
      { notification_type: "alert", title: "base image stale", thread_key: "req-1" }, undefined));
    assert.equal(calls.create[0].thread_key, "req-1");
    assert.equal(out.success, true);
    assert.deepEqual(out.superseded_ids, ["notif_old"]);
  });

  it("sends no thread_key when none was given", async () => {
    const calls = { create: [] as any[], resolve: [] as any[] };
    const tools = makeTools(calls);
    await tools.sendNotification.execute({ notification_type: "info", title: "t" }, undefined);
    assert.equal(calls.create[0].thread_key, undefined);
  });
});

describe("resolve_notification", () => {
  it("is registered under that name", () => {
    const tools = makeTools({ create: [], resolve: [] });
    assert.equal(tools.resolveNotification.name, "resolve_notification");
  });

  it("forwards a thread_key resolve with its reason", async () => {
    const calls = { create: [] as any[], resolve: [] as any[] };
    const tools = makeTools(calls);
    const out = JSON.parse(await tools.resolveNotification.execute(
      { thread_key: "req-1", reason: "alert cleared" }, undefined));
    assert.deepEqual(calls.resolve[0], { thread_key: "req-1", reason: "alert cleared" });
    assert.equal(out.success, true);
    assert.equal(out.resolved, 1);
  });

  it("forwards an id resolve", async () => {
    const calls = { create: [] as any[], resolve: [] as any[] };
    const tools = makeTools(calls);
    await tools.resolveNotification.execute({ notification_id: "notif_old", reason: "done" }, undefined);
    assert.deepEqual(calls.resolve[0], { notification_id: "notif_old", reason: "done" });
  });

  for (const params of [{ reason: "x" }, { notification_id: "n", thread_key: "k", reason: "x" }]) {
    it(`refuses ${JSON.stringify(params)} without calling the backend`, async () => {
      const calls = { create: [] as any[], resolve: [] as any[] };
      const tools = makeTools(calls);
      const out = JSON.parse(await tools.resolveNotification.execute(params as any, undefined));
      assert.equal(out.success, false);
      assert.equal(calls.resolve.length, 0);
    });
  }
});
