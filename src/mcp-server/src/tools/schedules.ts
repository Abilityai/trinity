/**
 * Schedule Management Tools
 *
 * MCP tools for managing agent schedules: list, create, get, update, delete, toggle, trigger, executions
 */

import { z } from "zod";
import { ApiError, TrinityClient, depthRefusalFromError } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { accessDenied, humanOnlyToolAccess, HUMAN_ONLY_WHO_MAY_CALL } from "../access.js";
import { NARROWED_DESCRIPTION, narrowedField, readNarrowing, triggeredRunNote } from "../read-narrowing.js";
import { toolFailed, toolUnsure } from "../audit.js";

/**
 * #4281: the `detail` the backend's trigger route sends on its running-lock 409
 * (`routers/schedules.py::trigger_schedule`, #1968). The lock is exactly
 * `{"detail": "<this>"}`; the same words in any other shape are not it. If the
 * backend ever rewords it, the lock degrades to a refusal that still carries
 * the backend's text, never to "poll for a run" on a refusal.
 */
const RUNNING_LOCK_DETAIL = "Schedule is already executing";

/**
 * #4281: a trigger 409's code and message, read defensively (this runs on an
 * error path). A coded refusal is `detail: {code, message}`; the lock and any
 * uncoded conflict are a plain string; a body that is not JSON is its own text.
 */
function triggerConflictDetail(body: string): { lock: boolean; code: string | null; message: string } {
  let detail: unknown;
  try {
    detail = (JSON.parse(body) as { detail?: unknown })?.detail;
  } catch {
    return { lock: false, code: null, message: body };
  }
  if (typeof detail === "string") {
    return { lock: detail === RUNNING_LOCK_DETAIL, code: null, message: detail };
  }
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const d = detail as { code?: unknown; message?: unknown };
    const code = typeof d.code === "string" && d.code ? d.code : null;
    const message = typeof d.message === "string" && d.message ? d.message : body;
    return { lock: false, code, message };
  }
  return { lock: false, code: null, message: body };
}

/**
 * Create schedule management tools with the given client
 * @param client - Base Trinity client (provides base URL, no auth when requireApiKey=true)
 * @param requireApiKey - Whether API key authentication is enabled
 */
/**
 * #4902: whether a schedule will fire, and when it will not, why. The backend
 * computes it on every schedule answer (`services/schedule_fire_state.py`):
 * the agent's autonomy being off holds every enabled schedule, and its
 * `next_run_at` is then null so it is never read as a coming run. Absent
 * fields (an older backend) stay absent rather than being guessed.
 */
function fireFields(row: {
  will_fire?: boolean | null;
  held_by?: string | null;
  will_fire_reason?: string | null;
}): Record<string, unknown> {
  if (row.will_fire === undefined) return {};
  return {
    will_fire: row.will_fire,
    held_by: row.held_by ?? null,
    will_fire_reason: row.will_fire_reason ?? null,
  };
}

/** The sentence every schedule tool's description carries (#4902). */
const FIRE_STATE_DESCRIPTION =
  "Every answer says whether the schedule will fire: `will_fire`, `held_by` and `will_fire_reason`, a plain sentence " +
  "with the next step. `held_by` names what holds it, in the order a fire meets it: `schedule_disabled`, " +
  "`autonomy_off` (the agent's owner can turn autonomy on with set_agent_autonomy), `sync_frozen` (its git sync is " +
  "failing and the owner froze schedules on that), `workspace_unreachable` (it delivers to a Workspace address that " +
  "can no longer reach the agent) or `agent_stopped` (start the agent with start_agent). A held schedule will not run " +
  "and its `next_run_at` is null; `will_fire: null` means it could not be worked out. Tell the user when a schedule is " +
  "held, and why. Not predicted, because they are decided at each fire: the companion readiness gate, the agent's own " +
  "pre-check, capacity, and the run itself failing. ";

