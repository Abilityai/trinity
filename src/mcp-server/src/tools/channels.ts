/**
 * Channel Group Tools (Issue #349)
 *
 * MCP tools for agents to discover and send proactive messages to
 * Telegram groups, Slack channels and Google Chat incoming webhooks
 * (one-way: posts reach the space, replies never come back).
 */

import { z } from "zod";
import { ApiError, TrinityClient } from "../client.js";

/**
 * GCHAT-QUIET: a 409 whose detail is `{code: "held_quiet_hours", opens_at, …}` —
 * the binding is in quiet hours and the post was below its bypass priority.
 * Read defensively (this runs on an error path); anything else is undefined.
 */
export function quietHoursHold(err: unknown): { opens_at?: string; retry_after_seconds?: number; message: string } | undefined {
  if (!(err instanceof ApiError) || err.status !== 409) return undefined;
  try {
    const parsed = JSON.parse(err.body) as { detail?: unknown };
    const d = ((parsed?.detail ?? parsed) as Record<string, unknown>) || {};
    if (d.code !== "held_quiet_hours") return undefined;
    return {
      opens_at: typeof d.opens_at === "string" ? d.opens_at : undefined,
      retry_after_seconds: typeof d.retry_after_seconds === "number" ? d.retry_after_seconds : undefined,
      message: typeof d.message === "string" ? d.message : "Not posted: the binding is in quiet hours.",
    };
  } catch {
    return undefined;
  }
}
import type { McpAuthContext } from "../types.js";
import { resolveExecutionId } from "./execution_id.js";
import { INTENT_KEY_TEACHING, intentKeyParams, intentResultFields, type IntentKeyParams } from "./intent_key.js";

