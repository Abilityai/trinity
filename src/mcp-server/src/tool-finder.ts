/**
 * The core tool list and the finder (abilityai/trinity-enterprise#1859).
 *
 * An OpenCode agent's first request carried every Trinity tool: 171 of them,
 * about 81% of a 120,000-token first turn. A session the backend marks
 * `tool_list: "core"` (an OpenCode agent's own key, with the instance switch
 * on) is instead shown the CORE_TOOLS in full plus two tools:
 *
 *   - `find_tools` answers a search with names and one-line descriptions, and
 *     returns the full definition of the tools named in `describe`;
 *   - `call_tool` calls any other tool by name with its arguments (OpenCode
 *     cannot be handed a new tool in the middle of a turn).
 *
 * Every other session (people's keys, Claude Code, Codex and Gemini agents,
 * outside clients) sees exactly the list it saw before, and never these two.
 *
 * A call through `call_tool` runs the target's OWN registered `execute` — the
 * one `server.ts` built with the permission-edge gate (`withAgentAccess`) and
 * the audit wrapper (`withAudit`, which writes the row under the real tool's
 * name) — after re-asking the target's own `canAccess` for this session and
 * validating the arguments with the target's own schema, as FastMCP does for a
 * direct call. Nothing here restates a tool's rules. Two refusals are added,
 * because on a direct call they happen outside this server:
 *
 *   - the agent's denied Trinity tools (Tool access profile, denied MCP tools,
 *     tools the model source denies): OpenCode refuses `trinity_<tool>` by name,
 *     and a call through `call_tool` carries another name. The list comes from
 *     the backend's key check (the agent's stored, enforced list) and from the
 *     agent server's header (the list its container enforces); a name on
 *     either is refused, and `*` (the whole server denied) refuses every name.
 *   - the finder never calls itself.
 *
 * `find_tools` lists only what `call_tool` would accept for this session.
 */

import { z } from "zod";
import { accessDenied } from "./access.js";
import { logToolCall, resolveTargetId, toolFailed, type ToolCallContext } from "./audit.js";
import type { McpAuthContext } from "./types.js";

/**
 * Shown in full to a core-list session. Every tool the platform prompt names
 * (`tests/unit/test_ent1859_core_tools.py` holds the prompt to this list), and
 * nothing else: the rest are one search away.
 */
export const CORE_TOOLS: ReadonlySet<string> = new Set([
  // delegation and its results
  "list_agents",
  "chat_with_agent",
  "fan_out",
  "get_fan_out_result",
  "get_execution_result",
  "list_recent_executions",
  "run_agent_loop",
  "subscribe_to_event",
  // asking a person
  "ask_operator",
  "get_my_ask",
  "withdraw_ask",
  "list_operator_queue",
  "ask_for_credential",
  // what the agent hands back
  "report",
  "list_reports",
  "get_report",
  "share_file",
  "send_voice_reply",
  "set_canvas",
  "patch_canvas",
  "get_canvas",
  // its own memory, time and workspace
  "write_user_memory",
  "set_reminder",
  "git_pull",
  "refresh_metric_definitions",
]);

export const FIND_TOOLS = "find_tools";
export const CALL_TOOL = "call_tool";
export const FINDER_TOOLS: ReadonlySet<string> = new Set([FIND_TOOLS, CALL_TOOL]);

/** The `tool_list` value the backend's key check returns for a shorter list. */
export const CORE_LIST = "core";

/** Is this session shown the core list (and the finder) instead of every tool? */
export function isCoreSession(auth: unknown): boolean {
  const a = auth as { scope?: unknown; toolList?: unknown } | null | undefined;
  return a?.scope === "agent" && a?.toolList === CORE_LIST;
}

/** One registered tool as `server.ts` built it, with the `canAccess` it was listed under. */
export interface RegisteredTool {
  /** The wrapped tool: its `execute` carries the access gate and the audit row. */
  tool: {
    name: string;
    description?: string;
    parameters?: unknown;
    execute: (params: any, context?: any) => Promise<unknown>;
  };
  /** The tool's own listing rule, before the core list is applied. */
  canAccess?: (auth: unknown) => boolean;
  /** The audited agent for a tool whose parameters name none (`chat_with_<slug>`). */
  auditTargetId?: string;
}

export type ToolRegistry = Map<string, RegisteredTool>;

