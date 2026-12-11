/**
 * GCHAT-WEBHOOK — the channel tools reach Google Chat webhook bindings:
 * list_channel_groups lists binding names (never a URL), send_group_message
 * forwards the thread key and the deep-link ids, and keeps intent fields.
 *
 * Runner: built-in node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createChannelTools, quietHoursHold } from "./channels.js";
import { ApiError } from "../client.js";
import type { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";

const session = { session: { agentName: "ops-agent", scope: "agent", executionId: "exec-b" } as unknown as McpAuthContext };

describe("GCHAT-WEBHOOK list_channel_groups", () => {
  it("lists binding names and spaces as one-way groups", async () => {
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      listGoogleChatWebhookTargets: async () => ({
        count: 1, webhooks: [{ name: "alerts", space: "spaces/AAAA", message_prefix: "[test]", requires_approval: true }],
      }),
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).listChannelGroups;
    const out = JSON.parse(await tool.execute({ channel_type: "google_chat_webhook" }, session));
    assert.equal(out.success, true);
    assert.deepEqual(out.groups, [{
      channel_type: "google_chat_webhook", chat_id: "alerts", chat_title: "spaces/AAAA",
      message_prefix: "[test]", requires_approval: true, one_way: true,
    }]);
    assert.equal(JSON.stringify(out).includes("chat.googleapis.com"), false);
  });
});

describe("GCHAT-WEBHOOK send_group_message", () => {
  it("forwards the thread key, deep-link ids and the idempotency key", async () => {
    const calls: any[] = [];
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      sendGoogleChatWebhookMessage: async (agent: string, name: string, message: string, extras: any, intent?: any) => {
        calls.push({ agent, name, message, extras, intent });
        return { sent: true, webhook: name, space: "spaces/AAAA", thread_key: extras.thread_key } as any;
      },
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).sendGroupMessage;
    const out = JSON.parse(await tool.execute({
      channel_type: "google_chat_webhook", chat_id: "alerts", message: " Restart db1? ",
      thread_ts: "restart-db1", answer_item_id: "oq-1", idempotency_key: "k",
    }, session));
    assert.equal(out.success, true);
    assert.equal(out.thread_ts, "restart-db1");
    assert.equal(calls[0].agent, "ops-agent");
    assert.equal(calls[0].name, "alerts");
    assert.equal(calls[0].message, "Restart db1?");
    assert.deepEqual(calls[0].extras, {
      thread_key: "restart-db1", answer_item_id: "oq-1", run_execution_id: undefined, card: undefined,
      priority: undefined,
    });
    assert.equal(calls[0].intent.idempotency_key, "k");
  });

  it("forwards a structured card unchanged and accepts only a well-formed one", async () => {
    const calls: any[] = [];
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      sendGoogleChatWebhookMessage: async (agent: string, name: string, message: string, extras: any) => {
        calls.push({ extras });
        return { sent: true, webhook: name, space: "spaces/AAAA", thread_key: extras.thread_key } as any;
      },
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).sendGroupMessage;
    const card = {
      kind: "alert", severity: "P1", title: "Coordinator down", agent: "ops-agent", test: true,
      fields: [{ label: "Open since", value: "19:31 UTC", icon: "schedule" }],
      links: [{ label: "Open in Trinity", url: "https://trinity.example.com/operations" }],
    };
    const params = { channel_type: "google_chat_webhook", chat_id: "alerts", message: "P1 ops-agent: Coordinator down", card };
    assert.ok(tool.parameters.safeParse(params).success);
    await tool.execute(params as any, session);
    assert.deepEqual(calls[0].extras.card, card);
    for (const bad of [{ ...card, kind: "banner" }, { ...card, links: [card.links[0], card.links[0], card.links[0]] }]) {
      assert.equal(tool.parameters.safeParse({ ...params, card: bad }).success, false);
    }
  });

  it("accepts a digest row that opens its own item, and refuses a label without a link", () => {
    const tool = createChannelTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false).sendGroupMessage;
    const base = { channel_type: "google_chat_webhook", chat_id: "a", message: "x" };
    const row = { title: "Raise pool size", url: "https://trinity.example.com/operations?tab=needs-response&item=abc", url_label: "Answer" };
    assert.ok(tool.parameters.safeParse({ ...base, card: { kind: "digest", title: "2 proposals", items: [row] } }).success);
    for (const bad of [{ ...row, url: "javascript:alert(1)" }, { ...row, url_label: "x".repeat(21) }]) {
      assert.equal(tool.parameters.safeParse({ ...base, card: { kind: "digest", title: "t", items: [bad] } }).success, false);
    }
  });

  it("accepts an announcement card (tone, signature, test note)", () => {
    const tool = createChannelTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false).sendGroupMessage;
    const card = { kind: "announcement", tone: "scheduled", title: "Upgrade on Tuesday", signature: "— The team",
                   test: true, test_note: "Preview" };
    assert.ok(tool.parameters.safeParse({ channel_type: "google_chat_webhook", chat_id: "a", message: "x", card }).success);
    assert.equal(tool.parameters.safeParse({ channel_type: "google_chat_webhook", chat_id: "a", message: "x",
      card: { ...card, tone: "maybe" } }).success, false);
  });

  it("a post held for approval is a success that says it waits for a person", async () => {
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      sendGoogleChatWebhookMessage: async () =>
        ({ sent: false, held: true, status: "pending_approval", ask_id: "oq-9", webhook: "users", space: "spaces/B" }) as any,
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).sendGroupMessage;
    const out = JSON.parse(await tool.execute({ channel_type: "google_chat_webhook", chat_id: "users", message: "x" }, session));
    assert.equal(out.success, true);
    assert.equal(out.held, true);
    assert.equal(out.ask_id, "oq-9");
    assert.match(out.note, /approves it in Trinity/);
  });

  it("the schema accepts the new channel type and rejects an over-long thread key", () => {
    const tool = createChannelTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false).sendGroupMessage;
    assert.ok(tool.parameters.safeParse({ channel_type: "google_chat_webhook", chat_id: "a", message: "x" }).success);
    assert.equal(tool.parameters.safeParse({
      channel_type: "google_chat_webhook", chat_id: "a", message: "x", thread_ts: "t".repeat(129),
    }).success, false);
  });
});

describe("GCHAT-QUIET quiet hours", () => {
  it("forwards priority and lists a binding's quiet state", async () => {
    const calls: any[] = [];
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      listGoogleChatWebhookTargets: async () => ({
        count: 1, webhooks: [{ name: "alerts", space: "spaces/AAAA", message_prefix: "", requires_approval: false,
          quiet_hours: { timezone: "America/Los_Angeles", days: ["mon"], start: "07:00", end: "15:00", bypass_min_priority: "critical" },
          quiet_now: true, opens_at: "2026-12-14T15:00:00Z" }],
      }),
      sendGoogleChatWebhookMessage: async (agent: string, name: string, message: string, extras: any) => {
        calls.push(extras);
        return { sent: true, webhook: name, space: "spaces/AAAA" } as any;
      },
    };
    const tools = createChannelTools(fake as unknown as TrinityClient, false);
    const groups = JSON.parse(await tools.listChannelGroups.execute({ channel_type: "google_chat_webhook" }, session)).groups;
    assert.equal(groups[0].quiet_now, true);
    assert.equal(groups[0].opens_at, "2026-12-14T15:00:00Z");
    await tools.sendGroupMessage.execute({ channel_type: "google_chat_webhook", chat_id: "alerts", message: "P1 down", priority: "critical" } as any, session);
    assert.equal(calls[0].priority, "critical");
  });

  it("turns a held_quiet_hours refusal into a result that says when to send", async () => {
    const body = JSON.stringify({ detail: { code: "held_quiet_hours", message: "Not posted: quiet hours.",
      opens_at: "2026-12-14T15:00:00Z", retry_after_seconds: 3600 } });
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      sendGoogleChatWebhookMessage: async () => { throw new ApiError(409, body); },
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).sendGroupMessage;
    const out = JSON.parse(await tool.execute({ channel_type: "google_chat_webhook", chat_id: "alerts", message: "digest" } as any, session));
    assert.equal(out.success, false);
    assert.equal(out.held_quiet_hours, true);
    assert.equal(out.opens_at, "2026-12-14T15:00:00Z");
    assert.equal(out.retry_after_seconds, 3600);
    assert.equal(quietHoursHold(new ApiError(409, JSON.stringify({ detail: "other conflict" }))), undefined);
  });
});