// GCHAT-CARDS: mirrors models.GoogleChatCard (the backend validates again and renders it).
const GOOGLE_CHAT_CARD_ICONS = [
  "error", "warning", "info", "check_circle", "schedule", "event", "timer", "tag", "list", "smart_toy",
  "dns", "storage", "cloud", "person", "group", "link", "task_alt", "bar_chart", "notifications", "bolt",
] as const;
const SEVERITIES = ["P1", "P2", "P3", "info"] as const;
const googleChatCardSchema = z.object({
  kind: z.enum(["alert", "digest", "resolved", "announcement"]).optional(),
  severity: z.enum(SEVERITIES).optional(),
  title: z.string().min(1).max(120),
  agent: z.string().regex(/^[a-z0-9][a-z0-9-]{0,63}$/).optional(),
  environment: z.string().max(40).optional(),
  summary: z.string().max(1000).optional(),
  fields: z.array(z.object({
    label: z.string().min(1).max(40), value: z.string().min(1).max(200), icon: z.enum(GOOGLE_CHAT_CARD_ICONS).optional(),
  }).strict()).max(8).optional(),
  recommendation: z.string().max(300).optional(),
  actor: z.string().max(120).optional(),
  metrics: z.array(z.object({
    label: z.string().min(1).max(40), value: z.string().min(1).max(20),
    tone: z.enum(["alert", "warn", "ok", "info"]).optional(),
  }).strict()).max(4).optional(),
  items: z.array(z.object({
    title: z.string().min(1).max(160), detail: z.string().max(160).optional(), severity: z.enum(SEVERITIES).optional(),
    // OPS-001-LINK: a row that is one item of its own (one ask of a batch) opens that item.
    url: z.string().max(1000).regex(/^https?:\/\/[^\s<>"']+$/).optional(),
    url_label: z.string().min(1).max(20).optional(),
  }).strict()).max(10).optional(),
  links: z.array(z.object({
    label: z.string().min(1).max(30), url: z.string().max(1000).regex(/^https?:\/\/[^\s<>"']+$/),
  }).strict()).max(2).optional(),
  test: z.boolean().optional(),
  test_note: z.string().max(80).optional(),
  tone: z.enum(["scheduled", "complete", "incident", "all_clear"]).optional(),
  signature: z.string().max(60).optional(),
}).strict();
type GoogleChatCard = z.infer<typeof googleChatCardSchema>;

/**
 * Create channel tools with the given client
 * @param client - Base Trinity client (provides base URL)
 * @param requireApiKey - Whether API key authentication is enabled
 */
export function createChannelTools(
  client: TrinityClient,
  requireApiKey: boolean
) {
  /**
   * Get Trinity client with appropriate authentication
   */
  const getClient = (authContext?: McpAuthContext): TrinityClient => {
    if (requireApiKey) {
      if (!authContext?.mcpApiKey) {
        throw new Error("MCP API key authentication required but no API key found in request context");
      }
      const userClient = new TrinityClient(client.getBaseUrl());
      userClient.setToken(authContext.mcpApiKey);
      return userClient;
    }
    return client;
  };

  /**
   * Get the agent name from auth context.
   * For agent-scoped keys, this is the bound agent.
   * For user-scoped keys, the agent must be specified in the call.
   */
  const getAgentName = (
    authContext: McpAuthContext | undefined,
    specifiedAgent?: string
  ): string => {
    // If an agent name is specified, use that (will be validated by backend)
    if (specifiedAgent) {
      return specifiedAgent;
    }
    // For agent-scoped keys, use the bound agent
    if (authContext?.scope === "agent" && authContext.agentName) {
      return authContext.agentName;
    }
    throw new Error(
      "Agent name is required. Either use an agent-scoped API key or specify the agent_name parameter."
    );
  };

  return {
    // ========================================================================
    // list_channel_groups - List groups the agent can message
    // ========================================================================
    listChannelGroups: {
      name: "list_channel_groups",
      description:
        "List channel groups (Telegram groups, Slack channels, Google Chat webhooks) that this agent is connected to. " +
        "Returns group IDs, names, and configuration for each group. " +
        "Use this to discover which groups you can send proactive messages to. " +
        "For 'google_chat_webhook', chat_id is the webhook binding name; those spaces are one-way " +
        "(nobody's reply reaches you).",
      parameters: z.object({
        channel_type: z.enum(["telegram", "slack", "google_chat_webhook"])
          .describe("Channel type to list groups for: 'telegram' groups, 'slack' channels, or 'google_chat_webhook' bindings."),
        agent_name: z.string().optional()
          .describe(
            "Agent name to list groups for. Required for user-scoped API keys. " +
            "For agent-scoped keys, defaults to the calling agent."
          ),
      }),
      execute: async (
        params: {
          channel_type: "telegram" | "slack" | "google_chat_webhook";
          agent_name?: string;
        },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        try {
          const agentName = getAgentName(authContext, params.agent_name);

          console.log(`[list_channel_groups] Listing ${params.channel_type} groups for ${agentName}`);

          if (params.channel_type === "telegram") {
            const groups = await apiClient.listTelegramGroups(agentName);

            // Filter to active groups only and format response
            const activeGroups = groups
              .filter(g => g.is_active)
              .map(g => ({
                channel_type: "telegram",
                chat_id: g.chat_id,
                chat_title: g.chat_title || "Unnamed Group",
                chat_type: g.chat_type,
                trigger_mode: g.trigger_mode,
                // ent#600: whether tagged turns see the group's recent conversation
                // (all_messages / tagged_only / unconfirmed / off)
                context_status: g.context_status,
              }));

            return JSON.stringify({
              success: true,
              agent_name: agentName,
              channel_type: params.channel_type,
              groups: activeGroups,
              count: activeGroups.length,
            }, null, 2);
          }

          if (params.channel_type === "google_chat_webhook") {
            const result = await apiClient.listGoogleChatWebhookTargets(agentName);
            const groups = result.webhooks.map(w => ({
              channel_type: "google_chat_webhook",
              chat_id: w.name,
              chat_title: w.space,
              message_prefix: w.message_prefix,
              requires_approval: Boolean(w.requires_approval),
              one_way: true,
              // GCHAT-QUIET: a binding with quiet hours says whether it is quiet now and when it opens.
              ...(w.quiet_hours ? { quiet_hours: w.quiet_hours, quiet_now: Boolean(w.quiet_now), opens_at: w.opens_at ?? null } : {}),
            }));

            return JSON.stringify({
              success: true,
              agent_name: agentName,
              channel_type: params.channel_type,
              groups,
              count: groups.length,
            }, null, 2);
          }

          if (params.channel_type === "slack") {
            const result = await apiClient.listSlackChannels(agentName);
            const groups = result.channels.map(c => ({
              channel_type: "slack",
              chat_id: c.channel_id,
              chat_title: c.channel_name || "Unnamed Channel",
              workspace_name: c.workspace_name,
              is_dm_default: c.is_dm_default,
            }));

            return JSON.stringify({
              success: true,
              agent_name: agentName,
              channel_type: params.channel_type,
              groups,
              count: groups.length,
            }, null, 2);
          }

          return JSON.stringify({
            success: false,
            error: `Unsupported channel type: ${params.channel_type}`,
          }, null, 2);
        } catch (error) {
          const errorMessage = error instanceof Error ? error.message : String(error);
          console.error(`[list_channel_groups] Error: ${errorMessage}`);
          return JSON.stringify({
            success: false,
            error: errorMessage,
          }, null, 2);
        }
      },
    },

    // ========================================================================
    // send_group_message - Send a proactive message to a group
    // ========================================================================
    sendGroupMessage: {
      name: "send_group_message",
      description:
        "Send a proactive message to a channel group (Telegram group, Slack channel, Google Chat webhook). " +
        "Use this to broadcast updates, alerts, or information to groups you're connected to. " +
        "Rate limited to prevent spam: 10 messages/hour/group, 100 messages/hour/agent. " +
        "Google Chat webhooks are one-way: thread_ts is the thread key (same key, same thread); " +
        "when a person must answer, raise the operator-queue item first and pass its id as " +
        "answer_item_id so the post carries an 'Answer in Trinity' button to that item." +
        INTENT_KEY_TEACHING,
      parameters: z.object({
        channel_type: z.enum(["telegram", "slack", "google_chat_webhook"])
          .describe("Channel type: 'telegram' group, 'slack' channel, or 'google_chat_webhook' binding."),
        chat_id: z.string()
          .describe("The group/channel ID to send the message to. Get this from list_channel_groups."),
        message: z.string().max(4096)
          .describe("Message text to send (max 4096 characters). Telegram supports HTML; Slack supports mrkdwn."),
        thread_ts: z.string().max(128).optional()
          .describe(
            "Slack: post in an existing thread (the parent message's ts). Google Chat webhook: the thread key " +
            "(letters, digits, . _ : @ -; reuse it to keep posting in one thread). Ignored for Telegram."
          ),
        answer_item_id: z.string().max(200).optional()
          .describe(
            "Google Chat webhook only: a PENDING operator-queue item of this agent that needs a person. " +
            "The post becomes a card with an 'Answer in Trinity' button linking straight to that item."
          ),
        run_execution_id: z.string().max(200).optional()
          .describe("Google Chat webhook only: a run of this agent to link with an 'Open in Trinity' button."),
        priority: z.enum(["low", "medium", "high", "critical"]).optional()
          .describe(
            "Google Chat webhook only: how urgent the post is. A binding with quiet hours posts only " +
            "at-or-above its bypass priority (usually critical) outside its window; anything else comes back " +
            "held_quiet_hours with opens_at: hold it and send it then. Omitted counts as below every bypass."
          ),
        card: googleChatCardSchema.optional()
          .describe(
            "Google Chat webhook only: post a styled card instead of bare text (kind alert, digest or resolved). " +
            "message is then the short notification line, e.g. 'P1 <agent>: <title>'. Buttons (links) must open " +
            "pages of this Trinity. Set test: true for a test post. Not combined with answer_item_id or run_execution_id."
          ),
        agent_name: z.string().optional()
          .describe(
            "Agent name to send as. Required for user-scoped API keys. " +
            "For agent-scoped keys, defaults to the calling agent."
          ),
        ...intentKeyParams,
      }),
      execute: async (
        params: {
          channel_type: "telegram" | "slack" | "google_chat_webhook";
          chat_id: string;
          message: string;
          thread_ts?: string;
          answer_item_id?: string;
          run_execution_id?: string;
          priority?: "low" | "medium" | "high" | "critical";
          card?: GoogleChatCard;
          agent_name?: string;
        } & IntentKeyParams,
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Validate message
        if (!params.message || params.message.trim().length === 0) {
          return JSON.stringify({
            success: false,
            error: "Message cannot be empty",
          }, null, 2);
        }

        if (params.message.length > 4096) {
          return JSON.stringify({
            success: false,
            error: "Message exceeds 4096 character limit",
          }, null, 2);
        }

        try {
          const agentName = getAgentName(authContext, params.agent_name);
          // Keyless → no intent fields, so the request body is unchanged (ent#665).
          const intent = params.idempotency_key ? {
            idempotency_key: params.idempotency_key,
            idempotency_ttl: params.idempotency_ttl,
            execution_id: resolveExecutionId(authContext, undefined),
          } : undefined;

          console.log(
            `[send_group_message] Sending to ${params.channel_type} group ${params.chat_id} ` +
            `as ${agentName} (${params.message.length} chars)`
          );

          if (params.channel_type === "telegram") {
            const result = await apiClient.sendTelegramGroupMessage(
              agentName,
              params.chat_id,
              params.message.trim(),
              intent
            );

            return JSON.stringify({
              success: result.ok,
              agent_name: agentName,
              channel_type: params.channel_type,
              chat_id: result.chat_id,
              group_title: result.group_title,
              message_id: result.message_id,
              ...intentResultFields(result as Record<string, unknown>),
            }, null, 2);
          }

          if (params.channel_type === "google_chat_webhook") {
            const result = await apiClient.sendGoogleChatWebhookMessage(
              agentName,
              params.chat_id,
              params.message.trim(),
              {
                thread_key: params.thread_ts,
                answer_item_id: params.answer_item_id,
                run_execution_id: params.run_execution_id,
                card: params.card,
                priority: params.priority,
              },
              intent
            );

            return JSON.stringify({
              // A suppressed post (ent#665) is a successful call that sent nothing.
              // A held post (GCHAT-APPROVAL) is a successful call that waits for a person.
              success: result.sent || Boolean(result.held) || Boolean(result.suppressed_by),
              agent_name: agentName,
              channel_type: params.channel_type,
              chat_id: params.chat_id,
              group_title: result.space,
              thread_ts: result.thread_key,
              ...(result.held ? {
                held: true, status: result.status, ask_id: result.ask_id,
                note: "Held for approval: a person approves it in Trinity before it is posted, exactly once.",
              } : {}),
              ...intentResultFields(result as Record<string, unknown>),
            }, null, 2);
          }

          if (params.channel_type === "slack") {
            const result = await apiClient.sendSlackChannelMessage(
              agentName,
              params.chat_id,
              params.message.trim(),
              params.thread_ts,
              intent
            );

            return JSON.stringify({
              // A suppressed post (ent#665) is a successful call that sent nothing.
              success: result.sent || Boolean(result.suppressed_by),
              agent_name: agentName,
              channel_type: params.channel_type,
              chat_id: result.channel_id,
              group_title: result.channel_name,
              thread_ts: result.thread_ts,
              ...intentResultFields(result as Record<string, unknown>),
            }, null, 2);
          }

          return JSON.stringify({
            success: false,
            error: `Unsupported channel type: ${params.channel_type}`,
          }, null, 2);
        } catch (error) {
          const errorMessage = error instanceof Error ? error.message : String(error);
          console.error(`[send_group_message] Error: ${errorMessage}`);

          // GCHAT-QUIET: the binding is in quiet hours. A result, not a failure to retry now:
          // the caller holds the post and sends it at opens_at.
          const quiet = quietHoursHold(error);
          if (quiet) {
            return JSON.stringify({
              success: false,
              held_quiet_hours: true,
              reason: "held_quiet_hours",
              chat_id: params.chat_id,
              opens_at: quiet.opens_at,
              retry_after_seconds: quiet.retry_after_seconds,
              error: quiet.message,
            }, null, 2);
          }

          // Parse rate limit errors
          if (errorMessage.includes("429") || errorMessage.includes("Rate limited")) {
            return JSON.stringify({
              success: false,
              error: "Rate limited. Please wait before sending more messages.",
              reason: "rate_limited",
              rate_limited: true,
            }, null, 2);
          }

          // ent#223: per-channel proactive consent refusal. Kept distinct from a
          // rate cap (429) and from "not bound" (404) so the agent can relay WHY
          // it could not post, instead of a generic failure the user can't act on.
          if (
            errorMessage.includes("proactive_not_allowed") ||
            errorMessage.includes("Proactive messages are not enabled")
          ) {
            return JSON.stringify({
              success: false,
              error: errorMessage,
              reason: "consent_required",
              consent_required: true,
              hint:
                "Proactive posting is off for this channel. The agent owner can enable " +
                "'Allow proactive messages' on the channel binding (agent → Channels → Slack). " +
                "Replying to a user's message does not require this.",
            }, null, 2);
          }

          if (errorMessage.includes("not bound") || errorMessage.includes("Channel not found")) {
            return JSON.stringify({
              success: false,
              error: errorMessage,
              reason: "not_bound",
              hint: "This agent has no binding for that channel — bind it first.",
            }, null, 2);
          }

          return JSON.stringify({
            success: false,
            error: errorMessage,
          }, null, 2);
        }
      },
    },
  };
}
