/**
 * MCP Audit Logging (SEC-001 Phase 3)
 *
 * Fire-and-forget audit logging for MCP tool calls. POSTs entries to the
 * backend's internal audit endpoint (/api/internal/audit) using the shared
 * internal secret (C-003).
 *
 * Design constraints:
 * - Never block or delay tool execution — audit is best-effort
 * - Never throw — errors are logged to stderr and swallowed
 * - Captures tool name, MCP auth context, timing, and success/failure
 */

import type { McpAuthContext, ToolOutcome } from "./types.js";
import { ApiError } from "./client.js";
import { runInTurn } from "./turn-context.js";

/**
 * Where audit rows go. Injected by `createServer` (#2807) so the server's
 * backend URL is the single source of truth and a test can point the wrapper at
 * a stub backend; the defaults are what this module read from the environment
 * before injection existed, so a caller that never configures it is unchanged.
 */
interface AuditConfig {
  apiUrl: string;
  secret: string;
}
let auditConfig: AuditConfig = {
  apiUrl: process.env.TRINITY_API_URL || "http://localhost:8000",
  secret: process.env.INTERNAL_API_SECRET || "",
};
export function configureAudit(config: Partial<AuditConfig>): void {
  auditConfig = { ...auditConfig, ...config };
}

interface AuditEntry {
  event_type: string;
  event_action: string;
  source: string;
  mcp_key_id?: string;
  mcp_key_name?: string;
  mcp_scope?: string;
  actor_agent_name?: string;
  /**
   * #848: an email-verified anonymous session has no key and no agentName, so
   * without this the row records only mcp_scope:"anonymous" — unattributable.
   * The verified email is the only identity such a caller has.
   */
  actor_email?: string;
  target_type?: string;
  target_id?: string;
  request_id?: string;
  details?: Record<string, unknown>;
}

/**
 * Audit-wrapper call context (#905). The session is the MCP auth context; a
 * tool may also stamp a per-call `requestId` here (e.g. the git tools) — the
 * wrapper then carries it onto the `mcp_operation` row so it joins the backend
 * row created by the same forwarded X-Request-ID.
 */
export interface ToolCallContext {
  session?: McpAuthContext;
  requestId?: string;
  /**
   * #2807: a RETURNED outcome. A deny site stamps it through
   * `access.ts::accessDenied`, a returned non-denial failure through
   * `toolFailed` (#4026); `withAudit` reads it after `execute`, because a
   * failure the tool returns is not one it throws — without the stamp every
   * returned refusal on the surface was audited as `success: true`.
   */
  outcome?: ToolOutcome;
  /**
   * ent#1760: the call did not refuse, but it is not known to have made the
   * change: it may have run (a rate limit after dispatch), it started nothing
   * new (the run is already in flight), it waits for someone's approval, or
   * only some of its changes landed. Marked on the result as `unsure`; the
   * audit row is untouched, because the call did not fail.
   */
  unsure?: boolean;
}

/** #4026: the row reason when a failure site names none and its envelope has no `error`. */
const FAILED_FALLBACK_REASON = "Tool call failed";

const nonEmpty = (v: unknown): v is string => typeof v === "string" && v.length > 0;

/**
 * Serialise a returned failure envelope AND record that this call failed
 * (#4026): the non-denial twin of `access.ts::accessDenied`.
 *
 * A tool that never throws (its JSON result IS the contract an agent parses)
 * used to be audited `success: true` whenever it returned a refusal, because
 * `withAudit` labels a call by throw/no-throw. This writes
 * `context.outcome = { kind: "failed", reason }` on the PER-CALL context and
 * returns `JSON.stringify(envelope, null, 2)` — the serialisation every
 * adopting site already used — so the caller's bytes do not change.
 *
 * - `failed` is NOT a denial: the row reads `success: false` with no `denied`
 *   key. An authorization refusal goes through `accessDenied`, never here.
 * - A denial wins. If this call was already stamped `denied`, the stamp is
 *   left exactly as it is (kind and reason), so a denial is never downgraded.
 * - The reason is `auditReason`, else `envelope.error`, else a fixed fallback,
 *   skipping anything that is not a non-empty string: `logToolCall` drops an
 *   empty `error`, which would leave a failure row with no reason. Pass a SHORT
 *   `auditReason` (`HTTP 409: status 'refused'`) rather than letting a
 *   paragraph of caller guidance land on the row.
 * - `outcomeUnknown` (#4250): the call failed, but the change may have been made.
 *   The row still reads `success: false`; the result is marked `unsure`.
 * - Never stamp `context.session`: it is shared by every call on the session.
 */
