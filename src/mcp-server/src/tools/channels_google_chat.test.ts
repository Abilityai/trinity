/**
 * GCHAT-WEBHOOK — the channel tools reach Google Chat webhook bindings:
 * list_channel_groups lists binding names (never a URL), send_group_message
 * forwards the thread key and the deep-link ids, and keeps intent fields.
 *
 * GCHAT-001 — the same tools reach the two-way Chat app: list_channel_groups
 * lists the binding's allowed spaces, send_group_message forwards the thread
 * resource name and hands the posted thread back as thread_ts.
 *
 * Runner: built-in node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createChannelTools } from "./channels.js";
import type { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";

const session = { session: { agentName: "ops-agent", scope: "agent", executionId: "exec-b" } as unknown as McpAuthContext };

describe("GCHAT-WEBHOOK list_channel_groups", () => {
  it("lists binding names and spaces as one-way groups", async () => {
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      listGoogleChatWebhookTargets: async () => ({
        count: 1, webhooks: [{ name: "alerts", space: "spaces/AAAA", message_prefix: "[test]" }],
      }),
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).listChannelGroups;
    const out = JSON.parse(await tool.execute({ channel_type: "google_chat_webhook" }, session));
    assert.equal(out.success, true);
    assert.deepEqual(out.groups, [{
      channel_type: "google_chat_webhook", chat_id: "alerts", chat_title: "spaces/AAAA",
      message_prefix: "[test]", one_way: true,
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
    assert.deepEqual(calls[0].extras, { thread_key: "restart-db1", answer_item_id: "oq-1", run_execution_id: undefined });
    assert.equal(calls[0].intent.idempotency_key, "k");
  });

  it("the schema accepts the new channel type and rejects an over-long thread key", () => {
    const tool = createChannelTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false).sendGroupMessage;
    assert.ok(tool.parameters.safeParse({ channel_type: "google_chat_webhook", chat_id: "a", message: "x" }).success);
    assert.equal(tool.parameters.safeParse({
      channel_type: "google_chat_webhook", chat_id: "a", message: "x", thread_ts: "t".repeat(129),
    }).success, false);
  });
});

describe("GCHAT-001 list_channel_groups", () => {
  it("lists the Chat app's allowed spaces", async () => {
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      listGoogleChatSpaces: async () => ({
        configured: true, count: 1,
        spaces: [{ channel_type: "google_chat", space: "spaces/AAAA", allow_proactive: true }],
      }),
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).listChannelGroups;
    const out = JSON.parse(await tool.execute({ channel_type: "google_chat" }, session));
    assert.equal(out.success, true);
    assert.equal(out.configured, true);
    assert.deepEqual(out.groups, [{
      channel_type: "google_chat", chat_id: "spaces/AAAA", chat_title: "spaces/AAAA", allow_proactive: true,
    }]);
  });
});

describe("GCHAT-001 send_group_message", () => {
  it("forwards the thread name and returns the posted thread as thread_ts", async () => {
    const calls: any[] = [];
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      sendGoogleChatMessage: async (agent: string, space: string, message: string, thread?: string, intent?: any) => {
        calls.push({ agent, space, message, thread, intent });
        return {
          sent: true, channel_type: "google_chat", space,
          thread_name: "spaces/AAAA/threads/T1", message_name: "spaces/AAAA/messages/M1",
        } as any;
      },
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).sendGroupMessage;
    const out = JSON.parse(await tool.execute({
      channel_type: "google_chat", chat_id: "spaces/AAAA", message: " Disk is 91% full ",
      thread_ts: "spaces/AAAA/threads/T1", idempotency_key: "k",
    }, session));
    assert.equal(out.success, true);
    assert.equal(out.chat_id, "spaces/AAAA");
    assert.equal(out.thread_ts, "spaces/AAAA/threads/T1");
    assert.equal(out.message_name, "spaces/AAAA/messages/M1");
    assert.deepEqual(
      { agent: calls[0].agent, space: calls[0].space, message: calls[0].message, thread: calls[0].thread },
      { agent: "ops-agent", space: "spaces/AAAA", message: "Disk is 91% full", thread: "spaces/AAAA/threads/T1" },
    );
    assert.equal(calls[0].intent.idempotency_key, "k");
  });

  it("a proactive-consent refusal is reported as consent_required", async () => {
    const fake: Partial<TrinityClient> = {
      getBaseUrl: () => "http://localhost:8000",
      sendGoogleChatMessage: async () => { throw new Error("403: proactive_not_allowed"); },
    };
    const tool = createChannelTools(fake as unknown as TrinityClient, false).sendGroupMessage;
    const out = JSON.parse(await tool.execute({ channel_type: "google_chat", chat_id: "spaces/AAAA", message: "x" }, session));
    assert.equal(out.success, false);
    assert.equal(out.reason, "consent_required");
  });

  it("the schema accepts both Google Chat channel types", () => {
    const tool = createChannelTools({ getBaseUrl: () => "" } as unknown as TrinityClient, false).sendGroupMessage;
    assert.ok(tool.parameters.safeParse({ channel_type: "google_chat", chat_id: "spaces/A", message: "x" }).success);
    assert.ok(tool.parameters.safeParse({ channel_type: "google_chat_webhook", chat_id: "a", message: "x" }).success);
  });
});
