/**
 * The instance's built-in assistant, asked over MCP (trinity-enterprise#1424).
 *
 * One tool, `ask_trinity_assistant`: a license-blind proxy over the assistant's
 * own `/turn` and `/turn/continue` routes, with the caller's own key. Every
 * decision is the backend's: whether this key may ask at all (only the
 * instance owner's own user-scoped key, on an instance closed to the
 * internet), what the assistant may run, and what waits for the person. This
 * module only carries the message, follows the turn while it is working, and
 * reports what came back — a refusal AS ITSELF, an absent module as absent.
 *
 * Answers and proposals only: a change the assistant proposes is kept for the
 * person, who confirms it in the panel; nothing here can confirm one.
 *
 * Advertisement: user-scoped keys only (an allow-list, so an unknown or future
 * scope fails closed). An agent-scoped key never sees it.
 */

import { z } from "zod";
import { TrinityClient, ApiError } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { accessDenied, type DenyCallContext } from "../access.js";

export const ASSISTANT_SCOPES: ReadonlySet<string> = new Set(["user"]);
const canAccess = (auth: any): boolean => ASSISTANT_SCOPES.has(auth?.scope ?? "");

/** How long one call follows a working turn before handing back a conversation id. */
export const FOLLOW_MS = 240_000;
const MAX_STEPS = 40;

const BASE = "/api/enterprise/assistant";

type Ctx = { session?: McpAuthContext } & DenyCallContext;
type Answer = {
  status?: string;
  conversation_id?: string | null;
  text?: string;
  proposals?: unknown[];
  allowance?: unknown;
};

function detailOf(error: ApiError): unknown {
  try {
    const parsed = JSON.parse(error.body);
    return parsed && typeof parsed === "object" && "detail" in parsed ? parsed.detail : parsed;
  } catch {
    return error.body;
  }
}

/** A refusal, named: a plain-string 403 is the entitlement gate, a 404 an absent module. */
export function refusal(error: unknown): Record<string, unknown> {
  if (!(error instanceof ApiError)) {
    return { success: false, error: error instanceof Error ? error.message : String(error) };
  }
  const detail = detailOf(error);
  const flags: Record<string, unknown> = {};
  if (error.status === 404) flags.not_available = true;
  else if (error.status === 403 && typeof detail === "string" && /entitle|licen/i.test(detail)) flags.not_entitled = true;
  else if (error.status === 403) flags.not_allowed = true;
  return { success: false, status: error.status, error: detail, ...flags };
}

export function createAssistantTools(
  client: TrinityClient,
  requireApiKey: boolean,
  now: () => number = Date.now,
) {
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

  const deny = (context: Ctx | undefined): string | undefined => {
    const scope = context?.session?.scope;
    const permitted = scope === undefined ? !requireApiKey : ASSISTANT_SCOPES.has(scope);
    if (permitted) return undefined;
    return accessDenied(context, {
      success: false,
      error: "Access denied",
      reason: "only the instance owner's own user-scoped key may ask the assistant",
    });
  };

  return {
    ask_trinity_assistant: {
      name: "ask_trinity_assistant",
      description:
        "Ask this instance's built-in Trinity assistant something, as its owner: how to set something up, " +
        "what is going on with the agents, or to design and propose a change. Answers and proposals only: " +
        "a change it proposes waits in the owner's assistant panel until the owner confirms it there, and " +
        "the reply lists each one under `proposals`. Pass `conversation_id` from the last reply with a new " +
        "`message` to go on with the same conversation, or with no `message` to pick up a turn that was " +
        "still working (that uses no message). Each new `message` draws on the same message allowance as " +
        "the panel. Available only to the owner's own key while the instance is private.",
      parameters: z.object({
        message: z
          .string()
          .min(1)
          .max(8000)
          .optional()
          .describe("What to ask the assistant. Leave it out, with a conversation_id, to resume a working turn."),
        conversation_id: z
          .string()
          .max(64)
          .optional()
          .describe("The conversation_id from the assistant's last reply, to continue that conversation."),
      }),
      canAccess,
      execute: async (params: { message?: string; conversation_id?: string }, context?: Ctx) => {
        const denied = deny(context);
        if (denied) return denied;
        if (!params.message && !params.conversation_id) {
          return JSON.stringify({ success: false, error: "Pass a message, or a conversation_id to resume." }, null, 2);
        }
        const api = getClient(context?.session);
        const started = now();
        let answer: Answer;
        try {
          // No message: resume the conversation where it is. /turn/continue
          // carries no new message, so it is not counted against the allowance.
          answer = params.message
            ? await api.request<Answer>("POST", `${BASE}/turn`, {
                message: params.message,
                conversation_id: params.conversation_id ?? null,
              })
            : await api.request<Answer>("POST", `${BASE}/turn/continue`, {
                conversation_id: params.conversation_id,
              });
          const proposals: unknown[] = [...(answer.proposals ?? [])];
          const said: string[] = answer.text ? [answer.text] : [];
          let steps = 0;
          while (answer.status === "working" && answer.conversation_id && steps < MAX_STEPS) {
            if (now() - started > FOLLOW_MS) {
              return JSON.stringify({
                success: true,
                status: "working",
                conversation_id: answer.conversation_id,
                text: said.join("\n\n"),
                proposals,
                note: "Still working. Call again with this conversation_id and without a message to see where it got to; that uses no message.",
              }, null, 2);
            }
            steps += 1;
            answer = await api.request<Answer>("POST", `${BASE}/turn/continue`, {
              conversation_id: answer.conversation_id,
            });
            proposals.push(...(answer.proposals ?? []));
            if (answer.text) said.push(answer.text);
          }
          return JSON.stringify({
            success: answer.status !== "error",
            status: answer.status ?? "final",
            conversation_id: answer.conversation_id ?? null,
            text: said.join("\n\n"),
            proposals,
            allowance: answer.allowance ?? null,
          }, null, 2);
        } catch (e) {
          return JSON.stringify(refusal(e), null, 2);
        }
      },
    },
  };
}
