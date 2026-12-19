/**
 * Execution Query Tools (MCP-007)
 *
 * MCP tools for querying execution history, results, and agent activity.
 * Enables async polling pattern: chat_with_agent(parallel=true, async=true) -> get_execution_result(agent_name, execution_id)
 */

import { z } from "zod";
import { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { accessDenied } from "../access.js";
import { ApiError } from "../client.js";
import { toolFailed } from "../audit.js";
import { NARROWED_DESCRIPTION, narrowedField, readNarrowing } from "../read-narrowing.js";

/**
 * #2958: `compact_metadata` is stored as a JSON string. Parse it for the
 * caller; a malformed value degrades to null rather than failing the read.
 */
function parseCompactMetadata(raw: string | null | undefined): unknown {
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

/**
 * #4281: a run restricted by its own schedule's creator is stamped
 * `turn_integrity.restricted_turn`. `turn_integrity` is a JSON string; only
 * that key is shown, and only when the run carries it (absent, never null).
 */
function restrictedTurnField(raw: string | null | undefined): { restricted_turn?: unknown } {
  const parsed = parseCompactMetadata(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
  const stamp = (parsed as Record<string, unknown>).restricted_turn;
  return stamp && typeof stamp === "object" ? { restricted_turn: stamp } : {};
}

/**
 * trinity-enterprise#978: under a narrowed view, "not found" covers a run that
 * exists but is outside the view. The backend answers both the same on purpose;
 * the tool returns that answer with the reason instead of a bare API error.
 */
function isNarrowedNotFound(e: unknown): boolean {
  return e instanceof ApiError && e.status === 404 && readNarrowing() !== undefined;
}

/**
 * Create execution query tools with the given client
 * @param client - Base Trinity client (provides base URL, no auth when requireApiKey=true)
 * @param requireApiKey - Whether API key authentication is enabled
 */
export function createExecutionTools(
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

  /** Scopes that may use `search_executions` (ent#653) — the system agent and
   *  user-scoped (human/ops) keys. An allow-list, never a deny-check. */
  const SEARCH_SCOPES: ReadonlySet<string> = new Set(["system", "user"]);

  /**
   * Check if agent-scoped key can access target agent for read operations.
   * Execution queries are always read-only.
   */
  const checkAgentAccess = async (
    apiClient: TrinityClient,
    authContext: McpAuthContext | undefined,
    targetAgent: string
  ): Promise<{ allowed: boolean; reason?: string }> => {
    if (authContext?.scope === "system") {
      return { allowed: true };
    }

    if (authContext?.scope !== "agent" || !authContext?.agentName) {
      return { allowed: true };
    }

    const callerAgentName = authContext.agentName;

    if (targetAgent === callerAgentName) {
      return { allowed: true };
    }

    const permittedAgents = await apiClient.getPermittedAgents(callerAgentName);
    if (!permittedAgents.includes(targetAgent)) {
      return {
        allowed: false,
        reason: `Agent '${callerAgentName}' does not have permission to access '${targetAgent}'`,
      };
    }

    return { allowed: true };
  };

  return {
    // ========================================================================
    // list_recent_executions - List recent executions for an agent
    // ========================================================================
    listRecentExecutions: {
      name: "list_recent_executions",
      description:
        "List recent executions for an agent across all trigger types (schedule, manual, MCP, chat). " +
        "Returns execution summaries with status, timing, cost, and context usage. " +
        "Use this to check what tasks ran recently or to find an execution_id for get_execution_result. " +
        NARROWED_DESCRIPTION + " " +
        "Access control: agents can only list executions on self or permitted agents.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent to list executions for"),
        limit: z
          .number()
          .optional()
          .default(20)
          .describe("Maximum number of executions to return (default: 20, max: 100)"),
        status: z
          .string()
          .optional()
          .describe("Filter by status: pending, running, success, failed, cancelled"),
      }),
      execute: async (
        { agent_name, limit = 20, status }: { agent_name: string; limit?: number; status?: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);
        if (!accessCheck.allowed) {
          console.log(`[list_recent_executions] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        const effectiveLimit = Math.min(Math.max(1, limit), 100);
        const executions = await apiClient.getAgentExecutions(agent_name, effectiveLimit);

        // Client-side status filter (backend doesn't support it on this endpoint)
        const filtered = status
          ? executions.filter(e => e.status === status)
          : executions;

        console.log(`[list_recent_executions] Retrieved ${filtered.length} executions for agent '${agent_name}'${status ? ` (status=${status})` : ""}`);

        return JSON.stringify({
          agent_name,
          execution_count: filtered.length,
          executions: filtered,
          ...narrowedField(),
        }, null, 2);
      },
    },

    // ========================================================================
    // get_execution_result - Get details and result of a specific execution
    // ========================================================================
    getExecutionResult: {
      name: "get_execution_result",
      description:
        "Get the full result of a specific execution including response text, cost, and status. " +
        "Use this to poll for results after chat_with_agent(async=true, parallel=true) returns an execution_id. " +
        "Optionally include the full execution transcript (tool calls, thinking, responses). " +
        "A long `duration_ms` with a non-null `compact_metadata` is a one-off context auto-compaction " +
        "(its trigger, pre/post tokens and duration), not a degraded agent. " +
        "`restricted_turn` is present when the run was held to a shared person's access by the schedule " +
        "that started it (no shell commands, no tools the owner added). " +
        NARROWED_DESCRIPTION + " A run outside that view answers `error: \"Execution not found\"` with `narrowed`; " +
        "your own turn's run and a run that turn started stay readable, and in a person's own chat, Session tab " +
        "or Workspace a run you started for that person in an earlier turn reads as its result only (no log, " +
        "transcript, message or cost). " +
        "Access control: agents can only view executions on self or permitted agents.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent that ran the execution"),
        execution_id: z.string().describe("Execution ID to retrieve (returned by async chat_with_agent or list_recent_executions)"),
        include_log: z
          .boolean()
          .optional()
          .default(false)
          .describe("Include full execution transcript/log (can be large). Default: false"),
      }),
      execute: async (
        { agent_name, execution_id, include_log = false }: { agent_name: string; execution_id: string; include_log?: boolean },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);
        if (!accessCheck.allowed) {
          console.log(`[get_execution_result] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        let execution: Awaited<ReturnType<TrinityClient["getExecution"]>>;
        try {
          execution = await apiClient.getExecution(agent_name, execution_id);
        } catch (e) {
          if (!isNarrowedNotFound(e)) throw e;
          return toolFailed(
            context,
            { error: "Execution not found", agent_name, execution_id, ...narrowedField() },
            "HTTP 404: not found in a narrowed view"
          );
        }

        console.log(`[get_execution_result] Retrieved execution ${execution_id} for agent '${agent_name}' (status=${execution.status})`);

        const result: Record<string, unknown> = {
          execution_id: execution.id,
          agent_name: execution.agent_name,
          status: execution.status,
          message: execution.message,
          response: execution.response || null,
          error: execution.error || null,
          started_at: execution.started_at,
          completed_at: execution.completed_at || null,
          duration_ms: execution.duration_ms || null,
          triggered_by: execution.triggered_by,
          cost: execution.cost || null,
          context_used: execution.context_used || null,
          context_max: execution.context_max || null,
          model_used: execution.model_used || null,
          compact_metadata: parseCompactMetadata(execution.compact_metadata),
          ...restrictedTurnField(execution.turn_integrity),
          // ent#1105: only when the platform attributed the run to a project
          // this reader may see; absent otherwise (never a null placeholder).
          ...(execution.project_id ? { project_id: execution.project_id } : {}),
          ...narrowedField(),
        };

        if (include_log) {
          try {
            const logData = await apiClient.getExecutionLog(agent_name, execution_id);
            result.execution_log = logData.log;
          } catch (e) {
            result.execution_log = null;
            result.log_error = `Failed to retrieve log: ${e instanceof Error ? e.message : String(e)}`;
          }
        }

        return JSON.stringify(result, null, 2);
      },
    },

    // ========================================================================
    // cancel_execution - End one run; the agent keeps running (ent#1480)
    // ========================================================================
    cancelExecution: {
      name: "cancel_execution",
      description:
        "End ONE run on an agent by its execution_id: a running run is stopped, a queued run that has not " +
        "started, or a scheduled run waiting on its retry, is withdrawn (its retry will not run). The run ends `cancelled`; the agent keeps running and its other runs are " +
        "untouched — use this instead of stop_agent when one run is stuck. The answer says what was ended and " +
        "reads the run back (`status`, `still_running`), or names why nothing was ended: `already_finished`, " +
        "`not_endable` (it still reads live but there was nothing here to end — e.g. its retry already started as " +
        "another run), `not_found` (no such run, another agent's, or not one you may end), `agent_not_running`. " +
        "Find the id with list_recent_executions(status=\"running\"). " +
        "Access: a person who can manage the agent ends any of its runs; a person it is shared with ends only " +
        "turns they started; an agent key only on itself or an agent it spawned.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent the run is on"),
        execution_id: z.string().describe("The run to end (from list_recent_executions or a chat_with_agent receipt)"),
      }),
      execute: async (
        { agent_name, execution_id }: { agent_name: string; execution_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const apiClient = getClient(context?.session);

        // The row as it reads now; null when it is not readable (unknown, foreign or not yours).
        const readBack = async (): Promise<{ status: string; completed_at?: string | null } | null> => {
          try {
            const row = await apiClient.getExecution(agent_name, execution_id);
            return { status: row.status, completed_at: row.completed_at ?? null };
          } catch (e) {
            if (e instanceof ApiError && e.status === 404) return null;
            throw e;
          }
        };
        // The real in-flight statuses (models.TaskExecutionStatus): a scheduled run
        // waiting on its retry is `pending_retry` and will run again.
        const LIVE = new Set(["running", "queued", "pending_retry"]);

        let outcome: string | undefined;
        try {
          const res = await apiClient.terminateExecution(agent_name, execution_id);
          outcome = typeof res?.status === "string" ? res.status : undefined;
        } catch (e) {
          if (!(e instanceof ApiError)) throw e;
          // #5129: the backend refused (e.g. an agent key with only a "may call" edge).
          // The read-back would still admit such a caller and show the run live, so
          // answer the refusal itself rather than "nothing here to end".
          const refused = e.status === 404 && e.refusalReason === "not_yours";
          if (e.status === 404 && !refused) {
            // The agent no longer knows the run: either it already finished (readable,
            // terminal) or it is not a run this caller may end. Read back to tell them apart.
            const row = await readBack();
            if (row && LIVE.has(row.status)) {
              // Readable and still live, yet nothing here to end (e.g. its retry was
              // already started as another run). Never "already finished".
              return toolFailed(context, {
                ended: false, reason: "not_endable", agent_name, execution_id, status: row.status,
                message:
                  `Run ${execution_id} on '${agent_name}' still reads ${row.status}, but there was nothing here to ` +
                  `end` + (row.status === "pending_retry"
                    ? ` — its retry has already started as another run; find it with list_recent_executions and end that one.`
                    : `.`) + ` Nothing was ended.`,
              }, "not_endable");
            }
            if (row) {
              return toolFailed(context, {
                ended: false, reason: "already_finished", agent_name, execution_id,
                status: row.status, completed_at: row.completed_at,
                message: `Run ${execution_id} on '${agent_name}' had already finished (${row.status}); nothing was ended.`,
              }, "already_finished");
            }
          }
          if (e.status === 404) {
            return toolFailed(context, {
              ended: false, reason: "not_found", agent_name, execution_id,
              message:
                `No run ${execution_id} on '${agent_name}' that you may end — it does not exist, belongs to ` +
                `another agent, or is not yours. Nothing was ended.`,
            }, "HTTP 404: not found");
          }
          if (e.status === 503) {
            // A row orphaned on a stopped agent can still read `running`: say the run
            // could not be ended, never that there is no run.
            const row = await readBack();
            const status = row?.status ?? null;
            return toolFailed(context, {
              ended: false, reason: "agent_not_running", agent_name, execution_id, status,
              message:
                `'${agent_name}' is not running, so run ${execution_id} could not be ended` +
                (status ? `; it still reads ${status}` : "") + `. Nothing was ended.`,
            }, "HTTP 503: agent not running");
          }
          return toolFailed(context, {
            ended: false, reason: "failed", agent_name, execution_id, http_status: e.status,
            message: `Ending run ${execution_id} on '${agent_name}' failed: ${e.message}`,
          }, `HTTP ${e.status}`);
        }

        const row = await readBack();
        const status = row?.status ?? null;
        if (outcome === "already_finished" && status === "pending_retry") {
          return toolFailed(context, {
            ended: false, reason: "not_endable", agent_name, execution_id, status,
            message:
              `Run ${execution_id} on '${agent_name}' still reads pending_retry — its retry has already started as ` +
              `another run; find it with list_recent_executions and end that one. Nothing was ended.`,
          }, "not_endable");
        }
        if (outcome === "already_finished") {
          return toolFailed(context, {
            ended: false, reason: "already_finished", agent_name, execution_id, status,
            message: `Run ${execution_id} on '${agent_name}' had already finished${status ? ` (${status})` : ""}; nothing was ended.`,
          }, "already_finished");
        }
        const stillRunning = status !== null && LIVE.has(status);
        const withdrawn = outcome === "cancelled_while_queued" || outcome === "cancelled_while_parked";
        const retryWithdrawn = outcome === "cancelled_pending_retry";
        console.log(`[cancel_execution] ${agent_name}/${execution_id}: ${outcome} (read back: ${status})`);
        return JSON.stringify({
          ended: true,
          outcome: outcome ?? null,
          agent_name,
          execution_id,
          status,
          still_running: stillRunning,
          agent_keeps_running: true,
          message:
            (retryWithdrawn
              ? `Ended run ${execution_id} on '${agent_name}' while it waited to retry; its retry will not run.`
              : withdrawn
              ? `Withdrew run ${execution_id} on '${agent_name}'; it had not started.`
              : `Ended run ${execution_id} on '${agent_name}'.`) +
            (stillRunning
              ? ` It still reads ${status} — read it again with get_execution_result before saying it stopped.`
              : ` It now reads ${status ?? "unreadable"}. The agent keeps running.`),
        }, null, 2);
      },
    },

    // ========================================================================
    // get_fan_out_result - Poll a fan-out batch (#2670)
    // ========================================================================
    getFanOutResult: {
      name: "get_fan_out_result",
      description:
        "Get the aggregate status and per-task results of a fan-out batch. " +
        "Use this to poll after fan_out returns {status: 'fan_out_timeout', fan_out_id} — " +
        "the batch is still running and this is the only way to reach it. " +
        "\n\n**Batch status:** `running` while any subtask can still change, then " +
        "`completed` (all succeeded), `partial` (some did — fan-out is best-effort, so " +
        "this is a normal outcome, not an error) or `failed` (none did). " +
        "\n\n**Per-task status** is the execution status (`queued`, `running`, `success`, " +
        "`failed`, …), so a subtask waiting for a slot is distinguishable from one that ran. " +
        "\n\nAccess control: agents can only read batches on self or permitted agents. " +
        "An unknown fan_out_id, one belonging to another agent, and a malformed one are " +
        "the same 'not found'. " + NARROWED_DESCRIPTION +
        " A batch outside that view answers `error: \"Fan-out not found\"` with `narrowed`; " +
        "a batch your own turn started stays readable.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent that ran the fan-out"),
        fan_out_id: z
          .string()
          .describe("Batch ID (returned by fan_out, or carried on a fan_out_timeout receipt)"),
      }),
      execute: async (
        { agent_name, fan_out_id }: { agent_name: string; fan_out_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Same gate as `get_execution_result` beside it: an agent-scoped key
        // reaches `{self} ∪ permitted` and nothing else. The backend's own
        // `get_authorized_agent` is the boundary; this is the MCP-layer
        // narrowing an agent key needs on top of it (Invariant #13 / #1104).
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);
        if (!accessCheck.allowed) {
          console.log(`[get_fan_out_result] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        let batch: Awaited<ReturnType<TrinityClient["getFanOutResult"]>>;
        try {
          batch = await apiClient.getFanOutResult(agent_name, fan_out_id);
        } catch (e) {
          if (!isNarrowedNotFound(e)) throw e;
          return toolFailed(
            context,
            { error: "Fan-out not found", agent_name, fan_out_id, ...narrowedField() },
            "HTTP 404: not found in a narrowed view"
          );
        }
        console.log(
          `[get_fan_out_result] ${agent_name}/${fan_out_id}: ${batch.status} ` +
          `(${batch.completed}/${batch.total} done, ${batch.running} running)`
        );
        return JSON.stringify({ ...batch, ...narrowedField() }, null, 2);
      },
    },

    // ========================================================================
    // get_agent_activity_summary - High-level activity summary for monitoring
    // ========================================================================
    getAgentActivitySummary: {
      name: "get_agent_activity_summary",
      description:
        "Get a high-level activity summary for an agent over a time window. " +
        "Returns counts of activities by type and state (e.g., 5 chat_start completed, 2 schedule_start failed). " +
        "Useful for monitoring agents, checking if scheduled tasks ran, and building dashboards. " +
        NARROWED_DESCRIPTION + " " +
        "Access control: agents can only view activity for self or permitted agents.",
      parameters: z.object({
        agent_name: z
          .string()
          .optional()
          .describe("Agent name to summarize. If omitted, returns activity across all accessible agents."),
        hours: z
          .number()
          .optional()
          .default(24)
          .describe("Number of hours to look back (default: 24, max: 168 = 7 days)"),
      }),
      execute: async (
        { agent_name, hours = 24 }: { agent_name?: string; hours?: number },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // If agent_name is specified, check access
        if (agent_name) {
          const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);
          if (!accessCheck.allowed) {
            console.log(`[get_agent_activity_summary] Access denied: ${accessCheck.reason}`);
            return accessDenied(context, {
              error: "Access denied",
              reason: accessCheck.reason,
            });
          }
        }

        const effectiveHours = Math.min(Math.max(1, hours), 168);
        const startTime = new Date(Date.now() - effectiveHours * 60 * 60 * 1000).toISOString();

        const timeline = await apiClient.getActivityTimeline({
          start_time: startTime,
          limit: 500,
        });

        // Filter to specific agent if requested
        const activities = agent_name
          ? timeline.activities.filter(a => a.agent_name === agent_name)
          : timeline.activities;

        // Aggregate by type and state
        const byType: Record<string, Record<string, number>> = {};
        const byAgent: Record<string, number> = {};

        for (const activity of activities) {
          const type = activity.activity_type;
          const state = activity.activity_state;

          if (!byType[type]) byType[type] = {};
          byType[type][state] = (byType[type][state] || 0) + 1;

          byAgent[activity.agent_name] = (byAgent[activity.agent_name] || 0) + 1;
        }

        console.log(`[get_agent_activity_summary] Summarized ${activities.length} activities${agent_name ? ` for '${agent_name}'` : ""} over ${effectiveHours}h`);

        return JSON.stringify({
          agent_name: agent_name || "all",
          hours: effectiveHours,
          total_activities: activities.length,
          by_type: byType,
          by_agent: agent_name ? undefined : byAgent,
          ...narrowedField(),
        }, null, 2);
      },
    },

    // ========================================================================
    // search_executions - grep the execution corpus (enterprise, ent#653)
    // ========================================================================
    searchExecutions: {
      name: "search_executions",
      description:
        "Search past executions across the agents you can access — a case-insensitive grep over the task " +
        "prompt (message), the agent's response and the error text. mode=substring (default) matches the " +
        "literal query; mode=regex matches a POSIX regular expression (PostgreSQL only; no inline flags — " +
        "matching is already case-insensitive). Returns bounded excerpts around each match, never full " +
        "bodies: use get_execution_result(agent_name, execution_id) for the full row. " +
        "Requires the enterprise execution-search module; answers available=false where it is absent. " +
        "Access: the system agent and user-scoped keys only — agent-scoped keys are refused.",
      parameters: z.object({
        query: z.string().min(1).max(200).describe("Substring to find (case-insensitive; % and _ are literal) — or, with mode=regex, a POSIX regular expression"),
        mode: z
          .enum(["substring", "regex"])
          .optional()
          .default("substring")
          .describe("substring (literal) | regex (POSIX ARE, PostgreSQL only)"),
        agents: z
          .array(z.string())
          .max(50)
          .optional()
          .describe("Scope to these agents (default: every agent you can access)"),
        fields: z
          .array(z.enum(["message", "response", "error"]))
          .optional()
          .describe("Which columns to search (default: message, response, error)"),
        status: z.string().optional().describe("Filter by status: running, queued, success, failed, error, cancelled, skipped"),
        triggered_by: z.string().optional().describe("Filter by trigger: schedule, manual, agent, mcp, chat, ..."),
        // Mirrors the backend's `_VALID_HOURS` (routers/executions.py); the
        // route 422s by name on anything else, so a drift here is loud, not silent.
        hours: z
          .union([z.literal(0), z.literal(1), z.literal(6), z.literal(24), z.literal(168), z.literal(720)])
          .optional()
          .default(24)
          .describe("Window in hours (0 = all-time). Only these values are accepted"),
        limit: z.number().int().min(1).max(100).optional().default(20),
        offset: z.number().int().min(0).optional().default(0),
        context: z.number().int().min(20).max(400).optional().default(120).describe("Excerpt radius in characters"),
      }),
      // ALLOW-LIST of the scopes that may see this tool (#848: never a deny-check —
      // a null or unknown principal must fail closed). Agent-scoped sessions never
      // have it advertised; the backend route refuses them regardless.
      canAccess: (auth: any) => SEARCH_SCOPES.has(auth?.scope ?? ""),
      execute: async (
        params: {
          query: string;
          mode?: "substring" | "regex";
          agents?: string[];
          fields?: Array<"message" | "response" | "error">;
          status?: string;
          triggered_by?: string;
          hours?: number;
          limit?: number;
          offset?: number;
          context?: number;
        },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        // Absent auth is only legitimate in dev mode (no API key required); a
        // present scope must be on the allow-list.
        const scope = authContext?.scope;
        const permitted = scope === undefined ? !requireApiKey : SEARCH_SCOPES.has(scope);
        if (!permitted) {
          console.log(`[search_executions] Access denied: scope '${scope ?? "none"}' is not system/user`);
          return accessDenied(context, {
            error: "Access denied",
            reason: "search_executions is available to the system agent and user-scoped keys only",
          });
        }

        const apiClient = getClient(authContext);
        try {
          const result = await apiClient.searchExecutions({
            query: params.query,
            mode: params.mode ?? "substring",
            agents: params.agents,
            fields: params.fields,
            status: params.status,
            triggered_by: params.triggered_by,
            hours: params.hours ?? 24,
            limit: params.limit ?? 20,
            offset: params.offset ?? 0,
            context: params.context ?? 120,
          });
          // The query text is deliberately not logged — a user hunting for a leaked
          // value would otherwise write it into the MCP server's log stream.
          console.log(`[search_executions] ${result.count} hit(s) over ${result.hours}h (${result.mode}; ${result.fields.join(",")})`);
          return JSON.stringify({ available: true, ...result }, null, 2);
        } catch (e) {
          // Honest, distinct status — an OSS build has no route (404) and an
          // unentitled or refused call is a 403; neither is "no results".
          if (e instanceof ApiError && (e.status === 404 || e.status === 403)) {
            return JSON.stringify({
              available: false,
              count: 0,
              hits: [],
              message:
                e.status === 404
                  ? "Execution search is not available on this platform."
                  : "Execution search is not enabled for this caller.",
              detail: e.body,
            }, null, 2);
          }
          throw e;
        }
      },
    },
  };
}