export function toolFailed(
  context: ToolCallContext | undefined,
  envelope: Record<string, unknown>,
  auditReason?: string,
  { outcomeUnknown = false }: { outcomeUnknown?: boolean } = {}
): string {
  if (context && context.outcome?.kind !== "denied") {
    const reason = nonEmpty(auditReason)
      ? auditReason
      : nonEmpty(envelope.error)
        ? envelope.error
        : FAILED_FALLBACK_REASON;
    context.outcome = { kind: "failed", reason, ...(outcomeUnknown ? { unknown: true } : {}) };
  }
  return JSON.stringify(envelope, null, 2);
}

/**
 * ent#1760: where a tool result says that the call did not work, for a client
 * that acts on the answer (the Trinity assistant). It rides in the result's
 * `_meta`, outside the text, so the text every caller parses is byte-identical,
 * `isError` is untouched, and nothing changes for a client that ignores it.
 */
export const OUTCOME_META_KEY = "ai.trinity/outcome";

/**
 * A returned answer that is the failure envelope at its top level:
 * `{"success": false, ...}`. A list, or a row inside an answer that itself
 * reads `success: false`, is an answer, not a failure.
 */
export function isFailureEnvelope(text: string): boolean {
  if (!/"success":\s*false/.test(text)) return false;
  try {
    const data: unknown = JSON.parse(text);
    return !!data && typeof data === "object" && !Array.isArray(data) && (data as { success?: unknown }).success === false;
  } catch {
    return false;
  }
}

/**
 * ent#1760: mark a call that did not work on its MCP result. The outcome is the
 * one the audit row is written from (`accessDenied` → `denied`, `toolFailed` →
 * `failed`), else `unsure` for an answer `toolUnsure` serialised, else a
 * returned failure envelope that stamped nothing (`failed`). This, at registration, is the
 * net for every answer whose top level says it failed; the source guard in
 * `tool-outcome.test.ts` keeps the other refusal shapes going through the stamp.
 * Applied where every tool is registered (`server.ts::addToolWithAudit`), so a
 * tool added later is covered with no list to keep. The text is returned as is.
 */
export function withOutcome<T>(
  execute: (params: T, context?: ToolCallContext) => Promise<string>
): (params: T, context?: ToolCallContext) => Promise<string | OutcomeResult> {
  return async (params: T, context?: ToolCallContext) => {
    const ctx: ToolCallContext = context ?? {};
    const result = await execute(params, ctx);
    if (typeof result !== "string") return result;
    // A stamp wins, then the tool's own `unsure`, then the net: a body that reads `success: false` in an
    // answer the tool called unsure (some of it landed) is still unsure, never a refusal.
    const stamped = ctx.outcome?.unknown ? "unsure" : ctx.outcome?.kind;
    const kind = stamped ?? (ctx.unsure ? "unsure" : isFailureEnvelope(result) ? "failed" : undefined);
    if (!kind) return result;
    return { content: [{ type: "text", text: result }], _meta: { [OUTCOME_META_KEY]: kind } };
  };
}

/**
 * ent#1760: serialise an answer that is not known to have made the change (see
 * `ToolCallContext.unsure`) and mark the call so. The bytes are what
 * `JSON.stringify(value, null, 2)` gives; nothing is written to the audit row.
 */
export function toolUnsure(context: ToolCallContext | undefined, value: Record<string, unknown>): string {
  if (context) context.unsure = true;
  return JSON.stringify(value, null, 2);
}

/** A tool result carrying its outcome (the MCP `CallToolResult` shape FastMCP accepts). */
export interface OutcomeResult {
  content: { type: "text"; text: string }[];
  _meta: Record<string, string>;
}

/**
 * Resolve the audit target_id from a tool's params. Most agent-scoped tools
 * take the agent as `agent_name`; a few use `name`. Defensive — returns
 * undefined when neither is a string, so non-agent tools log no target.
 */
export function resolveTargetId(params: unknown): string | undefined {
  if (params && typeof params === "object") {
    const p = params as Record<string, unknown>;
    if (typeof p.agent_name === "string") return p.agent_name;
    // #848: the connector tools take the agent as `agent`, not `agent_name`.
    // Must be checked BEFORE the generic `name` fallback — run_playbook has
    // both, and `name` there is the PLAYBOOK, which the caller then stamps as
    // target_type:"agent". That mis-attributed the audit row rather than merely
    // leaving it empty.
    if (typeof p.agent === "string") return p.agent;
    if (typeof p.name === "string") return p.name;
  }
  return undefined;
}

/**
 * Post an audit entry to the backend. Fire-and-forget — never throws.
 */
async function postAudit(entry: AuditEntry): Promise<void> {
  try {
    if (!auditConfig.secret) {
      // No secret configured — skip silently (local dev without docker)
      return;
    }

    const response = await fetch(`${auditConfig.apiUrl}/api/internal/audit`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Internal-Secret": auditConfig.secret,
      },
      body: JSON.stringify(entry),
    });

    if (!response.ok) {
      console.error(
        `[audit] POST /api/internal/audit failed: ${response.status} ${response.statusText}`
      );
    }
  } catch (error) {
    // Swallow — audit failures must never affect tool execution
    console.error(`[audit] failed to post audit entry:`, error);
  }
}

