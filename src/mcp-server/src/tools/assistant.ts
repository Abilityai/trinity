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
 * trinity-enterprise#1427: the assistant carries out what it is asked. The
 * instance classes every change from its own map: small ones run at once; a big
 * one (creating, deleting or building agents, starting another agent's work,
 * sending a message, anything that cannot be undone) waits for the person's
 * code, mailed to the instance's admin as "Approve big changes by your agent".
 * The agent passes it in `code` (never `name`: the MCP audit row keeps a
 * parameter of that name), with the conversation id; the right code runs the
 * change that was held and opens 24 hours of big changes for this key. This
 * module never echoes the code and never decides anything about it.
 *
 * trinity-enterprise#1490: the same key sends feedback, an idea or a bug report to the makers of
 * Trinity in one call (`feedback`: kind, summary, details), posted to the assistant's
 * `/agent/feedback` route behind the same gate. The backend scrubs, limits and answers with a
 * reference; this module passes the answer through and never echoes the text.
 *
 * Advertisement: user-scoped keys only (an allow-list, so an unknown or future
 * scope fails closed). An agent-scoped key never sees it.
 */

import { z } from "zod";
import { TrinityClient, ApiError } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { accessDenied, type DenyCallContext } from "../access.js";
import { toolFailed } from "../audit.js";

export const ASSISTANT_SCOPES: ReadonlySet<string> = new Set(["user"]);
const canAccess = (auth: any): boolean => ASSISTANT_SCOPES.has(auth?.scope ?? "");

/** How long one call follows a working turn before handing back a conversation id. */
export const FOLLOW_MS = 240_000;

/** ent#1489: the instance's own line of where a working turn is ("Preparing the design: step 2 of 3"). */
function activityOf(answer: Answer): string[] | null {
  if (answer.status !== "working" || !Array.isArray(answer.activity)) return null;
  const lines = answer.activity.filter((a): a is string => typeof a === "string" && a.length > 0);
  return lines.length ? lines : null;
}
const MAX_STEPS = 40;

const BASE = "/api/enterprise/assistant";

