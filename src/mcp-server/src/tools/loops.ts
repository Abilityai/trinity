/**
 * Sequential Agent Loops (#740)
 *
 * Three MCP tools backing the `run_agent_loop` primitive:
 *   - run_agent_loop    — start a loop; returns loop_id immediately
 *   - get_loop_status   — poll a loop's status and per-run summaries
 *   - stop_loop         — graceful stop (current iteration finishes)
 *
 * Permission model (abilityai/trinity-enterprise#628 — verified, not assumed):
 *   - `run_agent_loop` is gated at REGISTRATION: its row in
 *     `TOOL_ACCESS_POLICY` (../access.ts) is `enforce:{param:"agent_name"}`, so
 *     `server.ts` runs `checkAgentEdge` on the target before this tool executes.
 *     An agent key reaches itself and its permitted targets; a user key is
 *     passed through and the backend decides.
 *   - `get_loop_status` / `stop_loop` are addressed by loop id, so the agent is
 *     known only after the resolve: they fetch the loop, gate on its
 *     `agent_name`, and withhold the payload on denial behind a compound
 *     uniform reason — the id is the caller's only input, and naming the agent
 *     would tell it whose loop that is.
 *   - The backend holds the same line one hop down: since
 *     abilityai/trinity-enterprise#629 an agent key reaches only itself, its
 *     edges and the agents it spawned (`dependencies.agent_may_reach`).
 */

import { z } from "zod";
import { ApiError, TrinityClient, depthRefusalFromError } from "../client.js";
import type { LoopStatus, McpAuthContext } from "../types.js";
import { accessDenied, checkAgentEdge, resolveClient } from "../access.js";
import type { DenyCallContext } from "../access.js";
import { toolFailed } from "../audit.js";