/** Header the agent server sends on an OpenCode turn: the Trinity tools its container denies. */
export const DENIED_TOOLS_HEADER = "x-trinity-denied-tools";

/** Bare tool names from a comma-separated header value; `*` kept as itself. */
export function parseDeniedTools(value: string | undefined): string[] | undefined {
  if (typeof value !== "string") return undefined;
  return value
    .split(",")
    .map((s) => s.trim())
    .filter((s) => s === "*" || /^[A-Za-z0-9_-]{1,128}$/.test(s));
}

/** Does this session's agent have `name` denied (by the backend's list or its container's)? */
export function isDenied(auth: McpAuthContext | undefined, name: string): boolean {
  for (const list of [auth?.deniedTools, auth?.agentDeniedTools]) {
    if (Array.isArray(list) && (list.includes("*") || list.includes(name))) return true;
  }
  return false;
}

/** Would `call_tool` accept `name` for this session? */
export function usable(registry: ToolRegistry, auth: McpAuthContext | undefined, name: string): RegisteredTool | undefined {
  if (FINDER_TOOLS.has(name)) return undefined;
  const entry = registry.get(name);
  if (!entry) return undefined;
  if (entry.canAccess && !entry.canAccess(auth)) return undefined;
  if (isDenied(auth, name)) return undefined;
  return entry;
}

/** The first sentence of a description, at most 140 characters, on one line. */
export function summary(description: string | undefined): string {
  const flat = (description ?? "").replace(/\s+/g, " ").trim();
  const sentence = flat.match(/^.*?[.!?](?=\s|$)/)?.[0] ?? flat;
  return sentence.length > 140 ? sentence.slice(0, 137).trimEnd() + "…" : sentence;
}

function inputSchema(tool: RegisteredTool["tool"]): unknown {
  const params = tool.parameters as z.ZodType | undefined;
  if (!params) return { type: "object", properties: {}, additionalProperties: false };
  try {
    return z.toJSONSchema(params, { io: "input" });
  } catch {
    return { type: "object" };
  }
}

const MAX_RESULTS = 15;

/** Search: every word must appear in the name or the description; name hits rank first. */
export function search(registry: ToolRegistry, auth: McpAuthContext | undefined, query: string) {
  const words = query.toLowerCase().split(/[^a-z0-9_]+/).filter((w) => w.length > 1);
  const hits: { name: string; summary: string; score: number }[] = [];
  for (const name of [...registry.keys()].sort()) {
    const entry = usable(registry, auth, name);
    if (!entry || CORE_TOOLS.has(name)) continue;
    const lname = name.toLowerCase();
    const text = `${lname.replace(/_/g, " ")} ${(entry.tool.description ?? "").toLowerCase()}`;
    let score = 0;
    let all = words.length > 0;
    for (const w of words) {
      const stem = w.length > 4 ? w.replace(/(ing|es|s)$/, "") : w;
      if (lname.includes(stem)) score += 3;
      else if (text.includes(stem)) score += 1;
      else all = false;
    }
    if (all || (score > 0 && words.length > 2)) hits.push({ name, summary: summary(entry.tool.description), score });
  }
  hits.sort((a, b) => b.score - a.score || a.name.localeCompare(b.name));
  return hits.slice(0, MAX_RESULTS).map(({ name, summary: s }) => ({ name, summary: s }));
}

/** What a tool name the session may not use reads as: one sentence, whatever the reason. */
const notAvailable = (name: string) => `Tool '${name}' is not available to you.`;

const INDEX = [
  "agents (start, stop, create, delete, runtimes, templates, logs, chat history, health, SSH access)",
  "schedules (create, list, update, toggle, run now, past runs) and reminders (list, cancel)",
  "skills (list, assign, run, gates) and skill sets",
  "messages to people (send_message, group messages, notifications, phone call)",
  "memory search; files (platform file spaces); credentials (list, fetch)",
  "git (status, log, sync, sync state, reset)",
  "projects and tasks (list, create, update, notes, log, steward digest)",
  "workflows (declared, runs, steps, measures); loops (status, stop); events (emit, list, delete)",
  "rooms (create, read, post); canvases (list, clear)",
  "metrics and objectives; tags; permissions and assignments; decisions and autonomy",
  "systems (deploy, list, restart, manifest, teardown); subscriptions; payments",
  "A2A (exposure, card, endpoints, outbound calls); AAuth; pipelines; fleet health",
].join("; ");

