/**
 * Agent Monitoring Tools (MON-001)
 *
 * MCP tools for programmatic access to agent health monitoring.
 * Provides fleet-wide health status, individual agent health details,
 * and ability to trigger health checks.
 */

import { z } from "zod";
import { TrinityClient, type FleetAgentSync } from "../client.js";
import type { McpAuthContext } from "../types.js";

/**
 * Create monitoring tools with the given client
 * @param client - Base Trinity client (provides base URL)
 * @param requireApiKey - Whether API key authentication is enabled
 */
export function createMonitoringTools(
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

  return {
    // ========================================================================
    // get_fleet_health - Get fleet-wide health summary
    // ========================================================================
    getFleetHealth: {
      name: "get_fleet_health",
      description:
        "Get fleet-wide agent health summary. " +
        "Returns overall health status including counts of healthy, degraded, unhealthy, critical, stopped (stopped by their owner; start_agent starts one) and unknown agents; " +
        "the counts always total total_agents, and an agent with no health check is counted unknown. " +
        "Also returns a list of all agents with their current health status and issues. " +
        "`enabled` is the saved monitoring setting. While monitoring is on, a reading older than " +
        "stale_after_seconds (3x the check interval) reads unknown, and its first issue says how old it is " +
        "and what it last reported. While it is off, `monitoring_notice` says so and where an admin turns it " +
        "on, stale_after_seconds is null, and each reading keeps its status, with its age in the agent's " +
        "reading_note (information, not counted in issues). " +
        "Each agent carries a `sync` block — git sync health read from the platform's poller: " +
        "binding (agent/deployment), auto_sync_enabled, ahead/behind (origin on the agent's own branch), " +
        "dirty_files, last_successful_push_at, divergence_age_s, state (green/yellow/red/unknown), " +
        "reason, recommendation, frozen — or null when the agent has no git binding. " +
        "`sync_summary` totals the git-bound agents (diverged, frozen, auto_sync_off, dirty, red, yellow). " +
        "A red sync adds a 'sync: <reason> — <recommendation>' entry to the agent's issues; it never changes status.",
      parameters: z.object({}),
      execute: async (
        _params: Record<string, never>,
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        console.log("[get_fleet_health] Fetching fleet health status");

        try {
          const result = await apiClient.getFleetHealth();

          return JSON.stringify({
            success: true,
            enabled: result.enabled,
            // #4893: null while monitoring is on, and from an older backend.
            monitoring_notice: result.monitoring_notice ?? null,
            last_check_at: result.last_check_at,
            stale_after_seconds: result.stale_after_seconds ?? null,
            summary: result.summary,
            agents: result.agents.map((a: {
              name: string;
              status: string;
              docker_status?: string;
              network_reachable?: boolean;
              runtime_available?: boolean;
              last_check_at?: string;
              issues: string[];
              reading_note?: string | null;
              sync?: FleetAgentSync | null;
            }) => ({
              name: a.name,
              status: a.status,
              docker_status: a.docker_status,
              network_reachable: a.network_reachable,
              last_check_at: a.last_check_at,
              issues_count: a.issues?.length || 0,
              // trinity-enterprise#707: the strings carry the red-sync
              // recommendation; `sync` is null for an agent with no git binding.
              issues: a.issues ?? [],
              // #4893: the reading's age while monitoring is off; not an issue.
              reading_note: a.reading_note ?? null,
              sync: a.sync ?? null,
            })),
            sync_summary: result.sync_summary ?? null,
          }, null, 2);
        } catch (error) {
          const errorMessage = error instanceof Error ? error.message : String(error);
          console.error(`[get_fleet_health] Error: ${errorMessage}`);
          return JSON.stringify({
            success: false,
            error: errorMessage,
          }, null, 2);
        }
      },
    },

    // ========================================================================
    // get_fleet_sync_audit - Fleet git sync audit (#390, trinity-enterprise#707)
    // ========================================================================
    getFleetSyncAudit: {
      name: "get_fleet_sync_audit",
      description:
        "Get the fleet git sync audit: one entry per git-bound agent you can access " +
        "(admins: every agent) with branch, last pushed sha/time, unpushed_commits, dirty_tree, " +
        "duplicate_binding (two agents pushing the same repo+branch), and the sync health the " +
        "platform's poller keeps — ahead, behind (origin on the agent's own branch), dirty_files, " +
        "diverged_since, divergence_age_s, last_successful_push_at, state (green/yellow/red/unknown), " +
        "reason, recommendation, binding (agent/deployment), auto_sync_enabled, frozen. " +
        "The summary totals in_sync, ahead, dirty, duplicate_bindings, diverged, frozen, auto_sync_off, red. " +
        "Numbers are as of the last poll (about a minute); use this instead of reading git inside containers.",
      parameters: z.object({}),
      execute: async (
        _params: Record<string, never>,
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        console.log("[get_fleet_sync_audit] Fetching fleet sync audit");

        try {
          const result = await apiClient.getFleetSyncAudit();
          return JSON.stringify({
            success: true,
            agents: result.agents,
            summary: result.summary,
          }, null, 2);
        } catch (error) {
          const errorMessage = error instanceof Error ? error.message : String(error);
          console.error(`[get_fleet_sync_audit] Error: ${errorMessage}`);
          return JSON.stringify({
            success: false,
            error: errorMessage,
          }, null, 2);
        }
      },
    },

    // ========================================================================
    // get_agent_health - Get detailed health for a specific agent
    // ========================================================================
    getAgentHealth: {
      name: "get_agent_health",
      description:
        "Get detailed health information for a specific agent. " +
        "Returns multi-layer health check results including Docker container status, " +
        "network reachability, and business logic health (runtime availability, context usage). " +
        "Also includes recent issues, the 24-hour uptime percentage and average latency, and how many " +
        "checks each was computed from (checks_24h, latency_samples_24h). " +
        "monitoring_enabled is the saved monitoring setting. While monitoring is on, a stored reading " +
        "older than stale_after_seconds reads aggregate_status unknown, with an issue saying how old it is. " +
        "While it is off, monitoring_notice says so and where an admin turns it on, and the reading keeps " +
        "its status, with its age in reading_note (information, not counted in issues).",
      parameters: z.object({
        agent_name: z.string()
          .describe("Name of the agent to check health for"),
      }),
      execute: async (
        params: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        console.log(`[get_agent_health] Fetching health for agent: ${params.agent_name}`);

        try {
          const result = await apiClient.getAgentHealth(params.agent_name);

          return JSON.stringify({
            success: true,
            agent_name: result.agent_name,
            aggregate_status: result.aggregate_status,
            last_check_at: result.last_check_at,
            stale_after_seconds: result.stale_after_seconds ?? null,
            // #4893: null from an older backend.
            monitoring_enabled: result.monitoring_enabled ?? null,
            monitoring_notice: result.monitoring_notice ?? null,
            reading_note: result.reading_note ?? null,
            docker: result.docker ? {
              container_status: result.docker.container_status,
              cpu_percent: result.docker.cpu_percent,
              memory_percent: result.docker.memory_percent,
              memory_mb: result.docker.memory_mb,
              restart_count: result.docker.restart_count,
              oom_killed: result.docker.oom_killed,
            } : null,
            network: result.network ? {
              reachable: result.network.reachable,
              latency_ms: result.network.latency_ms,
              error: result.network.error,
            } : null,
            business: result.business ? {
              status: result.business.status,
              runtime_available: result.business.runtime_available,
              claude_available: result.business.claude_available,
              context_percent: result.business.context_percent,
              active_execution_count: result.business.active_execution_count,
              recent_error_rate: result.business.recent_error_rate,
            } : null,
            issues: result.issues,
            uptime_percent_24h: result.uptime_percent_24h,
            avg_latency_24h_ms: result.avg_latency_24h_ms,
            checks_24h: result.checks_24h ?? null, // #4893
            latency_samples_24h: result.latency_samples_24h ?? null, // #4893
            // ent#479: informational only — a stale business metric is never
            // in `issues` and never moves `aggregate_status`. Read
            // get_metrics for the values behind these names.
            metrics: result.metrics ?? null,
          }, null, 2);
        } catch (error) {
          const errorMessage = error instanceof Error ? error.message : String(error);
          console.error(`[get_agent_health] Error: ${errorMessage}`);
          return JSON.stringify({
            success: false,
            error: errorMessage,
          }, null, 2);
        }
      },
    },

    // ========================================================================
    // trigger_health_check - Trigger immediate health check for an agent
    // ========================================================================
    triggerHealthCheck: {
      name: "trigger_health_check",
      description:
        "Trigger an immediate health check for a specific agent you can access. " +
        "Forces a fresh health check regardless of the normal schedule. " +
        "Returns the updated health status after the check completes; while monitoring is off, " +
        "monitoring_notice says so and where an admin turns it on.",
      parameters: z.object({
        agent_name: z.string()
          .describe("Name of the agent to check"),
      }),
      execute: async (
        params: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        console.log(`[trigger_health_check] Triggering health check for agent: ${params.agent_name}`);

        try {
          const result = await apiClient.triggerAgentHealthCheck(params.agent_name);

          return JSON.stringify({
            success: true,
            agent_name: result.agent_name,
            aggregate_status: result.aggregate_status,
            last_check_at: result.last_check_at,
            issues: result.issues,
            monitoring_notice: result.monitoring_notice ?? null, // #4893
            message: `Health check completed for ${params.agent_name}. Status: ${result.aggregate_status}`,
          }, null, 2);
        } catch (error) {
          const errorMessage = error instanceof Error ? error.message : String(error);
          console.error(`[trigger_health_check] Error: ${errorMessage}`);
          return JSON.stringify({
            success: false,
            error: errorMessage,
          }, null, 2);
        }
      },
    },
  };
}