/**
 * #4060: a keyed MCP session was revived after the server lost it (restart or
 * idle reap). Carries the key identity `authenticate` resolved and only the
 * 8-character prefix of the outer session id — never the full id.
 */
export function logSessionRevival(auth: McpAuthContext, sessionPrefix: string): void {
  void postAudit({
    event_type: "mcp_operation",
    event_action: "session_revived",
    source: "mcp",
    mcp_key_id: auth.keyId,
    mcp_key_name: auth.keyName,
    mcp_scope: auth.scope,
    actor_agent_name: auth.agentName,
    target_type: "mcp_session",
    target_id: sessionPrefix,
    details: { session_id_prefix: sessionPrefix, outcome: "revived" },
  });
}

/**
 * Log an MCP tool call. Called by the audit wrapper in server.ts.
 */
export function logToolCall(
  toolName: string,
  authContext: McpAuthContext | undefined,
  durationMs: number,
  success: boolean,
  errorMessage?: string,
  targetId?: string,
  requestId?: string,
  denied?: boolean
): void {
  const details: Record<string, unknown> = {
    tool: toolName,
    duration_ms: durationMs,
    success,
  };
  if (errorMessage) {
    details.error = errorMessage;
  }
  // #2807: a refused call is distinguishable from a crashed one.
  if (denied) {
    details.denied = true;
  }

  // #905: target_id (the agent the tool acted on, resolved from params) and
  // request_id (the per-call correlation id a tool forwarded as X-Request-ID)
  // were both previously dropped — "we don't have params here". The wrapper now
  // passes them through so the row attributes the action AND joins to the
  // backend row triggered by the same id.
  const entry: AuditEntry = {
    event_type: "mcp_operation",
    event_action: "tool_call",
    source: "mcp",
    mcp_key_id: authContext?.keyId,
    mcp_key_name: authContext?.keyName,
    mcp_scope: authContext?.scope,
    actor_agent_name: authContext?.agentName,
    // #848: falls back to the verified email for keyless inline-auth callers.
    actor_email:
      (authContext?.userEmail as string | undefined) ??
      (authContext?.verifiedEmail as string | undefined),
    target_type: targetId ? "agent" : undefined,
    target_id: targetId,
    request_id: requestId,
    details,
  };

  // Fire and forget — don't await in the calling code path
  postAudit(entry).catch(() => {});
}

/**
 * Wrap a tool's execute function with audit logging.
 *
 * Returns a new execute function that:
 * 1. Records start time
 * 2. Calls original execute
 * 3. Fires audit log (non-blocking)
 * 4. Returns original result
 */
export function withAudit<T>(
  toolName: string,
  execute: (params: T, context?: ToolCallContext) => Promise<string>,
  boundTargetId?: string
): (params: T, context?: ToolCallContext) => Promise<string> {
  return async (params: T, context?: ToolCallContext) => {
    const start = Date.now();
    // #2807: hand `execute` a defined object, so a returned outcome always has
    // somewhere to land (FastMCP always passes one; a direct call may not).
    const ctx: ToolCallContext = context ?? {};
    const authContext = ctx.session;
    // #846: dedicated chat_with_<slug> tools carry no `agent_name` param — the
    // target agent is bound into the tool at registration. Fall back to that
    // bound id so the audit row still attributes the action to the right agent.
    const targetId = resolveTargetId(params) ?? boundTargetId;

    try {
      // ent#926: every backend call the tool makes carries this request's turn.
      const result = await runInTurn(authContext?.executionId, () => execute(params, ctx));
      // Read requestId AND outcome AFTER execute: a tool (e.g. git.ts) stamps
      // the former on the shared context object so this row carries the same
      // id it forwarded; a deny site (access.ts::accessDenied, #2807) or a
      // returned-failure site (toolFailed, #4026) stamps the latter, because a
      // RETURNED refusal is not a thrown one — without the stamp the wrapper
      // labelled every such call `success: true`. Only `denied` sets `denied`.
      const outcome = ctx.outcome;
      logToolCall(
        toolName,
        authContext,
        Date.now() - start,
        outcome === undefined,
        outcome?.reason,
        targetId,
        ctx.requestId,
        outcome?.kind === "denied"
      );
      return result;
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      // A backend 403 surfaced as a throw is a refusal too: `denied` means
      // "refused for authorization", by the MCP gate or by the backend.
      const denied =
        ctx.outcome?.kind === "denied" || (error instanceof ApiError && error.status === 403);
      logToolCall(toolName, authContext, Date.now() - start, false, msg, targetId, ctx.requestId, denied);
      throw error;
    }
  };
}