export function createScheduleTools(
  client: TrinityClient,
  requireApiKey: boolean
) {
  /**
   * Get Trinity client with appropriate authentication
   * When requireApiKey is true, REQUIRES MCP API key from auth context
   * When requireApiKey is false, uses the base client (backward compatibility)
   */
  const getClient = (authContext?: McpAuthContext): TrinityClient => {
    if (requireApiKey) {
      // MCP API key is REQUIRED - no fallback
      if (!authContext?.mcpApiKey) {
        throw new Error("MCP API key authentication required but no API key found in request context");
      }
      // Create new client instance authenticated with user's MCP API key
      const userClient = new TrinityClient(client.getBaseUrl());
      userClient.setToken(authContext.mcpApiKey);
      return userClient;
    }
    // API key auth disabled - use base client (backward compatibility)
    return client;
  };

  /**
   * Check if agent-scoped key can access target agent for schedule operations
   * Agent-scoped keys can access: self, permitted agents (for read/toggle/trigger)
   * Agent-scoped keys CANNOT: create/update/delete schedules on OTHER agents
   */
  const checkAgentAccess = async (
    apiClient: TrinityClient,
    authContext: McpAuthContext | undefined,
    targetAgent: string,
    operation: "read" | "write"
  ): Promise<{ allowed: boolean; reason?: string }> => {
    // System-scoped keys have full access
    if (authContext?.scope === "system") {
      return { allowed: true };
    }

    // User-scoped keys rely on backend access control
    if (authContext?.scope !== "agent" || !authContext?.agentName) {
      return { allowed: true };
    }

    const callerAgentName = authContext.agentName;

    // Agent can always access its own schedules
    if (targetAgent === callerAgentName) {
      return { allowed: true };
    }

    // For write operations, agents cannot modify other agents' schedules
    if (operation === "write") {
      return {
        allowed: false,
        reason: `Agent '${callerAgentName}' cannot create/update/delete schedules on other agents. Only self-scheduling is allowed.`,
      };
    }

    // For read operations, check permissions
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
    // list_agent_schedules - List all schedules for an agent (REQ-1)
    // ========================================================================
    listAgentSchedules: {
      name: "list_agent_schedules",
      description:
        FIRE_STATE_DESCRIPTION +
        "List all schedules configured for an agent with their status, last/next execution times. " +
        "Returns schedule details including cron expression, message, enabled status, and timezone. " +
        "Each schedule also says what access its runs get: `runs_as` is `owner`, `seat` (the access of its creator's " +
        "seat on this agent) or `shared_person` (runs with no shell and no owner-added tools, because its creator is " +
        "not the agent's owner or an admin), with `runs_as_reason` {code, message}; `created_by_you`, and `created_by` " +
        "(the creator's name) and `created_by_has_access` (false: the creator can no longer open the agent, so it " +
        "does not run) when the caller may see them. " +
        "Access control: agents can only list schedules on self or permitted agents.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent to list schedules for"),
      }),
      execute: async (
        { agent_name }: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control for agent-scoped keys
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "read");
        if (!accessCheck.allowed) {
          console.log(`[list_agent_schedules] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        const schedules = await apiClient.listAgentSchedules(agent_name);

        console.log(`[list_agent_schedules] Listed ${schedules.length} schedules for agent '${agent_name}'`);

        return JSON.stringify({
          agent_name,
          schedule_count: schedules.length,
          schedules,
        }, null, 2);
      },
    },

    // ========================================================================
    // create_agent_schedule - Create a new schedule (REQ-2)
    // ========================================================================
    createAgentSchedule: {
      name: "create_agent_schedule",
      description:
        FIRE_STATE_DESCRIPTION +
        "Create a new cron-based schedule for an agent. " +
        "With an agent key, changing ANOTHER agent's schedule needs the schedule-management permission an instance admin grants; without it the call is refused with `schedule_management_not_permitted`. " +
        "The schedule will automatically trigger the agent with the specified message at the configured times. " +
        "Cron format: minute hour day-of-month month day-of-week (5 fields). " +
        "Examples: '0 9 * * *' (daily 9am), '0 9 * * 1-5' (weekdays 9am), '*/30 * * * *' (every 30 min). " +
        "Access control: agents can only create schedules on themselves, not other agents.",
      parameters: z.object({
        agent_name: z.string().describe("Target agent name"),
        name: z.string().describe("Human-readable schedule name (e.g., 'Daily Report')"),
        cron_expression: z
          .string()
          .describe(
            "5-field cron expression (min hour day month dow). " +
            "Examples: '0 9 * * *' (daily 9am), '0 9 * * 1-5' (weekdays 9am), " +
            "'*/15 * * * *' (every 15 min), '0 0 1 * *' (monthly)"
          ),
        message: z.string().describe("Task message sent to agent when schedule triggers"),
        timezone: z
          .string()
          .optional()
          .default("UTC")
          .describe("Timezone for schedule (e.g., 'America/New_York', 'Europe/London'). Default: UTC"),
        description: z.string().optional().describe("Optional description of the schedule's purpose"),
        enabled: z
          .boolean()
          .optional()
          .default(true)
          .describe("Whether to enable the schedule immediately (default: true)"),
        timeout_seconds: z
          .number()
          .int()
          .positive()
          .optional()
          .describe("Execution timeout in seconds (default: 900 = 15 minutes)"),
        allowed_tools: z
          .array(z.string())
          .optional()
          .describe("List of tools the agent is allowed to use during execution. If omitted, all tools are allowed."),
        model: z
          .string()
          .optional()
          .describe("Model override for this schedule's executions (e.g., 'claude-sonnet-4-6' or 'claude-opus-4-8'). If omitted, uses agent default."),
        max_retries: z
          .number()
          .int()
          .min(0)
          .max(5)
          .optional()
          .default(1)
          .describe("Max retry attempts on failure (0-5). Default: 1. Set to 0 to disable retries."),
        retry_delay_seconds: z
          .number()
          .int()
          .min(30)
          .max(600)
          .optional()
          .default(60)
          .describe("Seconds between retry attempts (30-600). Default: 60. Rate-limited failures use 2x delay."),
        validation_enabled: z
          .boolean()
          .optional()
          .describe(
            "Run a post-execution validation pass on this schedule's runs (default: false). " +
            "This is not free and not purely observational: a technically-successful run is " +
            "followed by ONE additional execution on the same agent, with a clean context, " +
            "admitted through the normal capacity path. On FAIL or PARTIAL the platform records " +
            "business_status = failed_validation on the parent execution and raises one " +
            "high-priority operator alert; it does NOT retry, because retries key on technical " +
            "failure and validation only runs after technical success. A run with an empty " +
            "response is not validated: it records business_status = validation_unavailable, " +
            "raises no alert, and never counts as a pass. A run that had the access of the person " +
            "who started it rather than the schedule's own (a reviewed Run now) is not validated " +
            "either: it records business_status = not_validated_caller_access."
          ),
        validation_prompt: z
          .string()
          .optional()
          .describe(
            "Custom auditor instructions for the validation pass. If omitted, the default prompt is used. " +
            "The run's task and response are always attached; to place them yourself, write a full " +
            "template using {original_message} and {execution_response}."
          ),
        validation_timeout_seconds: z
          .number()
          .int()
          .min(30)
          .max(600)
          .optional()
          .describe("Timeout for the validation task in seconds (30-600). Default: 120."),
        deliver_to_workspace_email: z
          .string()
          .optional()
          .describe(
            "Optional. Deliver this schedule's output into that person's Workspace " +
            "conversation with the agent (their pinned Main chat), as well as recording " +
            "the run. Must be someone the agent is already shared with or owned by — " +
            "an address that cannot reach the agent makes the run FAIL rather than " +
            "silently deliver nowhere. Omit for today's behaviour (no delivery). " +
            "With the agent's own key, only the owner's address is accepted: pointing a " +
            "schedule at anyone else is refused `agent_cannot_address_another_person` " +
            "(that is the owner's decision), and so is changing, enabling, disabling, " +
            "triggering, deleting or managing the webhook of a schedule that already delivers " +
            "to someone else."
          ),
      }),
      execute: async (
        args: {
          agent_name: string;
          name: string;
          cron_expression: string;
          message: string;
          timezone?: string;
          description?: string;
          enabled?: boolean;
          timeout_seconds?: number;
          allowed_tools?: string[];
          model?: string;
          max_retries?: number;
          retry_delay_seconds?: number;
          validation_enabled?: boolean;
          validation_prompt?: string;
          validation_timeout_seconds?: number;
          deliver_to_workspace_email?: string;
        },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control: agents can only create schedules on themselves
        const accessCheck = await checkAgentAccess(apiClient, authContext, args.agent_name, "write");
        if (!accessCheck.allowed) {
          console.log(`[create_agent_schedule] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
            hint: "Agents can only create schedules on themselves, not other agents.",
          });
        }

        const schedule = await apiClient.createAgentSchedule(args.agent_name, {
          name: args.name,
          cron_expression: args.cron_expression,
          message: args.message,
          timezone: args.timezone,
          description: args.description,
          enabled: args.enabled,
          timeout_seconds: args.timeout_seconds,
          allowed_tools: args.allowed_tools,
          model: args.model,
          max_retries: args.max_retries,
          retry_delay_seconds: args.retry_delay_seconds,
          validation_enabled: args.validation_enabled,
          validation_prompt: args.validation_prompt,
          validation_timeout_seconds: args.validation_timeout_seconds,
          deliver_to_workspace_email: args.deliver_to_workspace_email,
        });

        console.log(`[create_agent_schedule] Created schedule '${schedule.name}' (${schedule.id}) for agent '${args.agent_name}'`);

        return JSON.stringify({
          status: "created",
          schedule: {
            id: schedule.id,
            name: schedule.name,
            cron_expression: schedule.cron_expression,
            message: schedule.message,
            enabled: schedule.enabled,
            timezone: schedule.timezone,
            next_run_at: schedule.next_run_at,
            deliver_to_workspace_email: schedule.deliver_to_workspace_email,
            ...fireFields(schedule),
          },
        }, null, 2);
      },
    },

    // ========================================================================
    // get_agent_schedule - Get schedule details (REQ-3)
    // ========================================================================
    getAgentSchedule: {
      name: "get_agent_schedule",
      description:
        FIRE_STATE_DESCRIPTION +
        "Get detailed information about a specific schedule including full configuration and execution history timestamps. " +
        "Includes `runs_as` (`owner` | `seat` | `shared_person`), `runs_as_reason`, `created_by_you` and, when the caller " +
        "may see them, `created_by` and `created_by_has_access`. " +
        "Access control: agents can only get schedules on self or permitted agents.",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        schedule_id: z.string().describe("Schedule ID to retrieve"),
      }),
      execute: async (
        { agent_name, schedule_id }: { agent_name: string; schedule_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "read");
        if (!accessCheck.allowed) {
          console.log(`[get_agent_schedule] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        const schedule = await apiClient.getAgentSchedule(agent_name, schedule_id);

        console.log(`[get_agent_schedule] Retrieved schedule '${schedule.name}' for agent '${agent_name}'`);

        return JSON.stringify(schedule, null, 2);
      },
    },

    // ========================================================================
    // update_agent_schedule - Update a schedule (REQ-4)
    // ========================================================================
    updateAgentSchedule: {
      name: "update_agent_schedule",
      description:
        FIRE_STATE_DESCRIPTION +
        "Update an existing schedule's configuration. Only specified fields will be updated. " +
        "With an agent key, changing ANOTHER agent's schedule needs the schedule-management permission an instance admin grants; without it the call is refused with `schedule_management_not_permitted`. " +
        "Access control: agents can only update their own schedules.",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        schedule_id: z.string().describe("Schedule ID to update"),
        name: z.string().optional().describe("New schedule name"),
        cron_expression: z.string().optional().describe("New cron expression"),
        message: z.string().optional().describe("New task message"),
        timezone: z.string().optional().describe("New timezone"),
        description: z.string().optional().describe("New description"),
        enabled: z.boolean().optional().describe(
          "Enable or disable the schedule. WARNING: only include this field if you explicitly intend to " +
          "change the enabled state. Omitting it leaves the current state unchanged. " +
          "Prefer toggle_agent_schedule for toggling; setting enabled=true here will re-enable a " +
          "previously disabled schedule."
        ),
        timeout_seconds: z
          .number()
          .int()
          .positive()
          .optional()
          .describe("New execution timeout in seconds"),
        allowed_tools: z
          .array(z.string())
          .optional()
          .describe("New list of allowed tools. If omitted, keeps current value."),
        model: z
          .string()
          .optional()
          .describe("New model override for executions"),
        max_retries: z
          .number()
          .int()
          .min(0)
          .max(5)
          .optional()
          .describe("New max retry attempts (0-5). If omitted, keeps current value."),
        retry_delay_seconds: z
          .number()
          .int()
          .min(30)
          .max(600)
          .optional()
          .describe("New retry delay in seconds (30-600). If omitted, keeps current value."),
        validation_enabled: z
          .boolean()
          .optional()
          .describe(
            "Turn the post-execution validation pass on or off. If omitted, keeps current value. " +
            "Enabling it adds ONE extra execution on the same agent after each technically-successful " +
            "run; a FAIL or PARTIAL verdict records business_status = failed_validation on the parent " +
            "and raises one operator alert, and does NOT trigger a retry. A run with an empty response " +
            "records business_status = validation_unavailable instead, with no alert, and a run that had " +
            "the access of the person who started it (a reviewed Run now) records " +
            "business_status = not_validated_caller_access."
          ),
        validation_prompt: z
          .string()
          .optional()
          .describe(
            "New custom auditor instructions. If omitted, keeps current value. The run's task and " +
            "response are always attached unless the text is a full template using {execution_response}."
          ),
        validation_timeout_seconds: z
          .number()
          .int()
          .min(30)
          .max(600)
          .optional()
          .describe("New validation timeout in seconds (30-600). If omitted, keeps current value."),
        deliver_to_workspace_email: z
          .string()
          .nullable()
          .optional()
          .describe(
            "Deliver this schedule's output into that person's Workspace conversation " +
            "with the agent. Pass null to stop delivering. If omitted, keeps current value. " +
            "With the agent's own key only the owner's address is accepted, and a schedule " +
            "that delivers to someone else cannot be changed (`agent_cannot_address_another_person`)."
          ),
      }),
      execute: async (
        args: {
          agent_name: string;
          schedule_id: string;
          name?: string;
          cron_expression?: string;
          message?: string;
          timezone?: string;
          description?: string;
          enabled?: boolean;
          timeout_seconds?: number;
          allowed_tools?: string[];
          model?: string;
          max_retries?: number;
          retry_delay_seconds?: number;
          validation_enabled?: boolean;
          validation_prompt?: string;
          validation_timeout_seconds?: number;
          deliver_to_workspace_email?: string;
        },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control: agents can only update their own schedules
        const accessCheck = await checkAgentAccess(apiClient, authContext, args.agent_name, "write");
        if (!accessCheck.allowed) {
          console.log(`[update_agent_schedule] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
            hint: "Agents can only update their own schedules.",
          });
        }

        // Build updates object (exclude undefined fields)
        const updates: Record<string, unknown> = {};
        if (args.name !== undefined) updates.name = args.name;
        if (args.cron_expression !== undefined) updates.cron_expression = args.cron_expression;
        if (args.message !== undefined) updates.message = args.message;
        if (args.timezone !== undefined) updates.timezone = args.timezone;
        if (args.description !== undefined) updates.description = args.description;
        if (args.enabled !== undefined) updates.enabled = args.enabled;
        if (args.timeout_seconds !== undefined) updates.timeout_seconds = args.timeout_seconds;
        if (args.allowed_tools !== undefined) updates.allowed_tools = args.allowed_tools;
        if (args.model !== undefined) updates.model = args.model;
        if (args.max_retries !== undefined) updates.max_retries = args.max_retries;
        if (args.retry_delay_seconds !== undefined) updates.retry_delay_seconds = args.retry_delay_seconds;
        // exclude_unset contract: an omitted field leaves the stored value alone.
        if (args.validation_enabled !== undefined) updates.validation_enabled = args.validation_enabled;
        if (args.validation_prompt !== undefined) updates.validation_prompt = args.validation_prompt;
        if (args.validation_timeout_seconds !== undefined) updates.validation_timeout_seconds = args.validation_timeout_seconds;
        // `null` is meaningful here and `undefined` is not: the backend handler
        // uses exclude_unset, so omitting keeps the target and an explicit null
        // clears it. A truthiness check would make it unsettable.
        if (args.deliver_to_workspace_email !== undefined) updates.deliver_to_workspace_email = args.deliver_to_workspace_email;

        const schedule = await apiClient.updateAgentSchedule(
          args.agent_name,
          args.schedule_id,
          updates
        );

        console.log(`[update_agent_schedule] Updated schedule '${schedule.name}' for agent '${args.agent_name}'`);

        return JSON.stringify({
          status: "updated",
          schedule: {
            id: schedule.id,
            name: schedule.name,
            cron_expression: schedule.cron_expression,
            enabled: schedule.enabled,
            next_run_at: schedule.next_run_at,
            ...fireFields(schedule),
          },
        }, null, 2);
      },
    },

    // ========================================================================
    // delete_agent_schedule - Delete a schedule (REQ-5)
    // ========================================================================
    deleteAgentSchedule: {
      name: "delete_agent_schedule",
      description:
        "Delete a schedule. It stops running at once. Its run history is kept, and an admin can restore the schedule for a limited time. " +
        "With an agent key, changing ANOTHER agent's schedule needs the schedule-management permission an instance admin grants; without it the call is refused with `schedule_management_not_permitted`. " +
        "Access control: agents can only delete their own schedules.",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        schedule_id: z.string().describe("Schedule ID to delete"),
      }),
      execute: async (
        { agent_name, schedule_id }: { agent_name: string; schedule_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control: agents can only delete their own schedules
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "write");
        if (!accessCheck.allowed) {
          console.log(`[delete_agent_schedule] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
            hint: "Agents can only delete their own schedules.",
          });
        }

        // Get schedule name before deletion for response
        let scheduleName = schedule_id;
        try {
          const schedule = await apiClient.getAgentSchedule(agent_name, schedule_id);
          scheduleName = schedule.name;
        } catch {
          // Schedule might not exist, will fail on delete
        }

        await apiClient.deleteAgentSchedule(agent_name, schedule_id);

        console.log(`[delete_agent_schedule] Deleted schedule '${scheduleName}' from agent '${agent_name}'`);

        return JSON.stringify({
          status: "deleted",
          schedule_id,
          message: `Schedule '${scheduleName}' deleted successfully`,
        }, null, 2);
      },
    },

    // ========================================================================
    // toggle_agent_schedule - Enable/disable a schedule (REQ-6)
    // ========================================================================
    toggleAgentSchedule: {
      name: "toggle_agent_schedule",
      description:
        FIRE_STATE_DESCRIPTION +
        "Enable or disable a schedule without deleting it. Disabled schedules won't run but preserve their configuration. " +
        "Disabling a schedule another person created also stops its webhook, even when the schedule is already disabled, and that person is told. " +
        "With an agent key, changing ANOTHER agent's schedule needs the schedule-management permission an instance admin grants; without it the call is refused with `schedule_management_not_permitted`. " +
        "Access control: agents can toggle schedules on self or permitted agents. An agent's own key " +
        "cannot toggle a schedule that delivers to someone other than its owner " +
        "(`agent_cannot_address_another_person`).",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        schedule_id: z.string().describe("Schedule ID"),
        enabled: z.boolean().describe("True to enable, false to disable"),
      }),
      execute: async (
        { agent_name, schedule_id, enabled }: { agent_name: string; schedule_id: string; enabled: boolean },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control for agent-scoped keys (read access for toggle)
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "read");
        if (!accessCheck.allowed) {
          console.log(`[toggle_agent_schedule] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        const result = enabled
          ? await apiClient.enableAgentSchedule(agent_name, schedule_id)
          : await apiClient.disableAgentSchedule(agent_name, schedule_id);

        console.log(`[toggle_agent_schedule] ${enabled ? "Enabled" : "Disabled"} schedule '${schedule_id}' for agent '${agent_name}'`);

        return JSON.stringify({
          status: enabled ? "enabled" : "disabled",
          schedule_id,
          schedule_name: result.schedule_name,
          next_run_at: result.next_run_at ?? null,
          ...fireFields(result),
        }, null, 2);
      },
    },

    // ========================================================================
    // trigger_agent_schedule - Manually trigger a schedule (REQ-7)
    // ========================================================================
    triggerAgentSchedule: {
      name: "trigger_agent_schedule",
      description:
        "Manually trigger immediate execution of a schedule, regardless of its cron timing. " +
        "Creates an execution record with triggered_by='manual'. The execution goes through the standard queue. " +
        "Access control: agents can trigger schedules on self or permitted agents. " +
        "Returns status 'already_running' with the in-flight run's execution_id when a run of this " +
        "schedule is starting or in flight (no second run is started), or " +
        "'refused' with the backend's code and message on any other 409 conflict " +
        "(e.g. schedule_runs_as_shared_person: a key cannot run a shared person's schedule); no run was started. " +
        "If a 'triggered' answer carries `narrowed`, the run started but reads as not found for now: do not trigger it again.",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        schedule_id: z.string().describe("Schedule ID to trigger"),
      }),
      execute: async (
        { agent_name, schedule_id }: { agent_name: string; schedule_id: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control for agent-scoped keys (read access for trigger)
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "read");
        if (!accessCheck.allowed) {
          console.log(`[trigger_agent_schedule] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        // #1970: carry the caller identity through so the resulting execution
        // row is attributable to this key/agent, not just to the key owner.
        let result;
        try {
          result = await apiClient.triggerAgentSchedule(
            agent_name,
            schedule_id,
            // ent#614: the backend honours X-Source-Agent only for an
            // agent-scoped key naming itself and refuses every other principal
            // with a 403. A system key's agentName is its bound agent, but its
            // backend principal is not agent-scoped — so gate exactly the way
            // chat.ts does; a system-key trigger stays attributable through
            // the key id/name below.
            authContext?.scope === "agent" ? authContext?.agentName : undefined,
            authContext
              ? { keyId: authContext.keyId, keyName: authContext.keyName }
              : undefined
          );
        } catch (error) {
          // #1968: "already running" is an ANSWER, not a failure. Surfacing the
          // raw ApiError would hand the calling agent a stack-shaped string it
          // has to parse; a structured status lets it decide to wait and poll
          // instead of retrying into the same lock.
          // #4281: only the running-lock 409 means that. Any other 409 (the
          // backend's `schedule_runs_as_shared_person`, or a later one) is a
          // refusal: no run exists, so "poll for it" would send the agent after
          // nothing and hide that it was refused.
          if (error instanceof ApiError && error.status === 409) {
            const conflict = triggerConflictDetail(error.body);
            if (conflict.lock) {
              console.log(`[trigger_agent_schedule] Schedule '${schedule_id}' is already executing`);
              // #4892: the backend names the run in flight; hand it back so the
              // caller follows that run instead of polling for it.
              const inflight = error.executionId;
              // ent#1760: no new run started; the result says `unsure`, never done.
              return toolUnsure(context, {
                status: "already_running",
                schedule_id,
                agent_name,
                ...(inflight ? { execution_id: inflight } : {}),
                message: readNarrowing()
                  ? "This schedule is already executing, so no new run was started. The run in flight may " +
                    "read as not found by id for now, because this agent's key does not see every run right now."
                  : inflight
                  ? `This schedule is already executing, so no new run was started. ` +
                    `Follow the run in flight with get_execution_result (execution_id '${inflight}').`
                  : "This schedule is already executing, so no new run was started. " +
                    "Poll list_recent_executions for the run in flight.",
                ...narrowedField(),
              });
            }
            console.log(`[trigger_agent_schedule] Refused for schedule '${schedule_id}': ${conflict.code ?? "uncoded 409"}`);
            return toolFailed(context, {
              status: "refused",
              schedule_id,
              agent_name,
              code: conflict.code,
              message: conflict.message,
              retryable: false,
            }, `HTTP 409: ${conflict.code ?? "refused"}`);
          }
          // #2973: a chain-depth refusal is a result to stop on, not an error.
          const refusal = depthRefusalFromError(error, agent_name);
          if (refusal) return toolFailed(context, { ...refusal });
          throw error;
        }

        // #1968: `execution_id` used to be absent from the response, so this
        // string always read "...with ID 'undefined'". Guard the wording rather
        // than assume — an old scheduler behind a new MCP server still omits it,
        // and a confident lie about the id is what this issue is about.
        if (!result.execution_id) {
          return JSON.stringify({
            status: "triggered",
            schedule_id,
            execution_id: null,
            message:
              "Schedule triggered, but the backend returned no execution id." +
              (triggeredRunNote() || " Find the run via list_recent_executions."),
            ...narrowedField(),
          }, null, 2);
        }

        console.log(`[trigger_agent_schedule] Triggered schedule '${schedule_id}' for agent '${agent_name}', execution_id: ${result.execution_id}`);

        return JSON.stringify({
          status: "triggered",
          schedule_id,
          execution_id: result.execution_id,
          message: `Schedule triggered. Execution started with ID '${result.execution_id}'.${triggeredRunNote()}`,
          ...narrowedField(),
        }, null, 2);
      },
    },

    // ========================================================================
    // get_schedule_executions - Get execution history (REQ-8)
    // ========================================================================
    getScheduleExecutions: {
      name: "get_schedule_executions",
      description:
        "Get execution history for a specific schedule or all schedules on an agent. " +
        "Returns status, timing, cost, and context usage for each execution. " +
        NARROWED_DESCRIPTION + " " +
        "Access control: agents can only view executions on self or permitted agents.",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        schedule_id: z
          .string()
          .optional()
          .describe("Specific schedule ID (optional - if omitted, returns all agent executions)"),
        limit: z
          .number()
          .optional()
          .default(20)
          .describe("Maximum number of executions to return (default: 20, max: 100)"),
      }),
      execute: async (
        { agent_name, schedule_id, limit = 20 }: { agent_name: string; schedule_id?: string; limit?: number },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // Access control for agent-scoped keys
        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "read");
        if (!accessCheck.allowed) {
          console.log(`[get_schedule_executions] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        // Clamp limit to max 100
        const effectiveLimit = Math.min(Math.max(1, limit), 100);

        const executions = schedule_id
          ? await apiClient.getScheduleExecutions(agent_name, schedule_id, effectiveLimit)
          : await apiClient.getAgentExecutions(agent_name, effectiveLimit);

        console.log(`[get_schedule_executions] Retrieved ${executions.length} executions for agent '${agent_name}'${schedule_id ? ` schedule '${schedule_id}'` : ""}`);

        return JSON.stringify({
          agent_name,
          schedule_id: schedule_id || null,
          execution_count: executions.length,
          executions,
          ...narrowedField(),
        }, null, 2);
      },
    },

    // ========================================================================
    // get_agent_autonomy - Read an agent's autonomy switch (#4902)
    // ========================================================================
    getAgentAutonomy: {
      name: "get_agent_autonomy",
      description:
        "Read an agent's autonomy switch: the master gate for its scheduled work. While `autonomy_enabled` is false " +
        "no schedule on the agent fires and no run is recorded, whatever each schedule's own `enabled` says. " +
        "Also returns `total_schedules` and `enabled_schedules`. (This is the agent-level switch; `get_autonomy` " +
        "is a different thing, the seat's per-ask dial, for an agent's own key.) " +
        "Access control: agents can read self or permitted agents.",
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
      }),
      execute: async (
        { agent_name }: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name, "read");
        if (!accessCheck.allowed) {
          console.log(`[get_agent_autonomy] Access denied: ${accessCheck.reason}`);
          return accessDenied(context, { error: "Access denied", reason: accessCheck.reason });
        }

        const status = await apiClient.getAgentAutonomy(agent_name);
        return JSON.stringify(status, null, 2);
      },
    },

    // ========================================================================
    // set_agent_autonomy - Turn an agent's autonomy on or off (#4902)
    // ========================================================================
    setAgentAutonomy: {
      name: "set_agent_autonomy",
      description:
        "Turn an agent's autonomy on or off. Autonomy is the master gate for the agent's scheduled work: while it is " +
        "off no schedule fires; turned on, every schedule that is itself enabled fires from its next cron time. " +
        "Each schedule's own on/off setting is left exactly as it is, in both directions. " +
        "The answer says how many schedules will now run. " +
        HUMAN_ONLY_WHO_MAY_CALL.person,
      canAccess: humanOnlyToolAccess("person"),
      parameters: z.object({
        agent_name: z.string().describe("Agent name"),
        enabled: z.boolean().describe("True to turn autonomy on, false to turn it off"),
      }),
      execute: async (
        { agent_name, enabled }: { agent_name: string; enabled: boolean },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const result = await apiClient.setAgentAutonomy(agent_name, enabled);
        console.log(`[set_agent_autonomy] Autonomy ${enabled ? "on" : "off"} for agent '${agent_name}'`);
        return JSON.stringify(result, null, 2);
      },
    },
  };
}