export function createLoopTools(
  client: TrinityClient,
  requireApiKey: boolean
) {
  const getClient = (authContext?: McpAuthContext): TrinityClient =>
    resolveClient(client, requireApiKey, authContext);

  const LOOP_DENIAL_HINT =
    "If you started this loop and your permission to its agent was removed since, ask the " +
    "agent's owner: the loop can be stopped from the Workspace (Loops) or with " +
    "POST /api/loops/{loop_id}/stop by a principal that can access the agent.";

  /**
   * The loop-id tools' gate. Returns the denial body, or null when the caller
   * may reach the loop's agent. Fail-closed: a payload without an agent name is
   * not a loop this layer can vouch for. The internal reason (which names the
   * agent) is logged and stamped on the admin-only audit row (#2807), never
   * returned — the caller supplied only an id.
   */
  const denyUnlessAccessible = async (
    context: DenyCallContext | undefined,
    apiClient: TrinityClient,
    authContext: McpAuthContext | undefined,
    loopId: string,
    loop: Partial<LoopStatus> | null | undefined
  ): Promise<string | null> => {
    const agentName = loop?.agent_name;
    const access =
      typeof agentName === "string" && agentName
        ? await checkAgentEdge(apiClient, authContext, agentName)
        : { allowed: false as const, reason: "loop payload carries no agent_name" };
    if (access.allowed) return null;
    return loopDenial(context, authContext, loopId, access.reason ?? "access denied");
  };

  /** The one uniform loop refusal; `internalReason` goes to the log and the audit row only. */
  const loopDenial = (
    context: DenyCallContext | undefined,
    authContext: McpAuthContext | undefined,
    loopId: string,
    internalReason: string
  ): string => {
    const caller = authContext?.agentName || authContext?.userId || "unknown";
    console.log(`[Access Denied] loop ${loopId}: ${caller}: ${internalReason}`);
    return accessDenied(
      context,
      {
        success: false,
        error: "Access denied",
        reason: `Loop '${loopId}' not found or not accessible`,
        hint: LOOP_DENIAL_HINT,
      },
      internalReason
    );
  };

  /**
   * The backend refused the loop READ itself (ent#629: an agent key reaches a
   * loop's agent only within its reach, checked before the payload is
   * returned). That is the same answer this layer's gate gives, so it gets the
   * same uniform body — never a raw `API error (403)`. A 404 (no such loop)
   * keeps the backend's own shape.
   */
  const deniedRead = (
    context: DenyCallContext | undefined,
    authContext: McpAuthContext | undefined,
    loopId: string,
    error: unknown
  ): string | null =>
    error instanceof ApiError && error.status === 403
      ? loopDenial(context, authContext, loopId, "backend refused the loop read (403)")
      : null;

  const resolveAgentName = (
    authContext: McpAuthContext | undefined,
    specifiedAgent?: string
  ): string => {
    if (specifiedAgent) return specifiedAgent;
    if (authContext?.scope === "agent" && authContext.agentName) {
      return authContext.agentName;
    }
    throw new Error(
      "agent_name is required. Use an agent-scoped MCP key or pass agent_name."
    );
  };

  return {
    // ========================================================================
    // run_agent_loop
    // ========================================================================
    runAgentLoop: {
      name: "run_agent_loop",
      description:
        "Run an agent task sequentially up to N times. Server-side loop " +
        "state — the caller receives a loop_id immediately and can " +
        "disconnect. Each iteration is bounded by the agent's configured " +
        "execution timeout (overridable per loop). The message template " +
        "supports `{{run}}` (1-indexed iteration) and " +
        "`{{previous_response}}` (last iteration's response, trailing " +
        "2000 chars). When `stop_signal` is set the loop exits early on " +
        "any iteration whose response contains that string (recommended " +
        "sentinel: `[[DONE]]`); when unset, the loop runs exactly " +
        "`max_runs` iterations. Use `get_loop_status` to poll and " +
        "`stop_loop` to request a graceful stop.",
      parameters: z.object({
        agent_name: z
          .string()
          .optional()
          .describe(
            "Target agent. Required for user-scoped keys; agent-scoped keys " +
              "default to the bound agent."
          ),
        message: z
          .string()
          .min(1)
          .max(100_000)
          .describe(
            "Task message. Supports `{{run}}` and `{{previous_response}}` substitutions."
          ),
        max_runs: z
          .number()
          .int()
          .min(1)
          .max(100)
          .describe("Hard ceiling on iterations (1–100)."),
        stop_signal: z
          .string()
          .max(200)
          .optional()
          .describe(
            "Optional string that, when present in any iteration's response, " +
              "exits the loop early. Recommended: `[[DONE]]`."
          ),
        delay_seconds: z
          .number()
          .int()
          .min(0)
          .max(3600)
          .optional()
          .describe("Pause between iterations in seconds (default 0)."),
        timeout_per_run: z
          .number()
          .int()
          .min(10)
          .max(7200)
          .optional()
          .describe(
            "Per-iteration timeout in seconds (defaults to agent's configured execution_timeout_seconds)."
          ),
        max_duration_seconds: z
          .number()
          .int()
          .min(1)
          .max(604_800)
          .optional()
          .describe(
            "Optional loop-level wall-clock deadline in seconds (1–604800 = up to 7 days). " +
              "Checked at each iteration boundary; an in-flight run is never killed mid-turn. " +
              "When the deadline passes the loop stops with stop_reason='deadline_exceeded'. " +
              "Must be >= timeout_per_run (or the agent's execution timeout when unset). " +
              "Omit for no time bound (max_runs still applies)."
          ),
        max_cost_usd: z
          .number()
          .gt(0)
          .optional()
          .describe(
            "Optional per-loop USD cost budget. Checked at each iteration boundary " +
              "(between runs) — the current run always finishes, so one run (including " +
              "the first) can overshoot. Runs reporting no cost count as 0 toward the " +
              "budget. When accumulated cost meets/exceeds the budget the loop stops " +
              "with stop_reason='budget_exhausted'. Omit for no budget (max_runs still applies)."
          ),
        no_progress_threshold: z
          .number()
          .int()
          .min(0)
          .refine((v) => v !== 1, "must be 0 (disabled) or >= 2")
          .optional()
          .describe(
            "Stop the loop after K consecutive runs that produce an identical " +
              "response (doom-loop / no-progress detection). 0 disables; default 3. " +
              "Detection is exact-hash on the normalized response text. Set 0 for " +
              "loops that legitimately repeat identical confirmations."
          ),
        on_failure: z
          .enum(["abort", "continue"])
          .optional()
          .describe(
            "Failure policy (default 'abort' = stop the whole loop on the first failed iteration). " +
              "'continue' tolerates a failed iteration and proceeds to the next, bounded by max_consecutive_failures."
          ),
        max_consecutive_failures: z
          .number()
          .int()
          .min(1)
          .max(100)
          .optional()
          .describe(
            "In 'continue' mode, abort the loop as failed after this many consecutive failed iterations (default 3)."
          ),
        model: z
          .string()
          .optional()
          .describe("Model override for every iteration (e.g., 'claude-opus-4-8', 'claude-sonnet-4-6'). If omitted, uses agent default."),
        allowed_tools: z
          .array(z.string())
          .optional()
          .describe("Tool restrictions applied to every iteration."),
      }),
      execute: async (
        params: {
          agent_name?: string;
          message: string;
          max_runs: number;
          stop_signal?: string;
          delay_seconds?: number;
          timeout_per_run?: number;
          max_duration_seconds?: number;
          max_cost_usd?: number;
          no_progress_threshold?: number;
          on_failure?: "abort" | "continue";
          max_consecutive_failures?: number;
          model?: string;
          allowed_tools?: string[];
        },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);
        const agentName = resolveAgentName(authContext, params.agent_name);

        console.log(
          `[run_agent_loop] agent=${agentName} max_runs=${params.max_runs} ` +
            `stop_signal=${params.stop_signal ? "set" : "unset"}`
        );

        try {
          const result = await apiClient.startAgentLoop(agentName, {
            message: params.message,
            max_runs: params.max_runs,
            stop_signal: params.stop_signal,
            delay_seconds: params.delay_seconds,
            timeout_per_run: params.timeout_per_run,
            max_duration_seconds: params.max_duration_seconds,
            max_cost_usd: params.max_cost_usd,
            no_progress_threshold: params.no_progress_threshold,
            on_failure: params.on_failure,
            max_consecutive_failures: params.max_consecutive_failures,
            model: params.model,
            allowed_tools: params.allowed_tools,
          });
          return JSON.stringify({ success: true, ...result }, null, 2);
        } catch (error) {
          // #2973: a chain-depth refusal is a result to stop on, not an error.
          const refusal = depthRefusalFromError(error, agentName);
          if (refusal) return toolFailed(context, { ...refusal });
          const msg = error instanceof Error ? error.message : String(error);
          console.error(`[run_agent_loop] error: ${msg}`);
          return JSON.stringify({ success: false, error: msg }, null, 2);
        }
      },
    },

    // ========================================================================
    // get_loop_status
    // ========================================================================
    getLoopStatus: {
      name: "get_loop_status",
      description:
        "Return the current status of a loop plus a per-run summary " +
        "(run_number, execution_id, status, response_preview, cost, " +
        "duration_ms) and the last full response. Caller must be the loop " +
        "initiator, the agent's owner, an admin, or have shared access.",
      parameters: z.object({
        loop_id: z.string().min(1).describe("ID returned by run_agent_loop."),
      }),
      execute: async (
        params: { loop_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);
        try {
          const loop = await apiClient.getLoopStatus(params.loop_id);
          const denial = await denyUnlessAccessible(context, apiClient, authContext, params.loop_id, loop);
          if (denial) return denial;
          return JSON.stringify({ success: true, ...loop }, null, 2);
        } catch (error) {
          const refused = deniedRead(context, authContext, params.loop_id, error);
          if (refused) return refused;
          const msg = error instanceof Error ? error.message : String(error);
          return JSON.stringify({ success: false, error: msg }, null, 2);
        }
      },
    },

    // ========================================================================
    // stop_loop
    // ========================================================================
    stopLoop: {
      name: "stop_loop",
      description:
        "Request a graceful stop of a running loop. The currently-executing " +
        "iteration finishes; subsequent iterations do not run. Returns " +
        "`stopping` if a runner was signaled, `already_done` if the loop " +
        "had already reached a terminal state.",
      parameters: z.object({
        loop_id: z.string().min(1).describe("ID of the loop to stop."),
      }),
      execute: async (
        params: { loop_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);
        // Resolve BEFORE the side effect: the POST is the thing being gated.
        let loop: LoopStatus;
        try {
          loop = await apiClient.getLoopStatus(params.loop_id);
        } catch (error) {
          const refused = deniedRead(context, authContext, params.loop_id, error);
          if (refused) return refused;
          const msg = error instanceof Error ? error.message : String(error);
          return JSON.stringify(
            {
              success: false,
              error:
                `Could not resolve loop '${params.loop_id}' before stopping it (${msg}); the stop was NOT sent. ` +
                `If it must stop now, use POST /api/loops/${params.loop_id}/stop or the Workspace (Loops).`,
            },
            null,
            2
          );
        }
        const denial = await denyUnlessAccessible(context, apiClient, authContext, params.loop_id, loop);
        if (denial) return denial;
        try {
          const result = await apiClient.stopAgentLoop(params.loop_id);
          return JSON.stringify({ success: true, ...result }, null, 2);
        } catch (error) {
          const msg = error instanceof Error ? error.message : String(error);
          return JSON.stringify({ success: false, error: msg }, null, 2);
        }
      },
    },
  };
}
