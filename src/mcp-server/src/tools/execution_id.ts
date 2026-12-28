/**
 * #2392 — the execution id an effect tool sends to the backend.
 *
 * The agent's MCP config sends `X-Trinity-Execution-Id` on every request: the
 * current turn's execution id, or the literal `manual` for an interactive
 * session with no execution (forwarded as-is; the backend interprets it).
 * fastmcp re-runs `authenticate` on every POST, so the value on the auth
 * context is per-request. The agent-supplied `execution_id` param remains a
 * fallback for agent images that predate the header.
 */
import type { McpAuthContext } from "../types.js";

export const EXECUTION_ID_HEADER = "x-trinity-execution-id";

// 128 matches the backend's `execution_id` max_length, so an over-long value is
// dropped here instead of failing Pydantic validation downstream.
const EXECUTION_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

/** Trimmed header value, or undefined when absent or malformed (ignored, never an error). */
export function parseExecutionIdHeader(value: string | undefined): string | undefined {
  const v = value?.trim();
  return v && EXECUTION_ID_RE.test(v) ? v : undefined;
}

export type ExecutionIdHeaderClass = "absent" | "ok" | "malformed";

/**
 * #5459: absent (no header), ok, or malformed — present but failing the format
 * rule after trimming, which includes empty and whitespace-only (an unset
 * `{env:}` reference resolves to empty).
 */
export function classifyExecutionIdHeader(value: string | undefined): ExecutionIdHeaderClass {
  if (value === undefined) return "absent";
  return parseExecutionIdHeader(value) === undefined ? "malformed" : "ok";
}

let warnedMalformed = false;

/** The value's form, from its prefix only — the value itself is never logged. */
function malformedShape(value: string): string {
  const v = value.trim();
  if (!v) return "empty";
  if (v.startsWith("${")) return "placeholder";
  if (v.startsWith("{env:")) return "env-reference";
  return "other";
}

/**
 * #5459: a present-but-malformed header is still ignored (the id is absent),
 * but logged once per process so a runtime that sends an unresolved
 * placeholder is visible. Never logs the raw value: a misconfigured config
 * could put a token there.
 */
export function noteMalformedExecutionIdHeader(value: string | undefined, agentName: string | undefined): void {
  if (warnedMalformed || value === undefined || classifyExecutionIdHeader(value) !== "malformed") return;
  warnedMalformed = true;
  console.warn(
    `[execution-id] ignored a malformed X-Trinity-Execution-Id header (agent=${agentName || "unknown"}, ` +
      `length=${value.length}, shape=${malformedShape(value)}); later occurrences are not logged`
  );
}

export function resetMalformedWarningForTests(): void {
  warnedMalformed = false;
}

/**
 * #3232: the one format rule for an execution id — the header's own — so a
 * model-typed `execution_id` is held to the same check before it is forwarded.
 */
export function isWellFormedExecutionId(value: string | undefined): boolean {
  return value !== undefined && EXECUTION_ID_RE.test(value);
}

export const MANUAL_EXECUTION_ID = "manual";

/**
 * Header value wins; the agent-supplied param is the fallback. `manual` is
 * honoured only from the header (the platform-written config): a model typing
 * it as the param would otherwise skip the pull-mode refusal.
 */
export function resolveExecutionId(
  authContext: McpAuthContext | undefined,
  paramValue: string | undefined
): string | undefined {
  if (authContext?.executionId) return authContext.executionId;
  return paramValue === MANUAL_EXECUTION_ID ? undefined : paramValue;
}