type Ctx = { session?: McpAuthContext } & DenyCallContext;
type Feedback = { kind: "bug" | "idea" | "feedback"; summary: string; details?: string };
type Answer = {
  status?: string;
  conversation_id?: string | null;
  text?: string;
  activity?: unknown;
  allowance?: unknown;
  waiting_for_code?: unknown;
  // ent#1486: the turn's own id, handed out with a working step on the owner's agent's path. Sent back on the
  // next continue, so a later step reads the message of this turn; a continue without it deletes nothing.
  turn?: string;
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
  // ent#1470: a refusal the assistant named (`{code, message}`) passes its code through. A 404 that
  // carries one (`conversation_not_found`) is the assistant answering, never an absent module.
  const code = detail && typeof detail === "object" && typeof (detail as any).code === "string"
    ? (detail as any).code : undefined;
  if (code) flags.code = code;
  if (error.status === 404 && !code) flags.not_available = true;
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
        "Ask this instance's built-in Trinity assistant to explain, build or change something, as its owner. " +
        "Some changes run at once and the rest wait for the owner's code; which is which is the instance's own " +
        "list, by tool: ask the assistant \"which changes need the code?\" and it answers from that list. A big " +
        "change waits until the owner approves big changes for the day, for example: creating, deleting or " +
        "building agents; any message or task to an agent, including asking it to rewrite its instructions; " +
        "a schedule (creating one, switching one on or off, moving its time, running it now); clearing a canvas; " +
        "sending a message; and anything that cannot be undone. " +
        "`status` says where the turn is: `final` (answered), `working` (still running; `activity` says where: call " +
        "again with the `conversation_id` and no `message`, which uses no message), `idle` (nothing is working in this " +
        "conversation: the text repeats its last answer, or says there is nothing to pick up; send a new `message` " +
        "to go on), `waiting_for_code` (a change asked for in " +
        "this conversation is held: nothing changed; a code was emailed to the instance's admin with the " +
        "subject \"Approve big changes by your agent\"), or `limit` (the allowance is used up). While any change " +
        "of this key waits, `waiting_for_code` holds `code_sent_at`, `expires_at` and the `conversation_id` " +
        "holding it; else null. Ask the owner for that code (like ABCD-EFGH) and pass " +
        "it in `code` with the `conversation_id`; the waiting change then runs, and big changes by this key need " +
        "no code for 24 hours. Never ask for or pass a six-digit sign-in code. Pass `conversation_id` with a new " +
        "`message` to continue that conversation. A refusal has `success: false` and a `code`: " +
        "`conversation_not_found` (none under this key), or what the owner's key " +
        "is missing (`external_mcp_off`, `not_private`, `not_granted`, ...). Each new `message` uses the " +
        "panel's allowance. Pass `feedback` alone to send Trinity's makers a bug, idea or feedback (answers a " +
        "`reference`). Only the owner's own key, while the instance is private.",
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
        code: z
          .string()
          .max(32)
          .optional()
          .describe(
            "Only the code from the email \"Approve big changes by your agent\" (like ABCD-EFGH), with the " +
            "conversation_id and no message. Never a six-digit sign-in code.",
          ),
        feedback: z
          .object({
            kind: z.enum(["bug", "idea", "feedback"]).describe("bug, idea or feedback."),
            summary: z.string().min(1).max(20000).describe("One line: what is wrong, or what you want. At most 200 characters."),
            details: z.string().max(100000).optional().describe("What happened, how to see it again, what you expected. At most 4000 characters."),
          })
          .optional()
          .describe(
            "A bug report, an idea or feedback for the makers of Trinity, sent alone (no message, no code; a " +
            "conversation_id is recorded with it). A small change: nothing on the instance changes and no message " +
            "is used. The answer says it was `received` and gives a `reference` (like FB-ABCD2345) the owner can " +
            "quote; an identical report within a day is stored once (`duplicate: true`, the first reference). " +
            "Secrets are removed before it leaves; the text is never echoed. Refusal codes: `feedback_too_long`, " +
            "`feedback_daily_cap`, `do_not_track` (DO_NOT_TRACK is set: nothing leaves the instance).",
          ),
      }),
      canAccess,
      execute: async (
        params: { message?: string; conversation_id?: string; code?: string; feedback?: Feedback },
        context?: Ctx,
      ) => {
        const denied = deny(context);
        if (denied) return denied;
        if (params.feedback !== undefined) {
          if (params.message || params.code !== undefined) {
            // Nothing is sent: feedback goes alone, never inside a turn.
            return JSON.stringify({
              success: false,
              error: "Send feedback alone: pass `feedback` with no message and no code.",
            }, null, 2);
          }
          try {
            const answer = await getClient(context?.session).request<Record<string, unknown>>(
              "POST", `${BASE}/agent/feedback`, {
                ...params.feedback,
                ...(params.conversation_id ? { conversation_id: params.conversation_id } : {}),
              });
            return JSON.stringify({ success: true, ...answer }, null, 2);
          } catch (e) {
            return toolFailed(context, refusal(e));
          }
        }
        if (params.code !== undefined && (params.message || !params.conversation_id)) {
          // Nothing is sent: a code goes alone, with the conversation it was asked in.
          return JSON.stringify({
            success: false,
            error: "Pass the code with the conversation_id from the reply that asked for it, and no message.",
          }, null, 2);
        }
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
                ...(params.code !== undefined ? { code: params.code } : {}),
              });
          const said: string[] = answer.text ? [answer.text] : [];
          let steps = 0;
          while (answer.status === "working" && answer.conversation_id && steps < MAX_STEPS) {
            if (now() - started > FOLLOW_MS) {
              return JSON.stringify({
                success: true,
                status: "working",
                conversation_id: answer.conversation_id,
                text: said.join("\n\n"),
                activity: activityOf(answer),
                note: "Still working. Call again with this conversation_id and without a message to see where it got to; that uses no message.",
              }, null, 2);
            }
            steps += 1;
            answer = await api.request<Answer>("POST", `${BASE}/turn/continue`, {
              conversation_id: answer.conversation_id,
              ...(answer.turn ? { turn: answer.turn } : {}),
            });
            if (answer.text) said.push(answer.text);
          }
          return JSON.stringify({
            success: answer.status !== "error",
            status: answer.status ?? "final",
            conversation_id: answer.conversation_id ?? null,
            text: said.join("\n\n"),
            activity: activityOf(answer),
            waiting_for_code: answer.waiting_for_code ?? null,
            allowance: answer.allowance ?? null,
          }, null, 2);
        } catch (e) {
          return toolFailed(context, refusal(e));
        }
      },
    },
  };
}
