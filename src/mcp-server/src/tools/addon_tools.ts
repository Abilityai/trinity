/**
 * Add-on tools (ADDON-002 §f)
 *
 * Tools that admin-enabled add-ons offer to agents, through Trinity:
 * - list_addon_tools: what is offered, with each tool's argument schema
 * - call_addon_tool: call one, as this agent
 *
 * The backend (`routers/addon_tools.py`) refuses non-agent keys, validates the
 * arguments against the tool's declared schema, sends the add-on the agent name
 * it verified from the key (never one supplied here) and audits every call.
 */

import { z } from "zod";
import { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";

export function createAddonTools(client: TrinityClient, requireApiKey: boolean) {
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

  const notAnAgent = () =>
    JSON.stringify({ success: false, error: "Add-on tools are called by agents, with their own agent-scoped key." }, null, 2);

  return {
    listAddonTools: {
      name: "list_addon_tools",
      description:
        "List the tools that installed, admin-approved add-ons offer to agents (for example a policy gateway's " +
        "allow-listed actions). Each entry names the add-on, the tool, what it does and its argument schema. " +
        "Call one with call_addon_tool.",
      parameters: z.object({}),
      execute: async (_params: Record<string, never>, context?: { session?: McpAuthContext }) => {
        const authContext = context?.session;
        if (requireApiKey && !authContext?.agentName) return notAnAgent();
        try {
          const result = await getClient(authContext).request<{ tools: unknown[] }>("GET", "/api/addon-tools");
          return JSON.stringify({ success: true, tools: result?.tools ?? [] }, null, 2);
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          return JSON.stringify({ success: false, error: message }, null, 2);
        }
      },
    },

    callAddonTool: {
      name: "call_addon_tool",
      description:
        "Call a tool an add-on offers (see list_addon_tools). Arguments must match the tool's schema. " +
        "The add-on is told which agent is calling and decides whether to allow it; a refusal comes back " +
        "as ok=false with the add-on's reason.",
      parameters: z.object({
        addon: z.string().describe("The add-on id, from list_addon_tools"),
        tool: z.string().describe("The tool name, from list_addon_tools"),
        arguments: z.record(z.string(), z.unknown()).optional().describe("Arguments matching the tool's input_schema"),
      }),
      execute: async (
        params: { addon: string; tool: string; arguments?: Record<string, unknown> },
        context?: { session?: McpAuthContext },
      ) => {
        const authContext = context?.session;
        if (requireApiKey && !authContext?.agentName) return notAnAgent();
        const addon = (params.addon || "").trim();
        const tool = (params.tool || "").trim();
        if (!/^[a-z][a-z0-9-]{1,31}$/.test(addon) || !/^[a-z][a-z0-9_]{1,47}$/.test(tool)) {
          return JSON.stringify({ success: false, error: "addon and tool must be the ids list_addon_tools returned" }, null, 2);
        }
        try {
          const result = await getClient(authContext).request<{ ok: boolean; result?: unknown; error?: string }>(
            "POST",
            `/api/addon-tools/${encodeURIComponent(addon)}/${encodeURIComponent(tool)}`,
            { arguments: params.arguments ?? {} },
          );
          return JSON.stringify({ success: true, ...result }, null, 2);
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          return JSON.stringify({ success: false, error: message }, null, 2);
        }
      },
    },
  };
}