export function createFinderTools(registry: ToolRegistry) {
  return {
    findTools: {
      name: FIND_TOOLS,
      description:
        "Trinity has more tools than the ones listed to you. This one finds them. Search with a few words " +
        "(`query`) to get names and one-line descriptions, then pass the names you want in `describe` to get " +
        "their full definitions, and run one with `call_tool`. Groups you can search: " +
        INDEX +
        ". Only tools you may use are listed.",
      parameters: z.object({
        query: z.string().max(200).optional().describe("A few words: what you want to do."),
        describe: z.array(z.string().max(128)).max(10).optional()
          .describe("Tool names to return in full (name, description, input schema)."),
      }),
      execute: async (
        { query, describe }: { query?: string; describe?: string[] },
        context?: ToolCallContext
      ): Promise<string> => {
        const auth = context?.session;
        if (!isCoreSession(auth)) {
          return accessDenied(context, { success: false, error: "find_tools is not available to this key" });
        }
        const out: Record<string, unknown> = {};
        if (describe?.length) {
          const definitions = [];
          const missing = [];
          for (const name of describe) {
            const entry = usable(registry, auth, name);
            if (!entry) missing.push(notAvailable(name));
            else definitions.push({ name, description: entry.tool.description ?? "", input_schema: inputSchema(entry.tool) });
          }
          out.definitions = definitions;
          if (missing.length) out.not_available = missing;
        }
        if (query?.trim()) {
          out.tools = search(registry, auth, query);
          if (!(out.tools as unknown[]).length) out.note = "No tool matched. Try other words, or fewer.";
        }
        if (!describe?.length && !query?.trim()) {
          out.error = "Give a query (what you want to do) or describe (tool names).";
        }
        return JSON.stringify(out, null, 2);
      },
    },

    callTool: {
      name: CALL_TOOL,
      description:
        "Run a Trinity tool that is not listed to you, by name, with its arguments. Find the tool and its " +
        "arguments with find_tools first. It runs with exactly the rules a direct call would have; a tool " +
        "turned off for you is refused.",
      parameters: z.object({
        tool: z.string().max(128).describe("The tool's name, as find_tools gives it."),
        arguments: z.record(z.string(), z.unknown()).optional()
          .describe("The tool's arguments, as its definition describes them."),
      }),
      execute: async (
        { tool, arguments: args }: { tool: string; arguments?: Record<string, unknown> },
        context?: ToolCallContext
      ): Promise<unknown> => {
        const auth = context?.session;
        if (!isCoreSession(auth)) {
          return accessDenied(context, { success: false, error: "call_tool is not available to this key" });
        }
        const entry = usable(registry, auth, tool);
        if (!entry) {
          const reason = isDenied(auth, tool)
            ? `Tool '${tool}' is turned off for this agent.`
            : notAvailable(tool);
          // The audit row names the real tool, as a direct call's would.
          if (registry.has(tool) && !FINDER_TOOLS.has(tool)) {
            logToolCall(tool, auth, 0, false, `refused through call_tool: ${reason}`,
              resolveTargetId(args) ?? registry.get(tool)?.auditTargetId, context?.requestId, true);
          }
          return accessDenied(context, { success: false, error: reason, tool });
        }
        // The target's own schema, as FastMCP validates a direct call.
        let parsed: unknown = args ?? {};
        const params = entry.tool.parameters as
          | { "~standard"?: { validate: (v: unknown) => unknown } }
          | undefined;
        if (params?.["~standard"]) {
          const result = (await params["~standard"].validate(args ?? {})) as {
            value?: unknown;
            issues?: { message: string; path?: readonly unknown[] }[];
          };
          if (result.issues) {
            const issues = result.issues
              .map((i) => `${(i.path ?? []).map((p) => String((p as { key?: unknown })?.key ?? p)).join(".") || "arguments"}: ${i.message}`)
              .join("; ");
            return toolFailed(context, {
              success: false,
              error: `Tool '${tool}' parameter validation failed: ${issues}. See its definition with find_tools.`,
            });
          }
          parsed = result.value;
        }
        // A context of its own, so the target's outcome is the target's row;
        // the session (key, turn) is the same object a direct call gets.
        const inner: ToolCallContext = { ...context, outcome: undefined };
        const result = await entry.tool.execute(parsed, inner);
        if (inner.outcome) context && (context.outcome = inner.outcome);
        if (inner.requestId && context) context.requestId = inner.requestId;
        return result;
      },
    },
  };
}
