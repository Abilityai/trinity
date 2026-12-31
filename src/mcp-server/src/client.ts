/**
 * Trinity API Client
 *
 * Typed client for communicating with the Trinity Backend API.
 */

import { isSignInGrant } from "./sign-in-token.js";
import { readNarrowingOf, turnFetch } from "./turn-context.js";
import type {
  StartAgentResult,
  Agent,
  AgentConfig,
  ChatResponse,
  ChatMessage,
  Template,
  TokenResponse,
  AgentAccessInfo,
  SshAccessResponse,
  AgentTemplateInfo,
  Schedule,
  ScheduleCreate,
  ScheduleUpdate,
  ScheduleExecution,
  ScheduleToggleResult,
  AgentAutonomyStatus,
  AgentRunLimits,
  AgentRunLimitsUpdate,
  AgentRunLimitsSetResult,
  ScheduleTriggerResult,
  ActivityTimelineResponse,
  OperatorQueueAskReadback,
  OperatorAskCreate,
  OperatorAskWithdraw,
  OperatorAskReceipt,
  OperatorQueueItem,
  OperatorQueueListResponse,
  CompatibilityReport,
  AgentFileTreeResponse,
  ReportSummary,
  FanOutBatchStatus,
  FanOutDispatchResult,
  FanOutTimeoutReceipt,
  LoopStatus,
  ExecutionSearchParams,
  ExecutionSearchResult,
} from "./types.js";
import { readNotResend } from "./delegation_contract.js";

/** Caller-declared idempotency key on a group send (abilityai/trinity-enterprise#665). */
type GroupIntentFields = {
  idempotency_key?: string;
  idempotency_ttl?: number;
  execution_id?: string;
};

/** Present on a send result only when the request carried an idempotency_key. */
type IntentResult = {
  sent?: boolean;
  suppressed_by?: string;
  first_sent_at?: string | null;
  first_execution_id?: string | null;
};

/** Drop undefined fields so a keyless request body is unchanged. */
function definedOnly<T extends object>(o: T | undefined): Partial<T> {
  return Object.fromEntries(
    Object.entries(o ?? {}).filter(([, v]) => v !== undefined)
  ) as Partial<T>;
}

/**
 * Debug logging utility - only logs in development mode
 * Set DEBUG_MCP_CLIENT=true or NODE_ENV=development to enable
 */
const DEBUG = process.env.DEBUG_MCP_CLIENT === 'true' || process.env.NODE_ENV === 'development';

function debugLog(...args: any[]) {
  if (DEBUG) {
    console.log('[DEBUG]', ...args);
  }
}

function namedCode(body: string): string | undefined {
  try {
    const detail = (JSON.parse(body) as { detail?: { code?: unknown; error?: unknown } } | null)?.detail;
    return [detail?.code, detail?.error].find((v): v is string => typeof v === "string" && v.length > 0);
  } catch {
    return undefined;
  }
}

/**
 * Typed error thrown by `request()` on a non-2xx response (#905). Carries the
 * HTTP status and the conflict-classification headers the git endpoints set
 * (`X-Conflict-Type`/`X-Conflict-Class`), so a tool can branch on the conflict
 * type (e.g. "use chat_with_agent") without parsing the free-form detail string.
 *
 * Backward-compatible: `.message` keeps the historical `API error (<status>): <body>`
 * shape, so existing callers/tests that match on the message still work, and
 * `instanceof Error` holds.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly conflictType?: string;
  readonly conflictClass?: string;
  /**
   * The raw response body, retained verbatim (ent#443).
   *
   * The message already embeds it, but a caller that needs to tell a SERVING
   * module's own refusal from the ABSENCE of that module has to parse it —
   * a served refusal authors `detail: {code, …}` while absence is a plain
   * string (FastAPI's own "Not Found", or an entitlement gate's sentence).
   * Re-deriving the body by regex off the message is the kind of thing that
   * breaks the day the message format changes, so it is kept as a field.
   */
  readonly body: string;
  /**
   * #4892: the run a refusal points at — the schedule trigger's
   * `already_running` 409 names the run in flight in `X-Execution-Id`.
   */
  readonly executionId?: string;
  /**
   * The backend's own name for this refusal, when it gave one: the
   * `X-Trinity-Error-Code` header, else `detail.code` or `detail.error`. A
   * status alone does not say whether anything ran
   * (abilityai/trinity-enterprise#1753).
   */
  readonly code?: string;

  constructor(status: number, body: string, headers?: Headers) {
    super(`API error (${status}): ${body}`);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
    this.conflictType = headers?.get("X-Conflict-Type") ?? undefined;
    this.conflictClass = headers?.get("X-Conflict-Class") ?? undefined;
    this.executionId = headers?.get("X-Execution-Id") || undefined;
    this.code = headers?.get("X-Trinity-Error-Code") || namedCode(body);
  }
}

/**
 * trinity-enterprise#1412: a chat this server stopped waiting for, with nothing
 * decided about its run. Thrown only where the caller asked to recover the run
 * itself (`chat(…, {recovery: "claim"})`, the keyless connector chat): it then
 * reads which run its own idempotency claim names and answers a receipt.
 * `waitedMs` is the wait that ended.
 */
export class ChatWaitEnded extends Error {
  readonly waitedMs: number;

  constructor(waitedMs: number) {
    super(`No answer within ${waitedMs}ms; the run may still be going.`);
    this.name = "ChatWaitEnded";
    this.waitedMs = waitedMs;
  }
}

/** What an idempotency claim says about its run (trinity-enterprise#1412). */
export interface ConnectorClaim {
  state: "none" | "in_flight" | "completed";
  execution_id?: string;
}

/**
 * One read of a connector run's result (trinity-enterprise#1412). `unavailable`
 * is "this instance serves no result read"; `not_found` is the route's own
 * answer for a run the caller did not start. A gate answer keeps its shape
 * (trinity#3274).
 */
export type ConnectorResultRead =
  | { kind: "result"; body: Record<string, unknown> }
  | { kind: "gate"; gate: GateResult }
  | { kind: "not_found" }
  | { kind: "unavailable" };

/** The code the result-read route answers for a run that is not the caller's. */
export const RUN_NOT_FOUND_CODE = "run_not_found";
/** The door's "no access" to a person signed in from an app: `mcp_sign_in_gate.NO_ACCESS`. */
export const NO_ACCESS_CODE = "sign_in_no_access";

/**
 * The operator floor's refusal (trinity-enterprise#837): a Workspace-only
 * account is refused on operator routes with `403 {detail: {code:
 * "workspace_only"}}`. A read that degrades to "none" on failure must pass this
 * one through, or the caller reports a missing permission or a missing agent
 * instead of the account's real situation.
 */
export function isWorkspaceOnlyRefusal(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 403) return false;
  try {
    const parsed = JSON.parse(err.body) as { detail?: unknown };
    const d = (parsed?.detail ?? parsed) as { code?: unknown } | null;
    return d?.code === "workspace_only";
  } catch {
    return false;
  }
}

/**
 * Default trigger set for the #914 `/chat` recovery lookup.
 *
 * Deliberately NOT widened to cover `/task` (#2661). `/chat` never produces a
 * `self_task` row, so adding it here would buy that route nothing and cost it
 * correctness: `/task` is unqueued, so a `self_task` row can be RUNNING while a
 * `/chat` sits queued, and the `/chat` abort would then attribute it. The
 * trigger set is a per-call-site argument for exactly this reason.
 */
/** The filters `GET /api/operator-queue` takes (trinity-enterprise#815). */
export interface OperatorQueueListParams {
  status?: string;
  type?: string;
  priority?: string;
  agent_name?: string;
  since?: string;
  limit?: number;
  offset?: number;
  /** Narrowing only: one `agent_names` query parameter per name. */
  agent_names?: string[];
  /** Keyset walk: "start", then each page's `next_cursor`. */
  cursor?: string;
}

/**
 * The request target (path + query) `listOperatorQueue` sends. Exported so the
 * tool can measure the exact request before it sends it and refuse one too
 * large for an HTTP request line (trinity-enterprise#815).
 */
export function operatorQueueListTarget(params: OperatorQueueListParams = {}): string {
  const sp = new URLSearchParams();
  if (params.status) sp.set("status", params.status);
  if (params.type) sp.set("type", params.type);
  if (params.priority) sp.set("priority", params.priority);
  if (params.agent_name) sp.set("agent_name", params.agent_name);
  if (params.since) sp.set("since", params.since);
  if (params.limit !== undefined) sp.set("limit", String(params.limit));
  if (params.offset !== undefined) sp.set("offset", String(params.offset));
  for (const name of params.agent_names ?? []) sp.append("agent_names", name);
  if (params.cursor !== undefined) sp.set("cursor", params.cursor);
  const qs = sp.toString();
  return `/api/operator-queue${qs ? `?${qs}` : ""}`;
}

export interface ReportListParams {
  report_type?: string;
  hours?: number;
  search?: string;
  agent?: string;
  limit?: number;
  offset?: number;
  /** #3300: narrowing-only, one query parameter per name (the ent#815 shape). */
  agent_names?: string[];
}

/** The request target for `GET /api/reports` — exported so the tool can bound
 * its size before sending (#3300, as `operatorQueueListTarget`). */
export function reportListTarget(params: ReportListParams = {}): string {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (k === "agent_names") continue;
    if (v !== undefined && v !== null && v !== "") qs.append(k, String(v));
  }
  for (const name of params.agent_names ?? []) qs.append("agent_names", name);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return `/api/reports${suffix}`;
}

export const CHAT_RECOVERY_TRIGGERS = ["mcp", "agent"] as const;

/** #2661: `/task` additionally sees `self_task` rows (SELF-EXEC-001). */
export const TASK_RECOVERY_TRIGGERS = ["mcp", "agent", "self_task"] as const;

/**
 * #914 pure matcher for the dispatch-timeout recovery lookup. Extracted from
 * `TrinityClient.findRecentMcpExecution` so a unit test can drive it
 * without spinning up a real backend.
 *
 * Selects the execution row that:
 *   - is in a non-terminal status (`queued`, `running`, `pending_retry`)
 *   - was triggered via MCP (`opts.triggers`, default `{mcp, agent}`)
 *   - carries the calling key's `source_mcp_key_id` when one was supplied
 *     (rows with no key id pass — older backends or pre-AUDIT-001 rows)
 *   - carries exactly `opts.message` when one was supplied (#2661)
 *   - started within the last `windowMs`
 *
 * **Ambiguity yields `undefined` (#2661).** The pre-#2661 shape returned
 * `matches[0]` — the newest survivor. On the queue-serialised `/chat` route
 * that was near-unambiguous; on `/task`, which exists to run N tasks
 * concurrently, every filter above is IDENTICAL across one caller's concurrent
 * tasks, so "newest wins" hands caller A the execution_id of caller B's task.
 * A then polls and acts on a well-formed FOREIGN result — silent wrong data,
 * strictly worse than the loud `fetch failed` this feature replaces. Returning
 * nothing reproduces the pre-#914 behaviour for that call, so refusing to guess
 * is never worse than not having the receipt at all.
 *
 * Returns `undefined` when nothing matches OR when the match is not provably
 * ours; the caller falls back to a clearer error instead of a wrong id.
 */
export function pickRecentMcpExecution(
  executions: ScheduleExecution[],
  opts: {
    mcpKeyId?: string;
    now?: number;
    windowMs?: number;
    /** Accepted `triggered_by` values. Per call site — see the two constants above. */
    triggers?: readonly string[];
    /** #2661 discriminator: the exact message this call dispatched. */
    message?: string;
  } = {},
): ScheduleExecution | undefined {
  const now = opts.now ?? Date.now();
  const windowMs = opts.windowMs ?? 30_000;
  const cutoffMs = now - windowMs;
  const triggers = new Set(opts.triggers ?? CHAT_RECOVERY_TRIGGERS);
  // `pending` is not a TaskExecutionStatus the backend ever writes (models.py
  // TaskExecutionStatus is queued/running/success/failed/cancelled/skipped/
  // pending_retry); it is kept only so an older backend cannot regress, while
  // `pending_retry` — a REAL non-terminal state the original set omitted — is
  // now covered.
  const nonTerminal = new Set(["pending", "queued", "running", "pending_retry"]);
  const matches = executions.filter((e) => {
    if (!nonTerminal.has(e.status)) return false;
    if (!triggers.has(e.triggered_by)) return false;
    if (opts.mcpKeyId && e.source_mcp_key_id && e.source_mcp_key_id !== opts.mcpKeyId) {
      return false;
    }
    // Exact match, not prefix: the MCP `task()`/`chat()` bodies never carry
    // `files`, so `process_task_file_uploads` (which appends a file block to
    // request.message before the row is created) cannot apply to these rows.
    if (opts.message !== undefined && e.message !== opts.message) return false;
    const started = Date.parse(e.started_at);
    if (Number.isNaN(started) || started < cutoffMs) return false;
    return true;
  });
  // Newest first — backend returns DESC by started_at, but sort defensively
  // in case the contract drifts.
  matches.sort((a, b) => Date.parse(b.started_at) - Date.parse(a.started_at));
  // More than one survivor means the filters could not identify THIS call.
  // Emit nothing rather than the newest guess (see the ambiguity note above).
  if (matches.length > 1) return undefined;
  return matches[0];
}

/** #2670: the trigger a fan-out subtask row carries (`fan_out_service.py`). */
export const FAN_OUT_RECOVERY_TRIGGERS = ["fan_out"] as const;

/**
 * #2670 pure matcher for the fan-out dispatch-timeout recovery lookup.
 *
 * The batch analogue of `pickRecentMcpExecution`, and the difference is what
 * makes it tractable: a fan-out stamps ONE `fan_out_id` on all N of its rows,
 * so "which row is mine" — the question that forced #2661's >1-candidate
 * refusal — is not asked at all. Finding ANY row of the batch finds the batch.
 * N surviving rows is the EXPECTED shape here, not ambiguity.
 *
 * Ambiguity is therefore redefined, not dropped: **more than one distinct
 * `fan_out_id`** means two of the caller's batches are in the window and the
 * filters cannot say which is this call's, so nothing is returned. Same rule as
 * #2661 ("a wrong id is worse than none"), measured on the right unit.
 *
 * Filters, and why each is needed:
 *   - `triggered_by === "fan_out"` — the only trigger a subtask row carries, so
 *     no other route's rows can be attributed to a batch;
 *   - `fan_out_id` present — a row with none cannot identify a batch;
 *   - `source_mcp_key_id` matches when supplied (rows with none pass, for an
 *     older backend);
 *   - the row's `message` is one this call dispatched — the per-call
 *     discriminator #2661 established, and a fan-out has N of them, so it is a
 *     STRONGER filter here than on a single-message route;
 *   - started within `windowMs` — derived from the abort budget by the caller,
 *     never a fixed constant (#2661: a fixed window turned raising the timeout
 *     knob into a silent kill-switch for every receipt).
 *
 * Status is deliberately NOT filtered. On `/chat` and `/task` a terminal row is
 * evidence the receipt is unnecessary; here, by the time the gateway gives up,
 * some subtasks have usually finished while others run — a batch is a mix by
 * construction, and requiring non-terminal rows would drop exactly the batches
 * furthest along. The window is what bounds staleness.
 */
export function pickRecentFanOut(
  executions: ScheduleExecution[],
  opts: {
    mcpKeyId?: string;
    now?: number;
    windowMs?: number;
    triggers?: readonly string[];
    /** The messages THIS call dispatched. Empty/absent skips the discriminator. */
    messages?: readonly string[];
  } = {},
): { fan_out_id: string; execution_ids: string[] } | undefined {
  const now = opts.now ?? Date.now();
  const windowMs = opts.windowMs ?? 30_000;
  const cutoffMs = now - windowMs;
  const triggers = new Set(opts.triggers ?? FAN_OUT_RECOVERY_TRIGGERS);
  const wanted = opts.messages && opts.messages.length
    ? new Set(opts.messages)
    : undefined;

  const byBatch = new Map<string, string[]>();
  for (const e of executions) {
    if (!e.fan_out_id) continue;
    if (!triggers.has(e.triggered_by)) continue;
    if (opts.mcpKeyId && e.source_mcp_key_id && e.source_mcp_key_id !== opts.mcpKeyId) {
      continue;
    }
    if (wanted && !wanted.has(e.message)) continue;
    const started = Date.parse(e.started_at);
    if (Number.isNaN(started) || started < cutoffMs) continue;
    const ids = byBatch.get(e.fan_out_id) ?? [];
    ids.push(e.id);
    byBatch.set(e.fan_out_id, ids);
  }

  // Two batches of ours in the same window: the filters identified the caller,
  // not the call. Refusing degrades to the pre-#2670 behaviour for this call,
  // which is never worse than not having the receipt at all.
  if (byBatch.size !== 1) return undefined;
  const [fanOutId, executionIds] = [...byBatch.entries()][0];
  return { fan_out_id: fanOutId, execution_ids: executionIds };
}

/**
 * The error of a call whose wait ended and whose run was not found in a
 * narrowed list. The run may be one the list leaves out, so this must not read
 * as "nothing was started".
 */
function notFoundInNarrowedList(tool: string, agentName: string, waitedMs: number): string {
  return (
    `The wait for ${tool} on '${agentName}' ended (${waitedMs}ms) and its run was not found, but the list of ` +
    `runs is narrowed for now, because a turn that is not the owner's is running on this agent. The work may ` +
    `have started and may still be running. Do not send it again. When that turn has ended, read the list ` +
    `again with list_recent_executions(agent_name="${agentName}").`
  );
}

/**
 * #2661: pull `execution_id` out of a 409 idempotency-replay body.
 *
 * FastAPI serialises `HTTPException(detail={...})` as `{"detail": {...}}`, but
 * the shape is read defensively (detail-wrapped, bare, or a non-JSON string)
 * because this runs on an error path — a parser throwing here would replace a
 * recoverable 409 with an unrecoverable crash.
 */
/** Is this 409 body the idempotency layer's "the same request is in flight"? */
function isRequestInProgress(body: string): boolean {
  try {
    const parsed = JSON.parse(body) as unknown;
    const root = (parsed as { detail?: unknown })?.detail ?? parsed;
    return (root as { error?: unknown })?.error === "request_in_progress";
  } catch {
    return false;
  }
}

/** A run was asked for and has no id yet; the same call again reads and starts nothing. */
export class NoRunIdYet extends Error {}

/**
 * trinity-enterprise#1412: the same connector call is in flight and its run
 * has no id yet (the moment between the claim and the run's row). Nothing to
 * point at, so say what to do, in the words the tool uses when its own wait ends.
 */
function stillStartingError(agent: string): Error {
  return new NoRunIdYet(
    `The same request to "${agent}" is still starting. ` +
      "Call this tool again with the same arguments: that reads this request and starts no second run."
  );
}

export function extractIdempotencyExecutionId(body: string): string | undefined {
  try {
    const parsed = JSON.parse(body) as unknown;
    const root = (parsed as { detail?: unknown })?.detail ?? parsed;
    const id = (root as { execution_id?: unknown })?.execution_id;
    return typeof id === "string" && id ? id : undefined;
  } catch {
    return undefined;
  }
}

/**
 * #3245: a body the backend REPLAYED from an idempotency snapshot, marked.
 *
 * The backend says so in `X-Idempotent-Replay: true`, a header the model never
 * sees. A replayed receipt names a run that is live, succeeded or may still
 * report back (a run that ended failed/cancelled is no longer replayed, so an
 * identical re-send starts a new one) — the caller can tell "this is the run I
 * already started" from "this is a new run" only by this field. Present only
 * as positive evidence: its absence does not prove a fresh dispatch (the
 * client's own timeout-recovery receipts carry none).
 */
export type Replayable<T> = T & { idempotent_replay?: true };

export function markIdempotentReplay<T>(response: Response, body: T): Replayable<T> {
  const replayed = response.headers.get("X-Idempotent-Replay") === "true";
  if (!replayed || body === null || typeof body !== "object" || Array.isArray(body)) {
    return body as Replayable<T>;
  }
  return { ...body, idempotent_replay: true } as Replayable<T>;
}

/**
 * #2806: the backend refused an agent-to-agent hop past the chain-depth limit
 * (403, `detail.error === "inter_agent_depth_exceeded"`). Returned as a RESULT
 * rather than thrown, so the calling model reads "stop, do not retry or
 * re-route" instead of an opaque `API error (403)` it cannot tell apart from an
 * access denial.
 */
export interface DepthRefusal {
  status: "inter_agent_depth_exceeded";
  agent: string;
  depth?: number;
  max_depth?: number;
  /**
   * #4357: the hop that set the depth — the caller's deepest running execution
   * (`execution_id`, `chain_depth`, `triggered_by`, `source_agent`) or
   * `{kind: "event_claim", chain_depth}`. `null` when the backend could not
   * read it; absent from a backend that predates the field.
   */
  exhausted_by?: Record<string, unknown> | null;
  /** #4357: what lowers the depth, in one fixed sentence. */
  resets: string;
  retryable: false;
  message: string;
}

export const INTER_AGENT_DEPTH_EXCEEDED = "inter_agent_depth_exceeded";

/**
 * #4357: mirrors the backend's `InterAgentDepthExceeded.RESETS`. Used when the
 * refusal body carries no `resets` of its own. Kept equal to the backend's by
 * `tests/unit/test_4357_depth_resets_parity.py`.
 */
export const DEPTH_RESETS =
  "The depth falls when that execution finishes: every call you make counts " +
  "from the deepest of your executions still running. A turn a person starts " +
  "(a chat, an answered or cancelled ask) and a reminder start no depth of " +
  "their own, and a wake when a run you delegated ends stands where you stood " +
  "when you delegated.";

/**
 * #3244: a 429 from `/chat` that is NOT the admission refusal. Only
 * `X-Trinity-Error-Code: capacity` proves nothing was dispatched; the usage /
 * rate-limit 429 is raised after the agent ran the turn and its row was written
 * `failed`, so "wait and re-send" would repeat what the partial run did. A
 * RESULT that names that row, or — when the response names none — says the run
 * may have started.
 */
export interface RateLimitedRun {
  status: "rate_limited";
  agent: string;
  /** `X-Trinity-Error-Code` (e.g. `billing`); absent when the 429 carried none. */
  code?: string;
  /** The failed run, from `X-Trinity-Execution-Id`. */
  execution_id?: string;
  /** The agent's own error text. */
  error?: string;
  retryable: false;
  message: string;
}

export const CAPACITY_ERROR_CODE = "capacity";

/** An id safe to quote into a tool call the model is told to make. */
const EXECUTION_ID_SHAPE = /^[A-Za-z0-9_-]{1,128}$/;

/**
 * #3244: build the `RateLimitedRun` for a non-capacity 429. Never throws, and
 * never passes on the backend's own "Please retry." (the auto-switch body).
 */
export function parseRateLimitedRun(
  errorCode: string | null,
  executionId: string | null,
  body: string,
  agent: string,
): RateLimitedRun {
  let error: string | undefined;
  let switched = false;
  try {
    const parsed = JSON.parse(body) as unknown;
    const d = (parsed as { detail?: unknown })?.detail ?? parsed;
    if (typeof d === "string") {
      error = d;
    } else if (d && typeof d === "object") {
      const e = (d as { error?: unknown }).error;
      if (typeof e === "string") error = e;
      // #3470's exhausted-walk 429 carries `auto_switch: walk.summary()` — a
      // non-empty dict whose `switched` is false — so the key's presence alone
      // does not mean a switch happened. Read `switched` when the body says it;
      // fall back to presence only for bodies that predate the key.
      const autoSwitch = (d as { auto_switch?: unknown }).auto_switch;
      const switchedFlag = (autoSwitch as { switched?: unknown } | null | undefined)?.switched;
      switched = typeof switchedFlag === "boolean" ? switchedFlag : Boolean(autoSwitch);
    }
  } catch {
    // not JSON (a proxy's 429): nothing to quote
  }
  const id = executionId && EXECUTION_ID_SHAPE.test(executionId) ? executionId : undefined;
  return {
    status: "rate_limited",
    agent,
    ...(errorCode ? { code: errorCode } : {}),
    ...(id ? { execution_id: id } : {}),
    ...(error ? { error } : {}),
    retryable: false,
    message: id
      ? `The run on '${agent}' started and then failed on a usage or rate limit; it is recorded as failed. ` +
        `Part of the work may already be done, so do not re-send this message as it is. ` +
        (switched ? "The agent's subscription was switched after the failure. " : "") +
        `Read what happened with get_execution_result(agent_name="${agent}", execution_id="${id}") and decide from that.`
      : `'${agent}' answered with a rate limit (HTTP 429) that is not a queue-full refusal, so the run may have started. ` +
        `Do not re-send yet: look for your exact message in list_recent_executions(agent_name="${agent}") ` +
        `and read that run with get_execution_result.`,
  };
}

export function isRateLimitedRun(value: unknown): value is RateLimitedRun {
  return (value as { status?: unknown })?.status === "rate_limited";
}

/**
 * #2806: a `DepthRefusal` from a non-2xx response, or undefined for anything
 * else — including a 403 WITHOUT the code (access denial, SELF-EXEC-001), which
 * must keep throwing. Read defensively, like `extractIdempotencyExecutionId`:
 * this runs on an error path, and a parser that throws would replace a clean
 * refusal with a crash.
 */
export function parseDepthRefusal(
  status: number,
  body: string,
  agent: string,
): DepthRefusal | undefined {
  if (status !== 403) return undefined;
  try {
    const parsed = JSON.parse(body) as unknown;
    const d = ((parsed as { detail?: unknown })?.detail ?? parsed) as Record<string, unknown>;
    if (d?.error !== INTER_AGENT_DEPTH_EXCEEDED) return undefined;
    const hop = d.exhausted_by;
    const resets = typeof d.resets === "string" && d.resets ? d.resets : DEPTH_RESETS;
    return {
      status: INTER_AGENT_DEPTH_EXCEEDED,
      agent,
      depth: typeof d.depth === "number" ? d.depth : undefined,
      max_depth: typeof d.max_depth === "number" ? d.max_depth : undefined,
      exhausted_by:
        hop === null
          ? null
          : hop && typeof hop === "object" && !Array.isArray(hop)
            ? (hop as Record<string, unknown>)
            : undefined,
      resets,
      retryable: false,
      message:
        typeof d.message === "string" && d.message
          ? d.message
          : "Inter-agent chain depth limit reached. Do not retry this call or route it " +
            "through another agent; finish your turn and report back to your caller. " +
            resets,
    };
  } catch {
    return undefined;
  }
}

/**
 * #2973: the `DepthRefusal` a thrown `ApiError` carries, or undefined. For the
 * tools whose backend routes let the refusal propagate (loop start, schedule
 * trigger, event emit) — each renders it as a result, like chat does.
 */
export function depthRefusalFromError(
  error: unknown,
  agent: string,
): DepthRefusal | undefined {
  return error instanceof ApiError ? parseDepthRefusal(error.status, error.body, agent) : undefined;
}

/** #2806: type guard for the refusal, shared by every tool that dispatches. */
export function isDepthRefusal(value: unknown): value is DepthRefusal {
  return (value as { status?: unknown })?.status === INTER_AGENT_DEPTH_EXCEEDED;
}

/**
 * trinity-enterprise#751: what a request naming a gated skill answers instead
 * of a reply. Nothing ran. `pending_approval` — an approval was raised and the
 * outcome is delivered later; `refused` — a named refusal, nothing raised.
 * Neither may be read as an (empty) answer, nor retried as "agent busy".
 */
export interface GateResult {
  status: "pending_approval" | "refused";
  agent: string;
  code: string;
  request_id?: string;
  skills?: string[];
  approver_role?: string;
  /** trinity-enterprise#848: what the approver shows as — a kind's name, or a
   * canon role's ("Head of sales"). Absent from an older backend. */
  approver_label?: string;
  expires_at?: string | null;
  /** trinity#3233: how the backend will tell this caller the outcome —
   * `agent_task`, `inbox`, or `none` (absent from an older backend = none). */
  outcome_delivery?: string;
  retryable: false;
  message: string;
}

/**
 * What a held request tells a caller the backend sends no outcome to. One
 * function, because the connector tools replace exactly this sentence: their
 * caller has no `list_recent_executions` (trinity-enterprise#1412).
 */
export function noDeliveryHint(agent: string): string {
  return (
    "Do not retry or route it through another agent. To learn the outcome, look for a " +
    `new run with list_recent_executions(agent_name="${agent}") later.`
  );
}

/**
 * Parse a gate answer from a backend response: a 202 whose body says
 * `pending_approval`, or a non-2xx whose `detail.status` is `refused` with the
 * same code on `X-Trinity-Error-Code`. Anything else — including the depth
 * refusal and an ordinary 429 — is undefined. Never throws.
 */
export function parseGateResult(
  status: number,
  errorCode: string | null,
  body: string,
  agent: string,
): GateResult | undefined {
  try {
    const parsed = JSON.parse(body) as Record<string, unknown>;
    if (status === 202 && parsed?.status === "pending_approval") {
      const delivery = typeof parsed.outcome_delivery === "string" ? parsed.outcome_delivery : undefined;
      // trinity#3233: promise a delivery only when the backend says it makes one.
      const delivered = delivery === "agent_task" || delivery === "inbox";
      return {
        status: "pending_approval",
        agent,
        code: "approval_pending",
        request_id: typeof parsed.request_id === "string" ? parsed.request_id : undefined,
        skills: Array.isArray(parsed.skills) ? (parsed.skills as string[]) : undefined,
        approver_role: typeof parsed.approver_role === "string" ? parsed.approver_role : undefined,
        approver_label: typeof parsed.approver_label === "string" ? parsed.approver_label : undefined,
        expires_at: typeof parsed.expires_at === "string" ? parsed.expires_at : null,
        outcome_delivery: delivery,
        retryable: false,
        message:
          `${typeof parsed.message === "string" ? parsed.message : "Not run: this needs approval."} ` +
          (delivered
            ? "Do not retry or route it through another agent — the outcome will be sent to you."
            : noDeliveryHint(agent)),
      };
    }
    const d = ((parsed?.detail ?? parsed) as Record<string, unknown>) || {};
    if (d.status === "refused" && typeof d.code === "string" && d.code === errorCode) {
      return {
        status: "refused",
        agent,
        code: d.code,
        retryable: false,
        message: typeof d.message === "string" ? d.message : "Not run: refused by the skill gate.",
      };
    }
  } catch {
    // not a gate answer
  }
  return undefined;
}

export function isGateResult(value: unknown): value is GateResult {
  const s = (value as { status?: unknown })?.status;
  return (s === "pending_approval" || s === "refused") && typeof (value as { code?: unknown })?.code === "string";
}

/** The gate answer carried by `response`, read without consuming its body. */
async function readGateResult(response: Response, agent: string): Promise<GateResult | undefined> {
  const errorCode = response.headers.get("x-trinity-error-code");
  if (response.status !== 202 && (response.ok || !errorCode)) return undefined;
  return parseGateResult(response.status, errorCode, await response.clone().text(), agent);
}

/** Bound for #848 inline-auth control-plane calls (not chat). */
const INLINE_AUTH_TIMEOUT_MS = Number(process.env.MCP_INLINE_AUTH_TIMEOUT_MS || 15000);

/** An inline-auth call this server stopped waiting for (#848). */
class InternalFetchTimeout extends Error {
  constructor(readonly timeoutMs: number) {
    super(`Trinity did not respond within ${timeoutMs}ms.`);
  }
}

/**
 * Bounds for the two connector reads (trinity-enterprise#1412), read per call
 * like `MCP_CHAT_TIMEOUT_MS`. The receipt read spends what is left of the
 * client's tool-call window after the chat wait, so it shares the recovery
 * bound (#2661); the result read is a call of its own.
 */
const receiptReadTimeoutMs = (): number => Number(process.env.MCP_RECOVERY_TIMEOUT_MS || 5000);
const resultReadTimeoutMs = (): number => Number(process.env.MCP_INLINE_AUTH_TIMEOUT_MS || 15000);

/** A well-formed claim answer, or undefined. */
function parseConnectorClaim(body: unknown): ConnectorClaim | undefined {
  const state = (body as { state?: unknown })?.state;
  if (state !== "none" && state !== "in_flight" && state !== "completed") return undefined;
  const id = (body as { execution_id?: unknown })?.execution_id;
  return { state, ...(typeof id === "string" && id ? { execution_id: id } : {}) };
}

/**
 * Read one answer of a result-read route (trinity-enterprise#1412).
 *
 * The route may not be served on this instance, so its absence has to be told
 * from its refusal. A serving route authors every refusal with a code
 * (`detail.code`); what is left is not the route speaking: a 404 or 403 whose
 * `detail` is a plain string. That means "not served here". Anything else is
 * an error, never guessed into one of the two.
 */
export async function readConnectorResult(response: Response, agent: string): Promise<ConnectorResultRead> {
  const gate = await readGateResult(response, agent);
  if (gate) return { kind: "gate", gate };
  if (response.ok) {
    return { kind: "result", body: (await response.json()) as Record<string, unknown> };
  }
  const text = await response.text();
  if (response.status === 404 || response.status === 403) {
    let detail: unknown;
    try {
      detail = (JSON.parse(text) as { detail?: unknown })?.detail;
    } catch {
      detail = undefined;
    }
    const code = (detail as { code?: unknown } | undefined)?.code;
    if (response.status === 404 && code === RUN_NOT_FOUND_CODE) return { kind: "not_found" };
    if (typeof detail === "string") {
      // Usually an instance that serves no result read. A wrong internal
      // secret on the keyless path answers the same way and is a
      // misconfiguration: the caller is told the same thing, the log says which.
      debugLog(
        `[connector] result read for '${agent}' answered ${response.status} with no code ` +
          `("${detail.slice(0, 120)}"); read as not served on this instance`
      );
      return { kind: "unavailable" };
    }
  }
  const failed = new ApiError(response.status, text, response.headers);
  failed.message = `Result read failed (${response.status}).`;
  throw failed;
}

/** One agent's git sync health on fleet health (trinity-enterprise#707). */
export interface FleetAgentSync {
  binding: "agent" | "deployment";
  auto_sync_enabled: boolean;
  ahead: number | null;
  behind: number | null;
  dirty_files: number | null;
  last_successful_push_at: string | null;
  divergence_age_s: number | null;
  state: "green" | "yellow" | "red" | "unknown";
  reason: string;
  recommendation: string | null;
  frozen: boolean;
}

/** Fleet sync totals over the caller's git-bound agents (trinity-enterprise#707). */
export interface FleetSyncSummary {
  git_bound: number;
  diverged: number;
  frozen: number;
  auto_sync_off: number;
  dirty: number;
  red: number;
  yellow: number;
}

export class TrinityClient {
  private baseUrl: string;
  private token?: string;
  private username?: string;
  private password?: string;
  /** trinity-enterprise#1024: the agent an admin's user key acts on behalf of.
   * Set only on a clone from `asAgent`, never on a shared client. */
  private actAsAgent?: string;

  constructor(baseUrl: string = "http://localhost:8000", token?: string) {
    this.baseUrl = baseUrl.replace(/\/$/, ""); // Remove trailing slash
    this.token = token;
  }

  /**
   * trinity-enterprise#1024: a copy of this client whose every request carries
   * `X-Trinity-Act-As-Agent: <agentName>`. A CLONE, so the shared base client
   * (non-key mode) never carries one tool call's target into another's. The
   * backend admits the header only for an admin's user-scoped key.
   */
  asAgent(agentName: string): TrinityClient {
    const clone = Object.create(Object.getPrototypeOf(this)) as TrinityClient;
    Object.assign(clone, this);
    clone.actAsAgent = agentName;
    return clone;
  }

  /**
   * Authenticate with the Trinity API using username/password
   * Stores credentials for automatic re-authentication on token expiry
   */
  async authenticate(username: string, password: string): Promise<void> {
    // Store credentials for re-authentication
    this.username = username;
    this.password = password;

    const formData = new URLSearchParams();
    formData.append("username", username);
    formData.append("password", password);

    const response = await turnFetch(`${this.baseUrl}/token`, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
      },
      body: formData,
    });

    // #2322 — parse BEFORE the status check. A login deferred by a second
    // factor answers 403 carrying `mfa_required`; reading only `statusText`
    // would report a bare "Forbidden" for the one failure with a specific,
    // actionable cause.
    const data = (await response
      .json()
      .catch(() => ({}))) as TokenResponse;

    if (data.mfa_required) {
      throw new Error(
        "Authentication failed: a second factor is required, which this client " +
          "cannot complete. Use a Trinity MCP API key instead of password auth.",
      );
    }

    if (!response.ok) {
      throw new Error(`Authentication failed: ${response.statusText}`);
    }

    // Belt for any 2xx that carries no session: a status code is not proof a
    // session was issued, and checking only `response.ok` is what stored
    // `undefined` here and turned a login refusal into unexplained 401s on
    // every later call.
    if (!data.access_token) {
      throw new Error("Authentication failed: the server returned no access token");
    }

    this.token = data.access_token;
  }

  /**
   * Re-authenticate using stored credentials
   */
  private async reauthenticate(): Promise<boolean> {
    if (!this.username || !this.password) {
      return false;
    }
    try {
      await this.authenticate(this.username, this.password);
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Set the authentication token directly
   */
  setToken(token: string): void {
    this.token = token;
  }

  /**
   * Get the base URL for creating new client instances
   */
  getBaseUrl(): string {
    return this.baseUrl;
  }

  /**
   * Shared transport: auth header + single 401-reauth-retry + error mapping,
   * returning the raw `Response` so callers choose how to decode the body
   * (#919: the JSON `request` path and the plain-text `downloadAgentFile`
   * path differ only in `.json()` vs `.text()` — they must not duplicate the
   * auth/retry/error logic).
   */
  private async _fetch(
    method: string,
    path: string,
    body?: unknown,
    isRetry: boolean = false,
    requestId?: string,
    extraHeaders?: Record<string, string>
  ): Promise<Response> {
    if (!this.token) {
      throw new Error("Not authenticated. Call authenticate() first or setToken().");
    }

    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.token}`,
    };

    if (body) {
      headers["Content-Type"] = "application/json";
    }

    // #1970: per-call attribution headers (X-Source-Agent / X-MCP-Key-*).
    // Authorization is skipped explicitly: this parameter exists to add
    // metadata, and letting it replace the bearer token would turn an audit
    // convenience into an auth-substitution surface.
    if (extraHeaders) {
      for (const [key, value] of Object.entries(extraHeaders)) {
        if (key.toLowerCase() === "authorization") continue;
        headers[key] = value;
      }
    }
    // trinity-enterprise#1024: after the per-call headers, so none can drop it.
    if (this.actAsAgent) {
      headers["X-Trinity-Act-As-Agent"] = this.actAsAgent;
    }

    // #905: forward a caller-supplied correlation id. The backend's
    // add_request_id middleware adopts an incoming X-Request-ID, so the
    // server-side audit row (e.g. git_operation) carries the SAME id the MCP
    // tool stamps on its own mcp_operation audit row — making the two joinable.
    if (requestId) {
      headers["X-Request-ID"] = requestId;
    }

    // Security: Log requests without exposing tokens in production
    // In development, token presence is logged for debugging; in production, only basic info
    if (DEBUG) {
      debugLog(`[CLIENT] ${method} ${path} - Auth: ${this.token ? 'present' : 'missing'}`);
    }

    const response = await turnFetch(`${this.baseUrl}${path}`, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });

    // Handle 401 - attempt re-authentication once
    if (response.status === 401 && !isRetry) {
      console.log("Token expired, attempting re-authentication...");
      const success = await this.reauthenticate();
      if (success) {
        console.log("Re-authentication successful, retrying request...");
        return this._fetch(method, path, body, true, requestId, extraHeaders);
      }
    }

    if (!response.ok) {
      const error = await response.text();
      // #905: typed error so callers can branch on .status / .conflictType
      // without parsing the message. Message shape is unchanged for back-compat.
      throw new ApiError(response.status, error, response.headers);
    }

    return response;
  }

  /**
   * Public request method for custom API calls
   */
  // --- Shared sessions / rooms (ent#169) ------------------------------------
  // A room is a shared persistent RECORD; membership is the grant, so an
  // agent-scoped key reaches exactly the rooms its agent belongs to and the
  // backend answers a uniform 404 otherwise.

  async createRoom(body: {
    name: string;
    agents: string[];
    topic?: string;
    max_messages?: number;
    max_cost_usd?: number;
    ttl_hours?: number;
    scribe?: string;
  }): Promise<any> {
    return this.request("POST", "/api/rooms", body);
  }

  async listRooms(): Promise<{ rooms: any[] }> {
    return this.request("GET", "/api/rooms");
  }

  async readRoom(roomId: string, since = 0): Promise<any> {
    return this.request(
      "GET",
      `/api/rooms/${encodeURIComponent(roomId)}?since=${encodeURIComponent(String(since))}`
    );
  }

  async postToRoom(roomId: string, content: string): Promise<any> {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/messages`, {
      content,
    });
  }

  async closeRoom(roomId: string, reason?: string): Promise<any> {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/close`, { reason });
  }

  async request<T>(
    method: string,
    path: string,
    body?: unknown,
    isRetry: boolean = false,
    requestId?: string,
    extraHeaders?: Record<string, string>
  ): Promise<T> {
    const response = await this._fetch(method, path, body, isRetry, requestId, extraHeaders);

    // Handle 204 No Content (e.g., successful DELETE)
    if (response.status === 204) {
      return undefined as T;
    }

    // Check content type - if text/plain or text/yaml, return as string
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("text/plain") || contentType.includes("text/yaml") || contentType.includes("application/x-yaml")) {
      return (await response.text()) as T;
    }

    return (await response.json()) as T;
  }

  // ============================================================================
  // Agent Management
  // ============================================================================

  /**
   * List all agents in the Trinity platform
   */
  async listAgents(): Promise<Agent[]> {
    return this.request<Agent[]>("GET", "/api/agents");
  }

  /**
   * Get a specific agent by name
   */
  async getAgent(name: string): Promise<Agent> {
    return this.request<Agent>("GET", `/api/agents/${encodeURIComponent(name)}`);
  }

  /**
   * Get agent access information (owner, sharing status)
   * Used for agent-to-agent collaboration access control
   */
  async getAgentAccessInfo(name: string): Promise<AgentAccessInfo | null> {
    try {
      // The get_agent endpoint returns owner and is_shared fields
      const agent = await this.request<Agent & { owner?: string; is_shared?: boolean }>(
        "GET",
        `/api/agents/${encodeURIComponent(name)}`
      );
      return {
        name: agent.name,
        owner: agent.owner || "unknown",
        is_shared: agent.is_shared || false,
      };
    } catch (err) {
      if (isWorkspaceOnlyRefusal(err)) throw err;
      return null;
    }
  }

  /**
   * Get agent template info (full metadata from template.yaml)
   * Returns detailed information about the agent's capabilities, commands, etc.
   */
  async getAgentInfo(name: string): Promise<AgentTemplateInfo> {
    return this.request<AgentTemplateInfo>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/info`
    );
  }

  /**
   * The names of the agents a person signed in from an app may use now
   * (abilityai/trinity-enterprise#1753). Asked when a call names none; the
   * backend checks each call itself, so this list only offers.
   */
  async getSignInAgents(): Promise<string[]> {
    const answer = await this.request<{ agents?: unknown }>("POST", "/api/mcp/validate?agents=1");
    if (!Array.isArray(answer?.agents)) throw new Error("The backend did not say which agents");
    return answer.agents.filter((name): name is string => typeof name === "string");
  }

  /**
   * Get the playbooks an agent's connector exposes (ent#46).
   * The backend enforces the allow-list + the user_invocable exclusion, so
   * this returns only what the connector is permitted to advertise as tools.
   */
  async getConnectorPlaybooks(
    name: string
  ): Promise<Array<{ name: string; description?: string; argument_hint?: string; automation?: string; script?: boolean }>> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/connector/playbooks`
    );
  }

  /**
   * Skills the calling agent is permitted to execute on the skill runner
   * (ent#139). The acting agent is resolved server-side from the API key, so
   * an agent-scoped key can never ask on another agent's behalf.
   * Returns `enabled: false` with an empty list when the feature is off.
   */
  async getRunnableSkills(): Promise<{
    caller_agent: string;
    enabled: boolean;
    skills: Array<{ name: string; description?: string; version?: string }>;
  }> {
    return this.request("GET", "/api/enterprise/skill-runner/available");
  }

  /**
   * Execute one library skill on the skill runner (ent#139). Server-side the
   * per-skill allow-list is re-checked at dispatch — this client never decides
   * what is runnable.
   */
  async runSkill(
    skillName: string,
    input?: string
  ): Promise<{ skill: string; result: string; cost?: number; execution_id?: string }> {
    return this.request("POST", "/api/enterprise/skill-runner/run", {
      skill_name: skillName,
      input,
    });
  }

  /**
   * Get the agent compatibility report (#668).
   * STATIC checks recompute live; pass includeAi=true to force a fresh AI
   * evaluation (otherwise the last persisted AI verdicts are returned).
   */
  async getAgentCompatibilityReport(
    name: string,
    includeAi: boolean = true
  ): Promise<CompatibilityReport> {
    return this.request<CompatibilityReport>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/compatibility?include_ai=${includeAi}`
    );
  }

  /**
   * Get permitted agents for a source agent (Phase 9.10)
   * Returns list of agent names that the source agent can communicate with
   *
   * `strict` (trinity-enterprise#815): asks the backend for `?strict=true` —
   * a 503 when Docker cannot be read instead of an answer with no peers — and
   * THROWS on any failure. A caller that must not mistake an error for "no
   * peers" (a broad queue read deciding completeness) uses it. Without the
   * option the read keeps its fail-closed `[]`, as every other caller expects.
   */
  async getPermittedAgents(
    sourceAgent: string,
    options: { strict?: boolean } = {},
  ): Promise<string[]> {
    if (options.strict) {
      const response = await this.request<{ permitted_agents: Array<{ name: string }> }>(
        "GET",
        `/api/agents/${encodeURIComponent(sourceAgent)}/permissions?strict=true`
      );
      return response.permitted_agents.map((a) => a.name);
    }
    try {
      const response = await this.request<{ permitted_agents: Array<{ name: string }> }>(
        "GET",
        `/api/agents/${encodeURIComponent(sourceAgent)}/permissions`
      );
      return response.permitted_agents.map((a) => a.name);
    } catch (err) {
      if (isWorkspaceOnlyRefusal(err)) throw err;
      return [];
    }
  }

  /**
   * An agent's permission edges, as the strict route reports them
   * (trinity-enterprise#991). THROWS on any failure: a 503 (Docker unreadable)
   * or a 404 is never an empty edge list. `getPermittedAgents` keeps its own
   * names-only, fail-closed contract for the access gate.
   */
  async getAgentPermissionsStrict(name: string): Promise<{
    source_agent: string;
    permitted_agents: Array<{ name: string; [key: string]: unknown }>;
    available_agents?: Array<{ name: string; [key: string]: unknown }>;
  }> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/permissions?strict=true`
    );
  }

  /**
   * The five self-change permissions an agent holds or not, with who granted
   * each and when (trinity-enterprise#164, read over MCP since ent#991).
   */
  async getAgentCapabilityGrants(name: string): Promise<{
    agent_name: string;
    grants: Array<{ capability: string; granted: boolean; granted_by: string | null; granted_at: string | null }>;
  }> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/capability-grants`
    );
  }

  /**
   * Check if source agent is permitted to call target agent (Phase 9.10)
   */
  /**
   * May `sourceAgent` call `targetAgent`? Decided by the backend from the
   * database — the permission edge or the spawn record — never from the
   * Docker-filtered permissions list, so a target with no container, a spawned
   * child, or a Docker read fault no longer reads as "not permitted"
   * (trinity-enterprise#629). Fails closed: any error is `false`.
   */
  async isAgentPermitted(sourceAgent: string, targetAgent: string): Promise<boolean> {
    try {
      const response = await this.request<{ reachable: boolean }>(
        "GET",
        `/api/agents/${encodeURIComponent(sourceAgent)}/reach/${encodeURIComponent(targetAgent)}`
      );
      return response.reachable === true;
    } catch {
      return false;
    }
  }

  /**
   * Create a new agent
   *
   * RELIABILITY-006 (#525): forward idempotency key so a transport-level retry
   * of the same create replays the original response instead of colliding on
   * the agent name.
   */
  async createAgent(config: AgentConfig, idempotencyKey?: string): Promise<Agent> {
    const headers: Record<string, string> = {};
    if (idempotencyKey) {
      headers["Idempotency-Key"] = idempotencyKey;
    }
    return this.request<Agent>("POST", "/api/agents", config, false, undefined, headers);
  }

  /**
   * Delete an agent
   */
  async deleteAgent(name: string): Promise<{ message: string }> {
    return this.request<{ message: string }>(
      "DELETE",
      `/api/agents/${encodeURIComponent(name)}`
    );
  }

  /**
   * Agents a delete put aside and the instance still holds, newest first, each with its purge date
   * (admin route, #834; trinity-enterprise#1486).
   */
  async listDeletedAgents(): Promise<
    Array<{ agent_name: string; owner_id: number | null; created_at: string | null; deleted_at: string; purge_eta: string | null }>
  > {
    return this.request("GET", "/api/admin/soft-deleted/agents");
  }

  /**
   * Bring back a deleted agent the instance still holds (admin route, #834). The container is rebuilt by start.
   */
  async recoverAgent(name: string): Promise<{ message: string; agent_name: string }> {
    return this.request("POST", `/api/admin/soft-deleted/agents/${encodeURIComponent(name)}/recover`);
  }

  /**
   * Start a stopped agent
   */
  async startAgent(name: string): Promise<StartAgentResult> {
    return this.request<StartAgentResult>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/start`
    );
  }

  /**
   * Stop a running agent
   */
  async stopAgent(name: string): Promise<{ message: string }> {
    return this.request<{ message: string }>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/stop`
    );
  }

  /**
   * Rename an agent
   */
  async renameAgent(
    name: string,
    newName: string
  ): Promise<{
    message: string;
    old_name: string;
    new_name: string;
    status: string;
    was_running: boolean;
    note?: string;
  }> {
    return this.request<{
      message: string;
      old_name: string;
      new_name: string;
      status: string;
      was_running: boolean;
      note?: string;
    }>("PUT", `/api/agents/${encodeURIComponent(name)}/rename`, {
      new_name: newName,
    });
  }

  /**
   * Get credential status from a running agent
   */
  async getCredentialStatus(name: string): Promise<{
    agent_name: string;
    files: Record<string, { exists: boolean; size?: number; modified?: string }>;
    credential_count: number;
  }> {
    return this.request<{
      agent_name: string;
      files: Record<string, { exists: boolean; size?: number; modified?: string }>;
      credential_count: number;
    }>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/credentials/status`
    );
  }

  /**
   * Inject credential files directly into a running agent
   * New simplified credential system (CRED-002)
   * @param name - Agent name
   * @param files - Map of file paths to contents (e.g., {".env": "KEY=value"})
   */
  async injectCredentials(
    name: string,
    files: Record<string, string>,
    filesB64: Record<string, string> = {},
  ): Promise<{
    status: string;
    files_written: string[];
    message: string;
  }> {
    return this.request<{
      status: string;
      files_written: string[];
      message: string;
    }>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/credentials/inject`,
      { files, files_b64: filesB64 }
    );
  }

  /**
   * Export credentials from agent to encrypted .credentials.enc file
   * New simplified credential system (CRED-002)
   * @param name - Agent name
   */
  async exportCredentials(name: string): Promise<{
    status: string;
    encrypted_file: string;
    files_exported: number;
  }> {
    return this.request<{
      status: string;
      encrypted_file: string;
      files_exported: number;
    }>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/credentials/export`
    );
  }

  /**
   * Import credentials from encrypted .credentials.enc file to agent
   * New simplified credential system (CRED-002)
   * @param name - Agent name
   */
  async importCredentials(name: string): Promise<{
    status: string;
    files_imported: string[];
    message: string;
  }> {
    return this.request<{
      status: string;
      files_imported: string[];
      message: string;
    }>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/credentials/import`
    );
  }

  /**
   * Get the platform's credential encryption key
   * Enables local agents to encrypt/decrypt .credentials.enc files
   * New simplified credential system (CRED-002)
   */
  async getEncryptionKey(): Promise<{
    key: string;
    algorithm: string;
    key_format: string;
    note: string;
  }> {
    return this.request<{
      key: string;
      algorithm: string;
      key_format: string;
      note: string;
    }>("GET", `/api/credentials/encryption-key`);
  }

  /**
   * Generate ephemeral, key-based SSH credentials for direct agent access.
   * The client supplies their public key (the private key never leaves the client).
   * Password auth was removed (#1615) — key auth is the only method.
   * @param name - Agent name
   * @param ttlHours - Credential validity in hours (0.1-24, default: 4)
   * @param publicKey - Client's SSH public key (required)
   */
  async createSshAccess(
    name: string,
    ttlHours: number = 4,
    publicKey?: string
  ): Promise<SshAccessResponse> {
    // #1615: key-based auth only (password auth removed).
    const body: Record<string, unknown> = { ttl_hours: ttlHours, auth_method: "key" };
    if (publicKey) {
      body.public_key = publicKey;
    }
    return this.request<SshAccessResponse>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/ssh-access`,
      body
    );
  }

  // ============================================================================
  // Chat & Communication
  // ============================================================================

  /**
   * Send a message to an agent and get a response
   * @param sourceAgent - Optional source agent name for agent-to-agent collaboration tracking
   * @param mcpKeyInfo - Optional MCP key info for execution origin tracking (AUDIT-001)
   *
   * Returns ChatResponse on success, a queue status object if admission refused
   * the call (429 `capacity`), or a RateLimitedRun for any other 429 (#3244).
   */
  async chat(
    name: string,
    message: string,
    sourceAgent?: string,
    mcpKeyInfo?: { keyId?: string; keyName?: string },
    idempotencyKey?: string,
    turn?: string,
    /** ent#1105: the project to attribute the execution to; sent only when set. */
    projectId?: string,
    /** #4538: `wake: false` declines the caller's wake for this run; sent only then.
     * trinity-enterprise#1412: `recovery: "claim"` ends a wait with `ChatWaitEnded`
     * in place of the executions lookup, for a caller that reads its own claim
     * (a connector key is refused the executions list by its route fence). */
    options?: { wake?: boolean; recovery?: "claim" }
  ): Promise<
    | Replayable<ChatResponse>
    | { error: string; queue_status: "busy" | "queue_full"; retry_after: number; agent: string; details?: Record<string, unknown> }
    | Replayable<{ status: "queued_timeout"; agent: string; execution_id: string; message: string }>
    | DepthRefusal
    | GateResult
    | RateLimitedRun
  > {
    // Prepare headers
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      ...(this.token && { Authorization: `Bearer ${this.token}` }),
      "X-Via-MCP": "true",  // Always mark as MCP call for task tracking
    };

    // RELIABILITY-006 (#525): forward idempotency key so an SDK-level retry of
    // the same tool call dedupes instead of dispatching a second execution.
    if (idempotencyKey) {
      headers["Idempotency-Key"] = idempotencyKey;
    }

    // Add X-Source-Agent header for collaboration tracking
    if (sourceAgent) {
      headers["X-Source-Agent"] = sourceAgent;
    }

    // trinity-enterprise#751: the calling turn (#2392), so a gated request's
    // outcome can name the execution it came from. The backend keeps it only
    // when it is the caller's own.
    if (turn) {
      headers["X-Trinity-Execution-Id"] = turn;
    }

    // Add MCP key info headers for execution origin tracking (AUDIT-001).
    // #2389 — INERT: the backend no longer reads these. No router declares
    // `X-MCP-Key-Id`/`X-MCP-Key-Name` any more (a scan over the router tree
    // asserts it), because `Header(None)` validated nowhere let any
    // authenticated caller name someone else's credential in audit rows AND in
    // durable execution provenance. Provenance now derives from the presented
    // bearer. Kept only so a rolling deploy has one less moving part — the value
    // sent is the same key the bearer already identifies, so dropping it is an
    // MCP rebuild for zero behaviour change. Delete freely; never re-add a
    // backend reader.
    // Never for a sign-in grant (trinity-enterprise#1752): its name is a host,
    // which may hold letters a header cannot, and `fetch` would throw before
    // sending anything.
    const keyHeaders = isSignInGrant(mcpKeyInfo?.keyId) ? undefined : mcpKeyInfo;
    if (keyHeaders?.keyId) {
      headers["X-MCP-Key-ID"] = keyHeaders.keyId;
    }
    if (keyHeaders?.keyName) {
      headers["X-MCP-Key-Name"] = keyHeaders.keyName;
    }

    // #914: bound the synchronous backend fetch with an MCP-server-side
    // timeout. The MCP client (e.g. Claude Code) imposes its own 30-60s
    // gateway timeout on this JSON-RPC call, and `fetch failed` propagation
    // is what drives naive callers into duplicate-queue retries. Aborting
    // before the gateway gives us a chance to look up the queued
    // execution_id and return a structured receipt instead.
    // `||` (not `??`) so a set-but-empty value coalesces to the default —
    // the TS twin of the #1076 os.getenv shadow bug. `'' ?? 25000` is `''`
    // and `Number('')` is 0, which would abort every sync chat instantly.
    // Compose injects `${MCP_CHAT_TIMEOUT_MS:-25000}` (non-empty) today, so
    // this is defense-in-depth against a future empty injection / `-e VAR=`.
    const timeoutMs = Number(process.env.MCP_CHAT_TIMEOUT_MS || 25000);
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    const startTime = Date.now();

    let response: Response;
    try {
      response = await turnFetch(`${this.baseUrl}/api/agents/${encodeURIComponent(name)}/chat`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          message,
          ...(projectId ? { project_id: projectId } : {}),
          // #4538: how long this server holds the call open. A run that ends
          // inside it was answered inline, so the backend wakes nobody for it.
          caller_wait_ms: timeoutMs,
          ...(options?.wake === false ? { wake: false } : {}),
        }),
        signal: controller.signal,
      });
    } catch (err) {
      // Abort or transport-level network failure. Distinguish abort vs.
      // other errors so the recovery path only fires when WE gave up,
      // not when the backend rejected the connection upfront.
      const isAbort = (err as Error)?.name === "AbortError";
      const isNetwork = (err as Error)?.name === "TypeError";
      if (isAbort || isNetwork) {
        const reason = isAbort ? "client abort" : "network error";
        if (options?.recovery === "claim") {
          debugLog(`[chat] ${reason} after ${Date.now() - startTime}ms on '${name}'; the caller reads its claim`);
          throw new ChatWaitEnded(isAbort ? timeoutMs : Date.now() - startTime);
        }
        debugLog(`[chat] ${reason} after ${Date.now() - startTime}ms on '${name}'; attempting execution-id lookup (#914)`);
        // #2661: the window is DERIVED from the abort deadline, not a fixed 30s.
        // A fixed window is a silent kill-switch on the documented operator knob
        // — set MCP_CHAT_TIMEOUT_MS to 30000+ (its stated purpose: "unusually
        // slow networks") and every candidate row is already older than the
        // window at abort time, so every receipt degrades to the no-match throw.
        // `message` identifies THIS call among an agent's concurrent rows.
        const { found: receipt, narrowed } = await this.findRecentMcpExecution(name, mcpKeyInfo?.keyId, {
          triggers: CHAT_RECOVERY_TRIGGERS,
          message,
          windowMs: timeoutMs + 10_000,
        });
        if (receipt) {
          // ent#568: the same builder as `task()`, so both routes answer with
          // one receipt in the delegation contract's words.
          return this.queuedTimeoutReceipt(name, receipt.id, timeoutMs);
        }
        if (narrowed) throw new Error(notFoundInNarrowedList("chat_with_agent", name, timeoutMs));
        // No match found — rethrow with a hint so the caller knows to
        // check the dashboard before retrying.
        throw new Error(
          `MCP-server timeout on chat_with_agent (${timeoutMs}ms) and no recent execution found on '${name}'. ` +
          `Check list_recent_executions(agent_name="${name}") on the dashboard before retrying to avoid duplicate-queue (#914).`
        );
      }
      throw err;
    } finally {
      clearTimeout(timeoutId);
    }

    // trinity-enterprise#751: a gated skill — pending approval or refused by
    // name. Checked first: its 429 (`approval_queue_full`) is not "agent busy".
    const gate = await readGateResult(response, name);
    if (gate) return gate;

    // #3244: only the admission refusal (#2919 `capacity`) is "agent busy" —
    // nothing was dispatched. Every other 429 fails toward "the run may have
    // started": the post-run usage limit (which names its failed row), and one
    // with no code at all (a proxy, or a backend that sent none), since
    // "nothing ran, retry" is the one answer that is unsafe when wrong.
    if (response.status === 429 && response.headers.get("x-trinity-error-code") !== CAPACITY_ERROR_CODE) {
      const limited = parseRateLimitedRun(
        response.headers.get("x-trinity-error-code"),
        response.headers.get("x-trinity-execution-id"),
        await response.text(),
        name,
      );
      debugLog(`[chat] 429 on '${name}' is not an admission refusal (code=${limited.code ?? "none"}, execution_id=${limited.execution_id ?? "none"}) (#3244)`);
      return limited;
    }

    // Handle 429 Too Many Requests (agent queue full)
    if (response.status === 429) {
      let details: Record<string, unknown> = {};
      try {
        details = await response.json() as Record<string, unknown>;
      } catch {
        // Ignore JSON parse errors
      }
      return {
        error: "Agent is busy",
        queue_status: "queue_full",
        retry_after: (details.retry_after as number) || 30,
        agent: name,
        details,
      };
    }

    if (!response.ok) {
      const error = await response.text();
      // #2661: same rule as `task()` below — a 409 idempotency replay carries
      // the execution_id of the in-flight claim (routers/chat.py), and the tool
      // description promises the receipt on EVERY sync route. The sequential
      // route hit it too: a re-sent identical message inside the 24h window
      // used to come back as an opaque `API error (409)` with nothing to poll.
      if (response.status === 409) {
        const executionId = extractIdempotencyExecutionId(error);
        if (executionId) {
          debugLog(`[chat] 409 in-flight replay on '${name}' -> execution_id=${executionId} (#2661)`);
          return this.inFlightReplayReceipt(name, executionId);
        }
        // trinity-enterprise#1412: for a connector caller, the same call in
        // flight with no run id yet is not an error to read out.
        if (options?.recovery === "claim" && isRequestInProgress(error)) throw stillStartingError(name);
      }
      // #3295: the backend's OWN wait ran out (a pull pilot's `/chat`, #3127)
      // while the turn keeps running. That is the same situation as our abort
      // above — the caller will not get the reply — so it gets the same receipt
      // through the same lookup, and can be armed to report back. Only reached
      // when MCP_CHAT_TIMEOUT_MS outlasts the backend's wait; the window is
      // derived from how long THIS call waited, as the abort path's is.
      if (response.status === 504) {
        if (options?.recovery === "claim") throw new ChatWaitEnded(Date.now() - startTime);
        debugLog(`[chat] backend 504 after ${Date.now() - startTime}ms on '${name}'; attempting execution-id lookup (#3295)`);
        const { found: receipt, narrowed } = await this.findRecentMcpExecution(name, mcpKeyInfo?.keyId, {
          triggers: CHAT_RECOVERY_TRIGGERS,
          message,
          windowMs: Date.now() - startTime + 10_000,
        });
        if (receipt) return this.queuedTimeoutReceipt(name, receipt.id, timeoutMs);
        if (narrowed) throw new Error(notFoundInNarrowedList("chat_with_agent", name, Date.now() - startTime));
      }
      const refusal = parseDepthRefusal(response.status, error, name);
      if (refusal) {
        debugLog(`[chat] chain-depth refusal on '${name}' (depth ${refusal.depth} > ${refusal.max_depth}) (#2806)`);
        return refusal;
      }
      throw new ApiError(response.status, error, response.headers);
    }

    // #3245: a 200 replay of a stored snapshot says so.
    return markIdempotentReplay(response, (await response.json()) as ChatResponse);
  }

  /**
   * #914/#2661 recovery lookup. After a dispatch fetch aborts, query the
   * agent's recent executions and identify the row that (a) was triggered
   * through MCP under this call site's trigger set, (b) carries the calling
   * key's id if one was supplied, (c) carries this call's own message, and
   * (d) started within the derived window. The caller uses this to return a
   * structured `queued_timeout` receipt instead of propagating `fetch failed`.
   *
   * NOT "newest wins" any more (#2661): if more than one row survives, the
   * filters could not identify THIS call and nothing is returned — see
   * `pickRecentMcpExecution`.
   *
   * Best-effort: any failure (executions endpoint unreachable, no rows,
   * no match) returns no `found` and the caller falls back to a clearer
   * error message. `narrowed` says the list left runs out, so that message
   * must not say that there is none (`notFoundInNarrowedList`).
   */
  private async findRecentMcpExecution(
    agentName: string,
    mcpKeyId?: string,
    opts: { triggers?: readonly string[]; message?: string; windowMs?: number } = {},
  ): Promise<{ found?: ScheduleExecution; narrowed: boolean }> {
    try {
      // #2661: 50, not 10. On the concurrent /task route one orchestrator burst
      // (or a fan-out) can push the row we want past a 10-row page, which reads
      // as "no execution" and throws instead of recovering.
      const { runs, narrowed } = await this.getRecentExecutionsForRecovery(agentName, 50);
      const found = pickRecentMcpExecution(runs, {
        mcpKeyId,
        now: Date.now(),
        triggers: opts.triggers,
        message: opts.message,
        windowMs: opts.windowMs,
      });
      return { found, narrowed };
    } catch (err) {
      debugLog(`[chat] findRecentMcpExecution failed for '${agentName}': ${(err as Error)?.message}`);
      return { narrowed: false };
    }
  }

  /**
   * #2661: the executions read used by the timeout-recovery path, on its own
   * short deadline and WITHOUT the shared transport's 401-reauth retry.
   *
   * `_fetch` has no AbortController at all and re-authenticates once on 401, so
   * a recovery routed through it gets an unbounded budget across up to three
   * round trips. That is the wrong shape here by construction: we aborted the
   * dispatch at `MCP_CHAT_TIMEOUT_MS` precisely BECAUSE the MCP gateway ceiling
   * is close, and whatever remains of that ceiling is all the recovery has. When
   * the backend is the slow party — the usual reason the dispatch aborted in the
   * first place — an unbounded lookup hangs and the caller receives the exact
   * `fetch failed` this whole feature exists to prevent.
   *
   * Failing fast is correct rather than merely safe: no receipt degrades to the
   * pre-#914 behaviour, while a hung recovery degrades to worse-than-#914 (the
   * same opaque error, arriving later).
   *
   * `include_started_by_turn` adds the runs this turn started to a list the
   * backend narrows to the turn's person, who may not be able to open the
   * called agent. It adds only runs that already open by id, and changes no
   * other caller's list; an older backend ignores it.
   */
  private async getRecentExecutionsForRecovery(
    agentName: string,
    limit: number,
  ): Promise<{ runs: ScheduleExecution[]; narrowed: boolean }> {
    if (!this.token) {
      throw new Error("Not authenticated.");
    }
    const timeoutMs = Number(process.env.MCP_RECOVERY_TIMEOUT_MS || 5000);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await turnFetch(
        `${this.baseUrl}/api/agents/${encodeURIComponent(agentName)}/executions?limit=${limit}&include_started_by_turn=true`,
        {
          method: "GET",
          headers: { Authorization: `Bearer ${this.token}` },
          signal: controller.signal,
        },
      );
      if (!response.ok) {
        throw new Error(`executions lookup failed: ${response.status}`);
      }
      return {
        runs: (await response.json()) as ScheduleExecution[],
        narrowed: readNarrowingOf(response) !== undefined,
      };
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Execute a parallel task on an agent (stateless, no conversation context)
   *
   * Unlike chat(), this method:
   * - Does NOT use execution queue (parallel allowed)
   * - Does NOT use --continue flag (stateless)
   * - Each call is independent and can run concurrently
   *
   * @param name - Agent name
   * @param message - The task to execute
   * @param options - Optional parameters including async_mode for fire-and-forget
   * @param sourceAgent - Optional source agent name for collaboration tracking
   * @param mcpKeyInfo - Optional MCP key info for execution origin tracking (AUDIT-001)
   */
  async task(
    name: string,
    message: string,
    options?: {
      model?: string;
      allowed_tools?: string[];
      system_prompt?: string;
      timeout_seconds?: number;
      async_mode?: boolean;
      // SELF-EXEC-001: Self-task options
      inject_result?: boolean;
      chat_session_id?: string;
      // ent#224: the CALLER's execution id, so the delegated task inherits the
      // originating channel/thread and its completion can be reported back.
      parent_execution_id?: string;
      // ent#1105: the project to attribute the execution to; sent only when set.
      project_id?: string;
      // #4538: `false` declines the caller's wake for this run; sent only then.
      wake?: boolean;
    },
    sourceAgent?: string,
    mcpKeyInfo?: { keyId?: string; keyName?: string },
    idempotencyKey?: string,
    turn?: string
  ): Promise<
    | GateResult
    | Replayable<ChatResponse>
    | Replayable<{ status: "accepted"; execution_id: string; agent_name: string; message: string; async_mode: true }>
    // #2661: sync mode may answer with the gateway-timeout receipt (same shape
    // chat() returns for #914) instead of a completed ChatResponse.
    | Replayable<{ status: "queued_timeout"; agent: string; execution_id: string; message: string }>
    | DepthRefusal
  > {
    // Prepare headers
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      ...(this.token && { Authorization: `Bearer ${this.token}` }),
      "X-Via-MCP": "true",  // Always mark as MCP call for task tracking
    };

    // RELIABILITY-006 (#525): forward idempotency key (SDK-retry dedup).
    if (idempotencyKey) {
      headers["Idempotency-Key"] = idempotencyKey;
    }

    // Add X-Source-Agent header for collaboration tracking
    if (sourceAgent) {
      headers["X-Source-Agent"] = sourceAgent;
    }

    // trinity-enterprise#751: the calling turn (#2392), so a gated request's
    // outcome can name the execution it came from. The backend keeps it only
    // when it is the caller's own.
    if (turn) {
      headers["X-Trinity-Execution-Id"] = turn;
    }

    // Add MCP key info headers for execution origin tracking (AUDIT-001).
    // #2389 — INERT: the backend no longer reads these. No router declares
    // `X-MCP-Key-Id`/`X-MCP-Key-Name` any more (a scan over the router tree
    // asserts it), because `Header(None)` validated nowhere let any
    // authenticated caller name someone else's credential in audit rows AND in
    // durable execution provenance. Provenance now derives from the presented
    // bearer. Kept only so a rolling deploy has one less moving part — the value
    // sent is the same key the bearer already identifies, so dropping it is an
    // MCP rebuild for zero behaviour change. Delete freely; never re-add a
    // backend reader.
    if (mcpKeyInfo?.keyId) {
      headers["X-MCP-Key-ID"] = mcpKeyInfo.keyId;
    }
    if (mcpKeyInfo?.keyName) {
      headers["X-MCP-Key-Name"] = mcpKeyInfo.keyName;
    }

    const body = {
      message,
      model: options?.model,
      allowed_tools: options?.allowed_tools,
      system_prompt: options?.system_prompt,
      timeout_seconds: options?.timeout_seconds,
      async_mode: options?.async_mode,
      // SELF-EXEC-001: Self-task options for result injection
      inject_result: options?.inject_result,
      chat_session_id: options?.chat_session_id,
      parent_execution_id: options?.parent_execution_id,   // ent#224
      ...(options?.project_id ? { project_id: options.project_id } : {}),  // ent#1105
      ...(options?.wake === false ? { wake: false } : {}),  // #4538
    };

    // #2661: sync mode is bounded by the MCP-server ceiling, not the platform
    // execution timeout. Holding for `timeout_seconds + 60` (up to 7260s) was
    // never reachable: the MCP client's own gateway timeout (30-60s observed)
    // kills the JSON-RPC call first, so the caller got a bare `fetch failed`
    // while the target kept running. Aborting first is what buys us the chance
    // to answer with an execution_id instead.
    //
    // Consequence worth stating: in sync parallel mode `timeout_seconds` now
    // bounds only the AGENT-side run, not the client wait — a task exceeding
    // the ceiling returns a receipt rather than a held connection. (#1068
    // already deprecated the parameter.)
    //
    // `||` (not `??`) so a set-but-empty value coalesces to the default — the
    // TS twin of the #1076 os.getenv shadow bug. `'' ?? 25000` is `''` and
    // `Number('')` is 0, which would abort every parallel task instantly.
    //
    // async_mode keeps its own 30s: it returns a receipt immediately by
    // contract, so it is deliberately allowed to exceed the sync ceiling.
    const syncTimeoutMs = Number(process.env.MCP_CHAT_TIMEOUT_MS || 25000);
    const timeoutMs = options?.async_mode ? 30_000 : syncTimeoutMs;

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    const startTime = Date.now();

    let response: Response;
    try {
      response = await turnFetch(`${this.baseUrl}/api/agents/${encodeURIComponent(name)}/task`, {
        method: "POST",
        headers,
        // #4538: a sync call says how long this server waits for the reply (an
        // async one is answered with a receipt and declares no wait).
        body: JSON.stringify(options?.async_mode ? body : { ...body, caller_wait_ms: timeoutMs }),
        signal: controller.signal,
      });
    } catch (err) {
      // #2661: AbortError ONLY — deliberately narrower than chat()'s
      // abort-or-TypeError branch. A TypeError means the request may never have
      // reached the backend, and on this route a concurrent PEER execution is
      // the normal state (that is what parallel mode is for), so recovering
      // from a transport error would attribute someone else's row. chat() is
      // queue-serialised and keeps its historical TypeError branch.
      const isAbort = (err as Error)?.name === "AbortError";
      if (isAbort && !options?.async_mode) {
        debugLog(
          `[task] client abort after ${Date.now() - startTime}ms on '${name}'; attempting execution-id lookup (#2661)`
        );
        const { found: receipt, narrowed } = await this.findRecentMcpExecution(name, mcpKeyInfo?.keyId, {
          triggers: TASK_RECOVERY_TRIGGERS,
          message,
          windowMs: timeoutMs + 10_000,
        });
        if (receipt) {
          return this.queuedTimeoutReceipt(name, receipt.id, timeoutMs);
        }
        if (narrowed) throw new Error(notFoundInNarrowedList("chat_with_agent", name, timeoutMs));
        // No PROVABLE match. Deliberately not a guess: see
        // pickRecentMcpExecution's ambiguity note — a wrong execution_id makes
        // the caller poll and act on a foreign result, which is worse than the
        // opaque error this replaces.
        throw new Error(
          `MCP-server timeout on chat_with_agent (${timeoutMs}ms, parallel mode) and no execution could be ` +
          `attributed to this call on '${name}'. Check list_recent_executions(agent_name="${name}") before ` +
          `retrying to avoid duplicate-queue (#2661).`
        );
      }
      throw err;
    } finally {
      clearTimeout(timeoutId);
    }

    // trinity-enterprise#751: a gated skill — pending approval or refused by name.
    const gate = await readGateResult(response, name);
    if (gate) return gate;

    if (!response.ok) {
      const error = await response.text();
      // #2661: a 409 on this boundary is an idempotency replay of a still
      // in-flight claim, and RELIABILITY-006 puts the execution_id IN the body
      // (routers/chat.py). Collapsing it into an opaque `API error (409)` threw
      // away an EXACT key->execution mapping and left the caller with nothing to
      // poll — the same dead end the timeout receipt exists to close.
      //
      // Note the wording deliberately says "already dispatched", not "still
      // running": a sync /task that ended failed/cancelled/timed-out used to
      // leave its claim in_flight (fixed alongside this in
      // chat_execution_service), and a pre-fix row can still be replayed here.
      // Resolve the id rather than trusting the claim's liveness.
      if (response.status === 409) {
        const executionId = extractIdempotencyExecutionId(error);
        if (executionId) {
          debugLog(`[task] 409 in-flight replay on '${name}' -> execution_id=${executionId} (#2661)`);
          return this.inFlightReplayReceipt(name, executionId);
        }
      }
      const refusal = parseDepthRefusal(response.status, error, name);
      if (refusal) {
        debugLog(`[task] chain-depth refusal on '${name}' (depth ${refusal.depth} > ${refusal.max_depth}) (#2806)`);
        return refusal;
      }
      throw new Error(`API error (${response.status}): ${error}`);
    }

    // #3245: a 200 replay of a stored snapshot says so.
    return markIdempotentReplay(response, (await response.json()) as ChatResponse);
  }

  /**
   * #2661: the receipt for a 409 idempotency replay, shared by `chat()` and
   * `task()` so the two routes cannot drift on what "already dispatched" says.
   *
   * The wording deliberately says "already dispatched", not "still running": a
   * sync call that ended failed/cancelled/timed-out used to leave its claim
   * in_flight (fixed alongside this in chat_execution_service), and a pre-fix
   * row can still be replayed here. Resolve the id rather than trusting the
   * claim's liveness.
   */
  private inFlightReplayReceipt(
    name: string,
    executionId: string,
  ): { status: "queued_timeout"; agent: string; execution_id: string; message: string; idempotent_replay: true } {
    return {
      status: "queued_timeout",
      agent: name,
      execution_id: executionId,
      message:
        `This exact call was already dispatched to '${name}' and has no result to replay yet. ` +
        `${readNotResend(name, executionId)} A reworded re-send would dispatch a SECOND execution (#2661).`,
      // #3245: a 409 is a replay of the in-flight claim, not a new dispatch.
      idempotent_replay: true,
    };
  }

  /** Shared #914/#2661 receipt body so both routes speak one contract. */
  private queuedTimeoutReceipt(
    name: string,
    executionId: string,
    timeoutMs: number,
  ): { status: "queued_timeout"; agent: string; execution_id: string; message: string } {
    return {
      status: "queued_timeout",
      agent: name,
      execution_id: executionId,
      message:
        `MCP-server timeout (${timeoutMs}ms) on chat_with_agent — the task is still running on '${name}'. ` +
        `${readNotResend(name, executionId)} A timeout is not a failure (#914).`,
    };
  }

  /**
   * #3295: ask the backend to report a sequential `/chat` execution's terminal
   * into the caller's conversation. Called only when `chat()` answered with a
   * `queued_timeout` receipt — the one moment the caller is known NOT to get
   * the reply, so a call that answers inline is never armed.
   *
   * Returns `true` (armed), `false` (the backend answered and refused: a 4xx,
   * or 200 with `armed: false`), or `undefined` when the answer is unknown (own
   * deadline hit, network error). The caller treats unknown as "requested":
   * the backend may well have processed the arm after we stopped waiting, and
   * the result's own wording already says requested is not a guarantee. Never
   * throws — this rides the tail of a call that is already near the MCP
   * gateway ceiling, so the deadline is short (`MCP_REPORT_BACK_ARM_TIMEOUT_MS`,
   * default 2000).
   */
  async armChatReportBack(
    name: string,
    executionId: string,
    parentExecutionId: string,
    sourceAgent?: string,
  ): Promise<boolean | undefined> {
    if (!this.token) return undefined;
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      Authorization: `Bearer ${this.token}`,
      "X-Via-MCP": "true",
    };
    if (sourceAgent) headers["X-Source-Agent"] = sourceAgent;
    const timeoutMs = Number(process.env.MCP_REPORT_BACK_ARM_TIMEOUT_MS || 2000);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await turnFetch(
        `${this.baseUrl}/api/agents/${encodeURIComponent(name)}/executions/${encodeURIComponent(executionId)}/report-back`,
        {
          method: "POST",
          headers,
          body: JSON.stringify({ parent_execution_id: parentExecutionId }),
          signal: controller.signal,
        },
      );
      if (!response.ok) {
        debugLog(`[chat] report-back arm refused for ${executionId} on '${name}': ${response.status} (#3295)`);
        return false;
      }
      const body = (await response.json()) as { armed?: unknown; reason?: unknown };
      if (body.armed !== true) {
        debugLog(`[chat] report-back not armed for ${executionId} on '${name}': ${String(body.reason ?? "?")} (#3295)`);
        return false;
      }
      return true;
    } catch (err) {
      debugLog(`[chat] report-back arm for ${executionId} on '${name}' unresolved: ${(err as Error)?.message} (#3295)`);
      return undefined;
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Get an agent's conversation history
   */
  async getChatHistory(name: string): Promise<ChatMessage[]> {
    // Backend returns array directly, not wrapped in { history: [...] }
    return this.request<ChatMessage[]>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/chat/history`
    );
  }

  /**
   * Get an agent's container logs
   */
  async getAgentLogs(name: string, lines: number = 100): Promise<string> {
    const response = await this.request<{ logs: string }>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/logs?tail=${lines}`
    );
    return response.logs;
  }

  // ============================================================================
  // Agent Workspace Files (#919 — pipeline introspection read surface)
  // ============================================================================

  /**
   * Recursively list files under a workspace directory via the existing
   * `GET /api/agents/{name}/files` surface (no new backend endpoint). Returns
   * a hierarchical tree; `path` values are relative to `/home/developer` and
   * each node carries an ISO-8601 `modified` mtime. A missing directory
   * surfaces as a 404 (mapped to `API error (404): …`) — callers decide
   * whether that means "empty" or "not found".
   *
   * @param name - Agent name
   * @param path - Directory to list (relative to home, e.g. `.trinity/pipelines`)
   * @param showHidden - Include dot-prefixed entries (default true here: the
   *   pipeline paths live under the hidden `.trinity` directory)
   */
  async listAgentFiles(
    name: string,
    path: string,
    showHidden: boolean = true
  ): Promise<AgentFileTreeResponse> {
    return this.request<AgentFileTreeResponse>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/files` +
        `?path=${encodeURIComponent(path)}&show_hidden=${showHidden}`
    );
  }

  /**
   * Download a single workspace file as plain text via the existing
   * `GET /api/agents/{name}/files/download` surface. Uses the shared `_fetch`
   * (auth + 401-retry + error mapping) but reads the body as text rather than
   * JSON — the download endpoint returns `PlainTextResponse`.
   *
   * @param name - Agent name
   * @param path - File path (relative to home, e.g.
   *   `.trinity/pipelines/demo.yaml`)
   */
  async downloadAgentFile(name: string, path: string): Promise<string> {
    const response = await this._fetch(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/files/download` +
        `?path=${encodeURIComponent(path)}`
    );
    return response.text();
  }

  // ============================================================================
  // Fan-Out (FANOUT-001)
  // ============================================================================

  /**
   * Fan out N independent tasks to an agent in parallel and collect results.
   *
   * Each subtask follows the standard execution path (visible on dashboard).
   * Results are collected with per-task status and returned as a single response.
   */
  async fanOut(
    name: string,
    tasks: Array<{ id: string; message: string }>,
    options?: {
      agent?: string;
      timeout_seconds?: number;
      max_concurrency?: number;
      policy?: string;
      model?: string;
      system_prompt?: string;
      allowed_tools?: string[];
      async_mode?: boolean;
      // ent#1105: the project to attribute the batch's executions to.
      project_id?: string;
    },
    sourceAgent?: string,
    mcpKeyInfo?: { keyId?: string; keyName?: string },
    idempotencyKey?: string
  ): Promise<FanOutDispatchResult | FanOutTimeoutReceipt | DepthRefusal> {
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      ...(this.token && { Authorization: `Bearer ${this.token}` }),
      "X-Via-MCP": "true",
    };

    // RELIABILITY-006 (#525): forward idempotency key (SDK-retry dedup).
    if (idempotencyKey) {
      headers["Idempotency-Key"] = idempotencyKey;
    }

    if (sourceAgent) {
      headers["X-Source-Agent"] = sourceAgent;
    }
    // #2389 — INERT: the backend no longer reads these. No router declares
    // `X-MCP-Key-Id`/`X-MCP-Key-Name` any more (a scan over the router tree
    // asserts it), because `Header(None)` validated nowhere let any
    // authenticated caller name someone else's credential in audit rows AND in
    // durable execution provenance. Provenance now derives from the presented
    // bearer. Kept only so a rolling deploy has one less moving part — the value
    // sent is the same key the bearer already identifies, so dropping it is an
    // MCP rebuild for zero behaviour change. Delete freely; never re-add a
    // backend reader.
    if (mcpKeyInfo?.keyId) {
      headers["X-MCP-Key-ID"] = mcpKeyInfo.keyId;
    }
    if (mcpKeyInfo?.keyName) {
      headers["X-MCP-Key-Name"] = mcpKeyInfo.keyName;
    }

    // Only include timeout_seconds if caller provided it, so the backend can
    // fall back to the target agent's configured execution_timeout_seconds.
    const body: Record<string, unknown> = {
      tasks,
      agent: options?.agent || "self",
      max_concurrency: options?.max_concurrency || 3,
      policy: options?.policy || "best-effort",
      model: options?.model,
      system_prompt: options?.system_prompt,
      allowed_tools: options?.allowed_tools,
    };
    if (options?.timeout_seconds !== undefined) {
      body.timeout_seconds = options.timeout_seconds;
    }
    if (options?.async_mode) {
      body.async_mode = true;
    }
    if (options?.project_id) {
      body.project_id = options.project_id;  // ent#1105: only when set
    }

    // #2670: bounded by OUR ceiling, not the backend's. The old
    // `(timeout_seconds ?? 7200) + 60` was written (#418) to avoid aborting
    // before the backend — correct against the backend, and irrelevant to the
    // party that actually gives up first: the MCP client's own 30-60s gateway
    // timeout kills the JSON-RPC call long before 7260s, and the caller sees a
    // bare `fetch failed` while N executions keep running.
    //
    // This is the third route of the #914 class and the one that hits it most
    // reliably, because a fan-out runs longer than any single task in it by
    // construction. Same knob as the other two so an operator has one number to
    // reason about, and `||` not `??` for the #1076 empty-string shadow.
    const timeoutMs = Number(process.env.MCP_CHAT_TIMEOUT_MS || 25000);
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    const startTime = Date.now();
    // Derived from the abort budget, never fixed (#2661): a constant window
    // turns raising MCP_CHAT_TIMEOUT_MS into a silent kill-switch for every
    // receipt, because the row is then always older than the window.
    const recoveryWindowMs = timeoutMs + 10_000;
    const messages = tasks.map((t) => t.message);

    let response: Response;
    try {
      response = await turnFetch(
        `${this.baseUrl}/api/agents/${encodeURIComponent(name)}/fan-out`,
        {
          method: "POST",
          headers,
          body: JSON.stringify(body),
          signal: controller.signal,
        }
      );
    } catch (err) {
      // AbortError ONLY, matching `/task` (#2661) and deliberately not `/chat`.
      // A `TypeError` can mean the request never landed, and on a route whose
      // normal state is N concurrent rows a wrong attribution is worse than a
      // loud error.
      if ((err as Error)?.name !== "AbortError") throw err;
      debugLog(
        `[fanOut] client abort after ${Date.now() - startTime}ms on '${name}'; ` +
        `attempting fan_out_id lookup (#2670)`
      );
      const { found: batch, narrowed } = await this.findRecentFanOut(name, mcpKeyInfo?.keyId, {
        messages,
        windowMs: recoveryWindowMs,
      });
      if (batch) {
        return this.fanOutReceipt(name, batch, tasks.length, timeoutMs);
      }
      if (narrowed) throw new Error(notFoundInNarrowedList("fan_out", name, timeoutMs));
      throw new Error(
        `MCP-server timeout on fan_out (${timeoutMs}ms) and no matching batch found on '${name}'. ` +
        `The tasks are probably still running — check list_recent_executions(agent_name="${name}") ` +
        `before re-sending, since a reworded fan-out derives a different idempotency key and ` +
        `dispatches the whole batch a second time (#2670).`
      );
    } finally {
      clearTimeout(timeoutId);
    }

    if (response.status === 409) {
      // #2670: an in-flight duplicate. The backend now returns the same
      // `{error, message, execution_id}` shape `/chat` and `/task` do, and for
      // this route that id is the BATCH id — attached to the idempotency claim
      // the moment it is minted. Reading it turns `API error (409)` into a
      // pollable receipt, which is the whole reason the backend shape changed.
      const body409 = await response.text();
      const fanOutId = extractIdempotencyExecutionId(body409);
      if (fanOutId) {
        return this.fanOutReceipt(
          name, { fan_out_id: fanOutId, execution_ids: [] }, tasks.length, timeoutMs,
          "A fan-out with this idempotency key is already running",
        );
      }
      throw new Error(`API error (409): ${body409}`);
    }

    if (!response.ok) {
      const error = await response.text();
      const refusal = parseDepthRefusal(response.status, error, name);
      if (refusal) {
        debugLog(`[fanOut] chain-depth refusal on '${name}' (depth ${refusal.depth} > ${refusal.max_depth}) (#2806)`);
        return refusal;
      }
      throw new Error(`API error (${response.status}): ${error}`);
    }

    return (await response.json()) as FanOutDispatchResult;
  }

  /** #2670: the receipt text, in one place so both paths word it identically. */
  private fanOutReceipt(
    agent: string,
    batch: { fan_out_id: string; execution_ids: string[] },
    taskCount: number,
    timeoutMs: number,
    lead = `MCP-server timeout (${timeoutMs}ms) on fan_out`,
  ): FanOutTimeoutReceipt {
    return {
      status: "fan_out_timeout",
      agent,
      fan_out_id: batch.fan_out_id,
      execution_ids: batch.execution_ids,
      task_count: taskCount,
      message:
        `${lead} — the batch is still running on '${agent}'. ` +
        `Poll get_fan_out_result(agent_name="${agent}", fan_out_id="${batch.fan_out_id}") ` +
        `instead of re-sending. An IDENTICAL re-send is deduplicated server-side and answers ` +
        `with this same batch; a REWORDED one derives a different idempotency key and ` +
        `dispatches all ${taskCount} tasks again (#2670).`,
    };
  }

  /**
   * #2670 recovery lookup: which batch did this call start?
   *
   * Reuses the `/task` recovery read verbatim — separately bounded
   * (`MCP_RECOVERY_TIMEOUT_MS`), no 401-reauth — because whatever is left of the
   * gateway budget is all this has, and an unbounded lookup reproduces the
   * `fetch failed` the feature exists to prevent.
   *
   * 50 rows: a fan-out is up to `MAX_TASKS` rows of its own, so a 10-row page
   * cannot even hold one batch.
   */
  private async findRecentFanOut(
    agentName: string,
    mcpKeyId?: string,
    opts: { messages?: readonly string[]; windowMs?: number } = {},
  ): Promise<{ found?: { fan_out_id: string; execution_ids: string[] }; narrowed: boolean }> {
    try {
      const { runs, narrowed } = await this.getRecentExecutionsForRecovery(agentName, 50);
      const found = pickRecentFanOut(runs, {
        mcpKeyId,
        now: Date.now(),
        messages: opts.messages,
        windowMs: opts.windowMs,
      });
      return { found, narrowed };
    } catch (err) {
      debugLog(`[fanOut] findRecentFanOut failed for '${agentName}': ${(err as Error)?.message}`);
      return { narrowed: false };
    }
  }

  /**
   * #2670: read one fan-out batch back from its execution rows.
   *
   * The polling surface the receipt points at. Goes through `request()` (not the
   * bounded recovery client) because this is an ordinary tool call with the
   * caller's full budget, not an abort-path lookup.
   */
  async getFanOutResult(agentName: string, fanOutId: string): Promise<FanOutBatchStatus> {
    return this.request<FanOutBatchStatus>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/fan-out/${encodeURIComponent(fanOutId)}`,
    );
  }

  // ============================================================================
  // Templates
  // ============================================================================

  /**
   * The runtimes a new agent can be created on (trinity-enterprise#1383)
   */
  async listRuntimes(): Promise<unknown> {
    return this.request<unknown>("GET", "/api/agents/runtimes");
  }

  /**
   * List available agent templates
   */
  async listTemplates(): Promise<Template[]> {
    return this.request<Template[]>("GET", "/api/templates");
  }

  /**
   * Get a specific template by ID
   */
  async getTemplate(templateId: string): Promise<Template> {
    return this.request<Template>(
      "GET",
      `/api/templates/${encodeURIComponent(templateId)}`
    );
  }

  // ============================================================================
  // Schedule Management
  // ============================================================================

  /**
   * List all schedules for an agent
   */
  async listAgentSchedules(agentName: string): Promise<Schedule[]> {
    return this.request<Schedule[]>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/schedules`
    );
  }

  /**
   * Create a new schedule for an agent
   */
  async createAgentSchedule(
    agentName: string,
    schedule: ScheduleCreate
  ): Promise<Schedule> {
    return this.request<Schedule>(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/schedules`,
      schedule
    );
  }

  /**
   * Get a specific schedule by ID
   */
  async getAgentSchedule(
    agentName: string,
    scheduleId: string
  ): Promise<Schedule> {
    return this.request<Schedule>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}`
    );
  }

  /**
   * Update an existing schedule
   */
  async updateAgentSchedule(
    agentName: string,
    scheduleId: string,
    updates: ScheduleUpdate
  ): Promise<Schedule> {
    return this.request<Schedule>(
      "PUT",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}`,
      updates
    );
  }

  /**
   * Delete a schedule
   */
  async deleteAgentSchedule(
    agentName: string,
    scheduleId: string
  ): Promise<void> {
    await this.request<void>(
      "DELETE",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}`
    );
  }

  /**
   * Enable a schedule
   */
  async enableAgentSchedule(
    agentName: string,
    scheduleId: string
  ): Promise<ScheduleToggleResult> {
    return this.request<ScheduleToggleResult>(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}/enable`
    );
  }

  /** An agent's autonomy switch and its schedule counts (#4902). */
  async getAgentAutonomy(agentName: string): Promise<AgentAutonomyStatus> {
    return this.request<AgentAutonomyStatus>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/autonomy`
    );
  }

  /** An agent's run limits: the `run_limits` block of GET /guardrails (trinity-enterprise#1512). */
  async getAgentRunLimits(agentName: string): Promise<{ agent_name: string } & AgentRunLimits> {
    const res = await this.request<{ agent_name: string; run_limits: AgentRunLimits }>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/guardrails`
    );
    return { agent_name: res.agent_name ?? agentName, ...res.run_limits };
  }

  /**
   * Set an agent's run limits alone (trinity-enterprise#1512): PUT /run-limits
   * keeps every other guardrail, where PUT /guardrails would replace them.
   */
  async setAgentRunLimits(agentName: string, limits: AgentRunLimitsUpdate): Promise<AgentRunLimitsSetResult> {
    return this.request<AgentRunLimitsSetResult>(
      "PUT",
      `/api/agents/${encodeURIComponent(agentName)}/run-limits`,
      limits
    );
  }

  /** Turn an agent's autonomy on or off (#4902). Backend: require_person + owner or admin. */
  async setAgentAutonomy(agentName: string, enabled: boolean): Promise<AgentAutonomyStatus> {
    return this.request<AgentAutonomyStatus>(
      "PUT",
      `/api/agents/${encodeURIComponent(agentName)}/autonomy`,
      { enabled }
    );
  }

  /**
   * Disable a schedule
   */
  async disableAgentSchedule(
    agentName: string,
    scheduleId: string
  ): Promise<ScheduleToggleResult> {
    return this.request<ScheduleToggleResult>(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}/disable`
    );
  }

  /**
   * Manually trigger a schedule execution
   *
   * @param sourceAgent - Triggering agent, for agent-scoped keys
   * @param mcpKeyInfo - MCP key identity (AUDIT-001 / #1970 execution origin)
   */
  async triggerAgentSchedule(
    agentName: string,
    scheduleId: string,
    sourceAgent?: string,
    mcpKeyInfo?: { keyId?: string; keyName?: string }
  ): Promise<ScheduleTriggerResult> {
    // #1970: send the same origin headers `chat()` does. The backend forwards
    // them to the scheduler, which persists them on the execution row. Without
    // this an MCP-triggered run attributes to the key OWNER but not to which
    // key or which agent pulled the trigger — the part that identifies the
    // actor when one human owns many keys and many agents.
    const headers: Record<string, string> = {};
    if (sourceAgent) {
      headers["X-Source-Agent"] = sourceAgent;
    }
    // #2389 — INERT: the backend no longer reads these. No router declares
    // `X-MCP-Key-Id`/`X-MCP-Key-Name` any more (a scan over the router tree
    // asserts it), because `Header(None)` validated nowhere let any
    // authenticated caller name someone else's credential in audit rows AND in
    // durable execution provenance. Provenance now derives from the presented
    // bearer. Kept only so a rolling deploy has one less moving part — the value
    // sent is the same key the bearer already identifies, so dropping it is an
    // MCP rebuild for zero behaviour change. Delete freely; never re-add a
    // backend reader.
    if (mcpKeyInfo?.keyId) {
      headers["X-MCP-Key-ID"] = mcpKeyInfo.keyId;
    }
    if (mcpKeyInfo?.keyName) {
      headers["X-MCP-Key-Name"] = mcpKeyInfo.keyName;
    }

    return this.request<ScheduleTriggerResult>(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}/trigger`,
      undefined,
      false,
      undefined,
      headers
    );
  }

  /**
   * Get execution history for a specific schedule
   */
  async getScheduleExecutions(
    agentName: string,
    scheduleId: string,
    limit: number = 20
  ): Promise<ScheduleExecution[]> {
    return this.request<ScheduleExecution[]>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/schedules/${encodeURIComponent(scheduleId)}/executions?limit=${limit}`
    );
  }

  /**
   * Search the execution corpus (enterprise `execution_search`, ent#653).
   *
   * Proxies `GET /api/enterprise/execution-search`. The route is
   * entitlement-gated and refuses agent-scoped keys; an OSS build has no
   * route at all (404) — the tool turns both into an honest envelope.
   */
  async searchExecutions(params: ExecutionSearchParams): Promise<ExecutionSearchResult> {
    const qs = new URLSearchParams();
    qs.set("q", params.query);
    if (params.mode) qs.set("mode", params.mode);
    if (params.agents && params.agents.length > 0) qs.set("agents", params.agents.join(","));
    if (params.fields && params.fields.length > 0) qs.set("fields", params.fields.join(","));
    if (params.status) qs.set("status", params.status);
    if (params.triggered_by) qs.set("triggered_by", params.triggered_by);
    if (params.hours !== undefined) qs.set("hours", String(params.hours));
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.offset !== undefined) qs.set("offset", String(params.offset));
    if (params.context !== undefined) qs.set("context", String(params.context));
    return this.request<ExecutionSearchResult>(
      "GET",
      `/api/enterprise/execution-search?${qs.toString()}`
    );
  }

  /**
   * Get all executions for an agent across all schedules
   */
  async getAgentExecutions(
    agentName: string,
    limit: number = 20
  ): Promise<ScheduleExecution[]> {
    return this.request<ScheduleExecution[]>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/executions?limit=${limit}`
    );
  }

  /**
   * Get a specific execution by ID (MCP-007)
   */
  async getExecution(
    agentName: string,
    executionId: string
  ): Promise<ScheduleExecution> {
    return this.request<ScheduleExecution>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/executions/${encodeURIComponent(executionId)}`
    );
  }

  /**
   * End one execution on an agent (trinity-enterprise#1480): a running turn is
   * terminated, a queued or parked one withdrawn; the agent keeps running.
   */
  async terminateExecution(
    agentName: string,
    executionId: string
  ): Promise<{ status?: string; execution_id?: string; [k: string]: unknown }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/executions/${encodeURIComponent(executionId)}/terminate`
    );
  }

  /**
   * Get the full execution log/transcript for an execution (MCP-007)
   */
  async getExecutionLog(
    agentName: string,
    executionId: string
  ): Promise<{ execution_id: string; agent_name: string; log: unknown }> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/executions/${encodeURIComponent(executionId)}/log`
    );
  }

  /**
   * Get cross-agent activity timeline (MCP-007)
   */
  async getActivityTimeline(params: {
    start_time?: string;
    end_time?: string;
    activity_types?: string;
    limit?: number;
  } = {}): Promise<ActivityTimelineResponse> {
    const searchParams = new URLSearchParams();
    if (params.start_time) searchParams.set("start_time", params.start_time);
    if (params.end_time) searchParams.set("end_time", params.end_time);
    if (params.activity_types) searchParams.set("activity_types", params.activity_types);
    if (params.limit) searchParams.set("limit", String(params.limit));
    const qs = searchParams.toString();
    return this.request<ActivityTimelineResponse>(
      "GET",
      `/api/activities/timeline${qs ? `?${qs}` : ""}`
    );
  }

  // ============================================================================
  // Tags (ORG-001)
  // ============================================================================

  /**
   * List all unique tags with agent counts
   */
  async listAllTags(): Promise<{ tags: Array<{ tag: string; count: number }> }> {
    return this.request<{ tags: Array<{ tag: string; count: number }> }>(
      "GET",
      "/api/tags"
    );
  }

  /**
   * Get tags for a specific agent
   */
  async getAgentTags(name: string): Promise<{ agent_name: string; tags: string[] }> {
    return this.request<{ agent_name: string; tags: string[] }>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/tags`
    );
  }

  /**
   * Add a single tag to an agent
   */
  async addAgentTag(name: string, tag: string): Promise<{ agent_name: string; tags: string[] }> {
    return this.request<{ agent_name: string; tags: string[] }>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/tags/${encodeURIComponent(tag)}`
    );
  }

  /**
   * Remove a single tag from an agent
   */
  async removeAgentTag(name: string, tag: string): Promise<{ agent_name: string; tags: string[] }> {
    return this.request<{ agent_name: string; tags: string[] }>(
      "DELETE",
      `/api/agents/${encodeURIComponent(name)}/tags/${encodeURIComponent(tag)}`
    );
  }

  /**
   * Replace all tags for an agent
   */
  async setAgentTags(name: string, tags: string[]): Promise<{ agent_name: string; tags: string[] }> {
    return this.request<{ agent_name: string; tags: string[] }>(
      "PUT",
      `/api/agents/${encodeURIComponent(name)}/tags`,
      { tags }
    );
  }

  // ============================================================================
  // Notifications (NOTIF-001)
  // ============================================================================

  /**
   * Create a notification from an agent
   */
  async createNotification(data: {
    notification_type: string;
    title: string;
    message?: string;
    priority?: string;
    category?: string;
    metadata?: Record<string, unknown>;
  }): Promise<{
    id: string;
    agent_name: string;
    notification_type: string;
    title: string;
    message?: string;
    priority: string;
    category?: string;
    metadata?: Record<string, unknown>;
    status: string;
    created_at: string;
  }> {
    return this.request(
      "POST",
      "/api/notifications",
      data
    );
  }

  /**
   * Publish a structured agent report (#918). The path agent is the calling
   * agent (resolved from the auth context by the report tool); the backend
   * self-gates an agent-scoped key to itself.
   */
  async createReport(
    agentName: string,
    data: {
      report_type: string;
      title: string;
      payload: Record<string, unknown>;
      display_hint?: string;
      schema_version?: number;
      period_start?: string;
      period_end?: string;
      // ent#365 — audience + the turn it is published from. Both optional;
      // the backend validates the address against the agent's roster and
      // resolves the chat itself.
      audience_email?: string;
      to?: string;
      execution_id?: string;
    },
    // trinity-enterprise#1853: the publishing turn as the platform saw it
    // (#2392), as for `raiseAsk`. A delivery to a role's seat needs it.
    turn?: string
  ): Promise<{
    id: string;
    agent_name: string;
    report_type: string;
    title: string;
    created_at: string;
    delivery?: string | null;
    delivery_reason?: string | null;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/reports`,
      data,
      false,
      undefined,
      turn ? { "X-Trinity-Execution-Id": turn } : undefined
    );
  }

  // =========================================================================
  // Declared business metrics (trinity-enterprise#478)
  // =========================================================================

  /**
   * Record a batch of metric points as `agentName`.
   *
   * The agent name comes from the MCP auth context, never from tool input; the
   * backend self-gates it again on its own side.
   */
  async recordMetrics(
    agentName: string,
    data: {
      points: Array<{
        metric: string;
        value: number | string;
        ts?: string;
        dims?: Record<string, string>;
      }>;
      idempotency_key?: string;
      execution_id?: string;
    }
  ): Promise<{
    success: boolean;
    agent_name: string;
    recorded: number;
    deduplicated: number;
    corrected?: number;
    replayed: boolean;
    points: Array<{ index: number; ts: string; idempotency_key: string }>;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/metrics/points`,
      data
    );
  }

  /**
   * Read the calling agent's recorded metrics with freshness (ent#479).
   *
   * Query knobs only — the agent is in the PATH and the backend self-gates it,
   * so there is nothing here that could point the read at another agent.
   */
  async getAgentMetrics(
    agentName: string,
    options: {
      metric?: string;
      window?: string;
      since?: string;
      until?: string;
      include_retired?: boolean;
      series_limit?: number;
    } = {}
  ): Promise<Record<string, unknown>> {
    const params = new URLSearchParams();
    if (options.metric) params.set("metric", options.metric);
    if (options.window) params.set("window", options.window);
    if (options.since) params.set("since", options.since);
    if (options.until) params.set("until", options.until);
    if (options.include_retired) params.set("include_retired", "true");
    if (options.series_limit) params.set("series_limit", String(options.series_limit));
    const query = params.toString();
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/metrics${query ? `?${query}` : ""}`
    );
  }

  async getAgentObjectives(agentName: string): Promise<Record<string, unknown>> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/objectives`
    );
  }

  /**
   * Re-read the agent's template.yaml and reconcile its declared metrics.
   *
   * The remedy named by `record_metrics`'s `metric_undeclared` hint, so it has
   * to be reachable from the same place the hint is read (ent#478, TD-4).
   */
  async refreshMetricDefinitions(
    agentName: string
  ): Promise<Record<string, unknown>> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/metrics/definitions/refresh`,
      {}
    );
  }

  // =========================================================================
  // Agent canvas (ent#438)
  // =========================================================================

  /**
   * Write (create or replace) one canvas. PUT, because the operation is
   * idempotent on (agent, canvas_id) — that is the surface's whole contract.
   */
  async writeCanvas(
    agentName: string,
    canvasId: string,
    data: {
      title?: string;
      blocks: Array<{ kind: string; title?: string; slot?: string; payload?: unknown }>;
      audience?: "operator" | "roster";
      template?: string;
      execution_id?: string;
    }
  ): Promise<Record<string, unknown>> {
    return this.request(
      "PUT",
      `/api/agents/${encodeURIComponent(agentName)}/canvas/${encodeURIComponent(canvasId)}`,
      data
    );
  }

  /**
   * Replace only the named blocks of an existing canvas (ent#536). PATCH:
   * order is kept, unknown ids are refused by name, title/audience untouched.
   */
  async patchCanvas(
    agentName: string,
    canvasId: string,
    data: {
      blocks: Array<{ id: string; kind: string; title?: string; payload?: unknown }>;
      execution_id?: string;
    }
  ): Promise<Record<string, unknown>> {
    return this.request(
      "PATCH",
      `/api/agents/${encodeURIComponent(agentName)}/canvas/${encodeURIComponent(canvasId)}`,
      data
    );
  }

  /** One canvas with its blocks. */
  async getCanvas(agentName: string, canvasId: string): Promise<Record<string, unknown>> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/canvas/${encodeURIComponent(canvasId)}`
    );
  }

  /**
   * Which canvas the user has open for this turn (ent#555).
   *
   * Called when a canvas tool was given no `canvas_id`, so "add a column to
   * this" lands on the surface the person is looking at rather than on `main`.
   */
  async getCanvasContext(
    agentName: string,
    executionId?: string
  ): Promise<Record<string, unknown>> {
    const qs = executionId ? `?execution_id=${encodeURIComponent(executionId)}` : "";
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/canvas/context${qs}`
    );
  }

  /** Canvas metadata for one agent, newest-updated first (no blocks). */
  async listCanvases(agentName: string): Promise<Array<Record<string, unknown>>> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/canvas`
    );
  }

  /** Remove a canvas. Idempotent — clearing an absent canvas succeeds. */
  async clearCanvas(agentName: string, canvasId: string): Promise<Record<string, unknown>> {
    return this.request(
      "DELETE",
      `/api/agents/${encodeURIComponent(agentName)}/canvas/${encodeURIComponent(canvasId)}`
    );
  }

  /**
   * List reports across accessible agents — METADATA only, no payload (#1538).
   * The backend scopes to the caller's accessible agents; an agent-scoped key is
   * narrowed further to {self} ∪ permitted by the tool layer.
   */
  async listReports(params: ReportListParams): Promise<ReportSummary[]> {
    return this.request("GET", reportListTarget(params));
  }

  /**
   * List one agent's reports (metadata only) (#1538).
   */
  async listAgentReports(
    agentName: string,
    params: {
      report_type?: string;
      hours?: number;
      search?: string;
      limit?: number;
      offset?: number;
    }
  ): Promise<ReportSummary[]> {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") qs.append(k, String(v));
    }
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/reports${suffix}`
    );
  }

  /**
   * Fetch one report INCLUDING its payload (#1538). The backend answers 404 —
   * not 403 — when the caller cannot access the owning agent, so an id cannot be
   * probed for existence.
   */
  async getReport(reportId: string): Promise<Record<string, unknown>> {
    return this.request("GET", `/api/reports/${encodeURIComponent(reportId)}`);
  }

  // ============================================================================
  // Operator Queue (OPS-001, #1101) — read surface
  // ============================================================================

  /**
   * List operator-queue (Operating Room) items with optional filters. The
   * backend applies owner-level accessible-agent filtering, narrows an
   * agent-scoped key to {self} ∪ permitted, and intersects `agent_names`
   * (trinity-enterprise#815); the MCP tool layer still gates agent-scoped keys.
   */
  async listOperatorQueue(
    params: OperatorQueueListParams = {},
  ): Promise<OperatorQueueListResponse> {
    return this.request<OperatorQueueListResponse>("GET", operatorQueueListTarget(params));
  }

  /**
   * Get a single operator-queue item by id.
   */
  async getOperatorQueueItem(itemId: string): Promise<OperatorQueueItem> {
    return this.request<OperatorQueueItem>(
      "GET",
      `/api/operator-queue/${encodeURIComponent(itemId)}`,
    );
  }

  /**
   * An agent's own ask, by the request_id it chose (trinity-enterprise#611).
   * Proxies GET /api/agents/{name}/operator-queue/{request_id}: the backend
   * answers only the agent's own key (or the system key as trinity-system)
   * with a redacted projection, and still after Clear All.
   */
  async getMyAsk(agentName: string, requestId: string): Promise<OperatorQueueAskReadback> {
    return this.request<OperatorQueueAskReadback>(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/operator-queue/${encodeURIComponent(requestId)}`,
    );
  }

  /**
   * Raise an ask as the agent itself (trinity-enterprise#611). Proxies
   * POST /api/agents/{name}/operator-queue: the backend answers only the
   * agent's own key (or the system key as trinity-system), 201 with the
   * receipt on a new ask and 200 with the first receipt on a replay. A refusal
   * (422 / 429 / 403) is thrown as an ApiError carrying the named code.
   */
  async raiseAsk(agentName: string, body: OperatorAskCreate, turn?: string): Promise<OperatorAskReceipt> {
    // ent#661 v3: the raising turn as the platform saw it (#2392), so an ask
    // raised in a project chat is found on the project.
    return this.request<OperatorAskReceipt>(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/operator-queue`,
      body,
      false,
      undefined,
      turn ? { "X-Trinity-Execution-Id": turn } : undefined,
    );
  }

  /**
   * End one of the agent's OWN pending asks with a reason and no successor
   * (trinity-enterprise#901). Proxies
   * POST /api/agents/{name}/operator-queue/{request_id}/withdraw: the backend
   * answers only the agent's own key (or the system key as trinity-system),
   * 200 with the receipt (`status: "withdrawn"`, or `"replayed"` when this
   * agent already withdrew it). A refusal (404 ask_not_found / 409 ask_ended /
   * 422 invalid_reason) is thrown as an ApiError carrying the named code.
   * `turn` is the withdrawing turn (#2392), as for `raiseAsk`: the resolved card
   * says whose turn it was (abilityai/trinity-enterprise#1632).
   */
  async withdrawAsk(
    agentName: string, requestId: string, body: OperatorAskWithdraw, turn?: string,
  ): Promise<OperatorAskReceipt> {
    return this.request<OperatorAskReceipt>(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/operator-queue/${encodeURIComponent(requestId)}/withdraw`,
      body,
      false,
      undefined,
      turn ? { "X-Trinity-Execution-Id": turn } : undefined,
    );
  }

  /**
   * Respond to (resolve) a pending operator-queue item (OPS-001, #1104).
   * Proxies POST /api/operator-queue/{id}/respond. The backend 400s if the
   * item is not in a respondable (`pending`) state — surfaced as a thrown
   * Error the tool layer catches and returns as a structured `{ error }`.
   */
  async respondToOperatorQueueItem(
    itemId: string,
    body: { response: string; response_text?: string; acknowledge_divergence?: boolean },
  ): Promise<OperatorQueueItem> {
    return this.request<OperatorQueueItem>(
      "POST",
      `/api/operator-queue/${encodeURIComponent(itemId)}/respond`,
      body,
    );
  }

  // ============================================================================
  // Outbound File Sharing (FILES-001)
  // ============================================================================

  /**
   * Mint a public download URL for a file the agent wrote to its
   * /home/developer/public/ directory. Requires the agent's file_sharing
   * toggle to be enabled (see PUT /api/agents/{name}/file-sharing).
   */
  async shareAgentFile(
    agentName: string,
    data: {
      filename: string;
      display_name?: string;
      expires_in?: number;
      execution_id?: string;
      dedup_label?: string;
      audience_email?: string;
    }
  ): Promise<{
    file_id: string;
    url: string;
    expires_at: string;
    size_bytes: number;
    mime_type?: string;
    visible_to_requester?: boolean | null;
    visibility_note?: string | null;
    addressed_to?: string | null;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/shared-files`,
      data
    );
  }

  // ============================================================================
  // Proactive Messaging (Issue #321)
  // ============================================================================

  /**
   * Send a proactive message to a user by verified email
   */
  async sendUserMessage(
    agentName: string,
    data: {
      recipient_email?: string;
      to?: string;
      text: string;
      channel?: "auto" | "telegram" | "slack" | "web";
      reply_to_thread?: boolean;
      execution_id?: string;
      dedup_label?: string;
      idempotency_key?: string;
      idempotency_ttl?: number;
    },
    // trinity-enterprise#1853: the sending turn, as for `createReport`.
    turn?: string
  ): Promise<{
    success: boolean;
    channel: string;
    message_id?: string;
    error?: string;
    delivery?: string;
    delivery_reason?: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/messages`,
      data,
      false,
      undefined,
      turn ? { "X-Trinity-Execution-Id": turn } : undefined
    );
  }

  /**
   * Deliver one reply of the current channel turn as a spoken voice note
   * (trinity-enterprise#117). The backend resolves the channel destination from
   * the execution_id and gates on the agent + per-channel voice flags. Fail-soft:
   * returns delivered=false (not an error) when voice can't be delivered.
   */
  async sendVoiceReply(
    agentName: string,
    data: {
      text: string;
      execution_id: string;
      dedup_label?: string;
      /** ent#700: address the note to a person (proactive path) — a role (`to`)
       *  or, deprecated, an email; never both; always with `channel`. */
      to?: "primary" | "approver" | "viewer";
      recipient_email?: string;
      channel?: "telegram" | "slack" | "whatsapp";
      /** ent#665: one note per recipient and key across runs. Needs an address. */
      idempotency_key?: string;
      idempotency_ttl?: number;
    }
  ): Promise<{
    delivered: boolean;
    channel?: string;
    reason?: string;
    /** ent#665: present only when an idempotency_key was sent. */
    sent?: boolean;
    suppressed_by?: string;
    first_sent_at?: string;
    first_execution_id?: string;
    /** Set with reason "text_too_long" (TTS_MAX_CHARS). */
    max_chars?: number;
    /** #2157: plain-language explanation of a refusal, for surfaces where the
     *  machine `reason` alone leads an agent to a wrong conclusion (the portal
     *  narrates the agent's text, so "no voice note here" ≠ "no voice here"). */
    guidance?: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/voice-reply`,
      data
    );
  }

  // ============================================================================
  // VoIP Telephony (VOIP-001, #1056)
  // ============================================================================

  /**
   * Place an outbound phone call from the agent to a user. Server-side gated
   * (VoIP enabled + voice binding) and rate-limited.
   */
  async placeVoipCall(
    agentName: string,
    data: {
      to_number: string;
      context?: string;
      process_transcript?: boolean;
      execution_id?: string;
      dedup_label?: string;
      idempotency_key?: string;
      idempotency_ttl?: number;
    }
  ): Promise<{
    call_id: string;
    status: string;
    to_number: string;
    twilio_call_sid?: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/voip/call`,
      data
    );
  }

  // ============================================================================
  // Per-User Memory Write (MEM-001, #888)
  // ============================================================================

  /**
   * Write the per-user memory blob for the user currently being served.
   * The user email is resolved server-side from the execution record —
   * the caller only supplies the execution_id and the memory text.
   */
  async writeUserMemory(
    agentName: string,
    data: {
      execution_id: string;
      memory_text: string;
    }
  ): Promise<{
    success: boolean;
    agent_name: string;
    user_email: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/user-memory`,
      data
    );
  }

  /**
   * Search the agent's retrieval memory (trinity-enterprise#1028). The scope —
   * the person the execution serves, or the agent's own work on a headless run
   * — is resolved server-side from `execution_id`, never from the caller.
   */
  async searchMemory(
    agentName: string,
    data: {
      execution_id: string;
      query: string;
      k?: number;
    }
  ): Promise<{
    agent_name: string;
    scope: "agent" | "person";
    hits: Array<{
      id: string;
      text: string;
      line: string;
      source: string;
      execution_id: string | null;
      created_at: string;
      updated_at: string | null;
      relevance: number;
      score: number;
    }>;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/retrieval-memory/search`,
      data
    );
  }

  // ============================================================================
  // Seat Decision Record (trinity-enterprise#638, R25)
  // ============================================================================

  /**
   * Record a decision for the seat an execution serves. The seat is resolved
   * server-side from `execution_id`; `idempotencyKey` makes a transport retry
   * record once (Invariant #18).
   */
  async recordSeatDecision(
    agentName: string,
    data: Record<string, unknown>,
    idempotencyKey?: string,
    turn?: string
  ): Promise<{ success: boolean; decision: Record<string, unknown>; hint?: string | null; replayed?: boolean }> {
    // #2984 review: the platform-stamped turn travels with the record — the
    // backend accepts an agent's decision only for the turn it is running.
    const headers: Record<string, string> = {};
    if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
    if (turn) headers["X-Trinity-Execution-Id"] = turn;
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/decisions`,
      data,
      false,
      undefined,
      Object.keys(headers).length ? headers : undefined
    );
  }

  /** The seat's autonomy dial: which ask classes are unprompted and why not (ent#641). */
  async getSeatAutonomy(
    agentName: string,
    executionId: string
  ): Promise<Record<string, unknown>> {
    const q = new URLSearchParams({ execution_id: executionId });
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/seat-autonomy?${q.toString()}`
    );
  }

  /** The seat's standing decisions + evidence stats (no person emails). */
  async listSeatDecisions(
    agentName: string,
    executionId: string,
    includeHistory: boolean = false
  ): Promise<{ agent_name: string; decisions: Record<string, unknown>[]; stats: Record<string, unknown> }> {
    const q = new URLSearchParams({ execution_id: executionId });
    if (includeHistory) q.set("include_history", "true");
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/decisions?${q.toString()}`
    );
  }

  // ============================================================================
  // Agent Event Subscriptions (EVT-001)
  // ============================================================================

  /**
   * Emit an event from an agent
   */
  async emitEvent(data: {
    event_type: string;
    payload?: Record<string, unknown>;
  }): Promise<{
    id: string;
    source_agent: string;
    event_type: string;
    payload?: Record<string, unknown>;
    subscriptions_triggered: number;
    created_at: string;
  }> {
    return this.request(
      "POST",
      "/api/events",
      data
    );
  }

  /**
   * Create an event subscription
   */
  async createEventSubscription(
    agentName: string,
    data: {
      source_agent: string;
      event_type: string;
      target_message: string;
      enabled?: boolean;
    }
  ): Promise<{
    id: string;
    subscriber_agent: string;
    source_agent: string;
    event_type: string;
    target_message: string;
    enabled: boolean;
    created_at: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/event-subscriptions`,
      data
    );
  }

  /**
   * List event subscriptions for an agent
   */
  async listEventSubscriptions(
    agentName: string,
    direction: string = "subscriber"
  ): Promise<{
    count: number;
    subscriptions: Array<{
      id: string;
      subscriber_agent: string;
      source_agent: string;
      event_type: string;
      target_message: string;
      enabled: boolean;
      // trinity#4986: present only for a caller who may manage the subscriber.
      permission_block_reason?: string | null;
    }>;
  }> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/event-subscriptions?direction=${direction}`
    );
  }

  /**
   * Delete an event subscription
   */
  async deleteEventSubscription(subscriptionId: string): Promise<{ status: string }> {
    return this.request(
      "DELETE",
      `/api/event-subscriptions/${encodeURIComponent(subscriptionId)}`
    );
  }

  // ============================================================================
  // Health
  // ============================================================================

  /**
   * Check if the Trinity API is healthy (no auth required)
   */
  async healthCheck(): Promise<{ status: string; timestamp: string }> {
    const response = await turnFetch(`${this.baseUrl}/health`);
    if (!response.ok) {
      throw new Error(`Health check failed: ${response.statusText}`);
    }
    return (await response.json()) as { status: string; timestamp: string };
  }

  // ============================================================================
  // Inline email auth (#848)
  // ============================================================================
  //
  // Timeout for the three control-plane calls (request/verify/playbooks). Chat
  // uses the longer MCP_CHAT_TIMEOUT_MS ceiling, matching the key-based path.
  //
  // These bypass `_fetch` on purpose: an anonymous session has no bearer token,
  // and `_fetch` throws without one. They authenticate the *caller* (this MCP
  // server) with the internal secret instead. The secret proves who is asking;
  // it never proves authorization — the backend gates every inline-auth call on
  // the verified email's own access (`email_has_agent_access`).

  /**
   * Bounded fetch for the inline-auth surface (#848).
   *
   * These four calls originally used bare `fetch` with no timeout, so a slow or
   * hung agent pinned a socket and the anonymous tool call forever — and,
   * because no tool sets `timeoutMs`, FastMCP's own tool timeout never fires
   * either. The key-based chat path already bounds itself
   * (MCP_CHAT_TIMEOUT_MS, see `chat`); leaving the inline path unbounded made
   * the two caller tiers behave differently for the same underlying agent.
   */
  private async internalFetch(
    path: string,
    body: unknown,
    timeoutMs: number
  ): Promise<Response> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await turnFetch(`${this.baseUrl}${path}`, {
        method: "POST",
        headers: this.internalHeaders(),
        body: JSON.stringify(body),
        signal: controller.signal,
      });
    } catch (err) {
      if (err instanceof Error && err.name === "AbortError") {
        throw new InternalFetchTimeout(timeoutMs);
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  private internalHeaders(): Record<string, string> {
    const secret = process.env.INTERNAL_API_SECRET || "";
    if (!secret) {
      throw new Error(
        "INTERNAL_API_SECRET is not set — inline email auth (#848) cannot reach the backend."
      );
    }
    return { "Content-Type": "application/json", "X-Internal-Secret": secret };
  }

  /**
   * Ask the backend to email a login code. Fire-and-forget by contract: the
   * backend always answers 202 with a constant body regardless of whether the
   * address is known, so this resolves identically in both cases and callers
   * must not branch on the result (#186 enumeration safety).
   */
  async requestInlineLoginCode(email: string, sessionId?: string): Promise<void> {
    const response = await this.internalFetch(
      "/api/internal/mcp-auth/request",
      { email, session_id: sessionId },
      INLINE_AUTH_TIMEOUT_MS
    );
    if (!response.ok) {
      throw new Error(`Inline login request failed: ${response.status}`);
    }
  }

  /**
   * Verify a login code and resolve what the address may reach. Returns the
   * verified identity plus the agents shared with it; never a credential.
   */
  async verifyInlineLoginCode(
    email: string,
    code: string,
    sessionId?: string
  ): Promise<{
    verified: boolean;
    username?: string;
    agents?: Array<{ name: string; description?: string }>;
  }> {
    const response = await this.internalFetch(
      "/api/internal/mcp-auth/verify",
      { email, code, session_id: sessionId },
      INLINE_AUTH_TIMEOUT_MS
    );
    if (response.status === 401) {
      return { verified: false };
    }
    if (!response.ok) {
      throw new Error(`Inline login verification failed: ${response.status}`);
    }
    return (await response.json()) as {
      verified: boolean;
      username?: string;
      agents?: Array<{ name: string; description?: string }>;
    };
  }

  /**
   * Exposed playbooks for `agent`, acting as a verified email.
   *
   * The backend re-gates this on `email_has_agent_access(agent, email)` — the
   * internal secret says who is asking, never what they may reach.
   */
  async getInlineConnectorPlaybooks(
    email: string,
    agent: string
  ): Promise<Array<{ name: string; description?: string; script?: boolean }>> {
    const response = await this.internalFetch(
      "/api/internal/mcp-auth/playbooks",
      { email, agent },
      INLINE_AUTH_TIMEOUT_MS
    );
    if (response.status === 403) {
      throw new Error(`You do not have access to "${agent}".`);
    }
    if (!response.ok) {
      throw new Error(`Could not list playbooks for "${agent}": ${response.status}`);
    }
    return (await response.json()) as Array<{ name: string; description?: string; script?: boolean }>;
  }

  /**
   * Chat with `agent` acting as a verified email. Same backend gate as above.
   *
   * trinity-enterprise#1412: `idempotencyKey` rides in the body (Invariant #18),
   * so a repeat of the call starts no second run. A wait that ends — this
   * server's own, or the backend's (504) — throws `ChatWaitEnded`, and the
   * caller reads the run from the claim (`getInlineConnectorReceipt`). A 409
   * for a run in flight is that run's receipt.
   */
  async inlineConnectorChat(
    email: string,
    agent: string,
    message: string,
    idempotencyKey?: string
  ): Promise<unknown> {
    // Chat gets the same ceiling as the key-based path so the two caller tiers
    // time out identically for the same agent.
    const timeoutMs = Number(process.env.MCP_CHAT_TIMEOUT_MS || 25000);
    let response: Response;
    try {
      response = await this.internalFetch(
        "/api/internal/mcp-auth/chat",
        { email, agent, message, ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}) },
        timeoutMs
      );
    } catch (err) {
      if (err instanceof InternalFetchTimeout) throw new ChatWaitEnded(timeoutMs);
      throw err;
    }
    // trinity#3274: a gated skill answers like it does on the other tiers —
    // checked first, so a named refusal (even a 403) keeps its code.
    const gate = await readGateResult(response, agent);
    if (gate) return gate;
    if (response.status === 403) {
      throw new Error(`You do not have access to "${agent}".`);
    }
    if (response.status === 504) throw new ChatWaitEnded(timeoutMs);
    if (response.status === 409) {
      const executionId = extractIdempotencyExecutionId(await response.text());
      if (executionId) {
        return { status: "queued_timeout", agent, execution_id: executionId, idempotent_replay: true };
      }
      throw stillStartingError(agent);
    }
    if (!response.ok) {
      throw new Error(`Chat with "${agent}" failed: ${response.status}`);
    }
    return markIdempotentReplay(response, await response.json());
  }

  // ----------------------------------------------------------------------
  // Connector long runs (trinity-enterprise#1412): which run a call started,
  // and what that run answered. Two paths, like every connector call: the
  // connector key's own bearer, or the verified email over the internal
  // surface. All four are reads.
  // ----------------------------------------------------------------------

  /**
   * Which run the connector key's claim for `idempotencyKey` names. Best
   * effort on a short deadline (what is left of the client's tool-call
   * window): any failure is `undefined`, and the caller then says the run has
   * no id yet rather than failing the tool call.
   */
  async getConnectorReceipt(agent: string, idempotencyKey: string): Promise<ConnectorClaim | undefined> {
    if (!this.token) return undefined;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), receiptReadTimeoutMs());
    try {
      const response = await turnFetch(
        `${this.baseUrl}/api/agents/${encodeURIComponent(agent)}/connector/receipt?key=${encodeURIComponent(idempotencyKey)}`,
        { method: "GET", headers: { Authorization: `Bearer ${this.token}` }, signal: controller.signal },
      );
      if (!response.ok) return undefined;
      return parseConnectorClaim(await response.json());
    } catch (err) {
      debugLog(`[connector] receipt read failed for '${agent}': ${(err as Error)?.message}`);
      return undefined;
    } finally {
      clearTimeout(timer);
    }
  }

  /** The keyless twin of `getConnectorReceipt`, as a verified email. */
  async getInlineConnectorReceipt(
    email: string,
    agent: string,
    idempotencyKey: string
  ): Promise<ConnectorClaim | undefined> {
    try {
      const response = await this.internalFetch(
        "/api/internal/mcp-auth/receipt",
        { email, agent, idempotency_key: idempotencyKey },
        receiptReadTimeoutMs()
      );
      if (!response.ok) return undefined;
      return parseConnectorClaim(await response.json());
    } catch (err) {
      debugLog(`[connector] keyless receipt read failed for '${agent}': ${(err as Error)?.message}`);
      return undefined;
    }
  }

  /** Read a run's result with the connector key that started it. */
  async getConnectorResult(agent: string, runId: string): Promise<ConnectorResultRead> {
    if (!this.token) throw new Error("Not authenticated.");
    const timeoutMs = resultReadTimeoutMs();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let response: Response;
    try {
      response = await turnFetch(
        `${this.baseUrl}/api/agents/${encodeURIComponent(agent)}/connector/result?run_id=${encodeURIComponent(runId)}`,
        { method: "GET", headers: { Authorization: `Bearer ${this.token}` }, signal: controller.signal },
      );
    } catch (err) {
      if (err instanceof Error && err.name === "AbortError") {
        throw new Error(`Trinity did not respond within ${timeoutMs}ms.`);
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
    return readConnectorResult(response, agent);
  }

  /** Read a run's result as the verified email that started it. */
  async getInlineConnectorResult(email: string, agent: string, runId: string): Promise<ConnectorResultRead> {
    const response = await this.internalFetch(
      "/api/internal/mcp-auth/result",
      { email, agent, run_id: runId },
      resultReadTimeoutMs()
    );
    return readConnectorResult(response, agent);
  }

  // ============================================================================
  // Agent Monitoring (MON-001)
  // ============================================================================

  /**
   * Get fleet-wide health status
   */
  async getFleetHealth(): Promise<{
    // #4893: the saved monitoring setting; the notice is set only while it is off.
    enabled: boolean;
    monitoring_notice?: string | null;
    last_check_at: string | null;
    // #3950: a stored reading older than this reads `unknown`.
    stale_after_seconds?: number | null;
    summary: {
      total_agents: number;
      healthy: number;
      degraded: number;
      unhealthy: number;
      critical: number;
      unknown: number;
    };
    agents: Array<{
      name: string;
      status: string;
      docker_status?: string;
      network_reachable?: boolean;
      runtime_available?: boolean;
      last_check_at?: string;
      issues: string[];
      reading_note?: string | null; // #4893: not an issue
      // trinity-enterprise#707: null when the agent has no git binding.
      sync?: FleetAgentSync | null;
    }>;
    sync_summary?: FleetSyncSummary | null;
  }> {
    return this.request("GET", "/api/monitoring/status");
  }

  /**
   * Fleet git sync audit (#390, trinity-enterprise#707): per-agent sync state,
   * the divergence columns and the policy's verdict. The backend scopes the
   * rows to the caller's accessible agents (admins: all).
   */
  async getFleetSyncAudit(): Promise<{
    agents: Array<Record<string, unknown>>;
    summary: Record<string, number>;
  }> {
    return this.request("GET", "/api/fleet/sync-audit");
  }

  /**
   * Get detailed health information for a specific agent
   */
  async getAgentHealth(agentName: string): Promise<{
    agent_name: string;
    aggregate_status: string;
    last_check_at: string | null;
    stale_after_seconds?: number | null; // #3950
    monitoring_enabled?: boolean | null; // #4893
    monitoring_notice?: string | null; // #4893
    reading_note?: string | null; // #4893: not an issue
    docker?: {
      agent_name: string;
      container_status: string;
      cpu_percent?: number;
      memory_percent?: number;
      memory_mb?: number;
      restart_count: number;
      oom_killed: boolean;
      checked_at: string;
    };
    network?: {
      agent_name: string;
      reachable: boolean;
      latency_ms?: number;
      error?: string;
      checked_at: string;
    };
    business?: {
      agent_name: string;
      status: string;
      runtime_available?: boolean;
      claude_available?: boolean;
      context_percent?: number;
      active_execution_count: number;
      stuck_execution_count: number;
      recent_error_rate: number;
      checked_at: string;
    };
    issues: string[];
    recent_alerts: unknown[];
    uptime_percent_24h?: number;
    avg_latency_24h_ms?: number;
    checks_24h?: number | null; // #4893: checks behind uptime_percent_24h
    latency_samples_24h?: number | null; // #4893: checks behind avg_latency_24h_ms
    // ent#479: informational declared-metric freshness. `null` means the store
    // could not be read, NOT that the agent declared nothing.
    metrics?: {
      declared: number;
      with_points: number;
      stale: string[];
      no_cadence: string[];
      no_points: string[];
      retired_with_points: string[];
      last_point_at: string | null;
      rule: string;
    } | null;
  }> {
    return this.request(
      "GET",
      `/api/monitoring/agents/${encodeURIComponent(agentName)}`
    );
  }

  /**
   * Trigger an immediate health check for an agent the caller can access
   */
  async triggerAgentHealthCheck(agentName: string): Promise<{
    agent_name: string;
    aggregate_status: string;
    last_check_at: string | null;
    issues: string[];
    monitoring_enabled?: boolean | null; // #4893
    monitoring_notice?: string | null; // #4893
  }> {
    return this.request(
      "POST",
      `/api/monitoring/agents/${encodeURIComponent(agentName)}/check`
    );
  }

  // ============================================================================
  // Subscription Management (SUB-001)
  // ============================================================================

  /**
   * Register a new subscription token
   * Admin-only. Stores encrypted long-lived token from `claude setup-token`.
   */
  async registerSubscription(
    name: string,
    token: string,
    subscriptionType?: string,
    rateLimitTier?: string
  ): Promise<{
    id: string;
    name: string;
    subscription_type?: string;
    owner_email?: string;
    created_at: string;
  }> {
    return this.request(
      "POST",
      "/api/subscriptions",
      {
        name,
        token,
        subscription_type: subscriptionType,
        rate_limit_tier: rateLimitTier,
      }
    );
  }

  /**
   * List all subscriptions with agent assignments
   */
  async listSubscriptions(): Promise<Array<{
    id: string;
    name: string;
    subscription_type?: string;
    owner_email?: string;
    agent_count: number;
    agents: string[];
  }>> {
    return this.request("GET", "/api/subscriptions");
  }

  /**
   * Get details for a specific subscription
   */
  async getSubscription(subscriptionId: string): Promise<{
    id: string;
    name: string;
    subscription_type?: string;
    owner_email?: string;
    agent_count: number;
    agents: string[];
  }> {
    return this.request(
      "GET",
      `/api/subscriptions/${encodeURIComponent(subscriptionId)}`
    );
  }

  /**
   * Delete a subscription
   */
  async deleteSubscription(subscriptionId: string): Promise<{
    success: boolean;
    message: string;
    agents_cleared: string[];
  }> {
    return this.request(
      "DELETE",
      `/api/subscriptions/${encodeURIComponent(subscriptionId)}`
    );
  }

  /**
   * Assign a subscription to an agent
   */
  async assignSubscription(
    agentName: string,
    subscriptionName: string
  ): Promise<{
    success: boolean;
    message: string;
    agent_name: string;
    subscription_name: string;
    injection_result?: { status: string };
  }> {
    return this.request(
      "PUT",
      `/api/subscriptions/agents/${encodeURIComponent(agentName)}?subscription_name=${encodeURIComponent(subscriptionName)}`
    );
  }

  /**
   * Clear subscription assignment from an agent
   */
  async clearAgentSubscription(agentName: string): Promise<{
    success: boolean;
    message: string;
    agent_name: string;
    previous_subscription?: string;
  }> {
    return this.request(
      "DELETE",
      `/api/subscriptions/agents/${encodeURIComponent(agentName)}`
    );
  }

  /**
   * Get authentication status for an agent
   */
  async getAgentAuth(agentName: string): Promise<{
    agent_name: string;
    auth_mode: "subscription" | "managed" | "api_key" | "not_configured";
    subscription_name?: string;
    subscription_id?: string;
    has_api_key: boolean;
  }> {
    return this.request(
      "GET",
      `/api/subscriptions/agents/${encodeURIComponent(agentName)}/auth`
    );
  }

  // ============================================================================
  // Nevermined Payment Integration (NVM-001)
  // ============================================================================

  /**
   * Configure Nevermined payments for an agent
   */
  async configureNevermined(
    agentName: string,
    config: {
      nvm_api_key: string;
      nvm_environment: string;
      nvm_agent_id: string;
      nvm_plan_id: string;
      credits_per_request?: number;
    }
  ): Promise<{
    id: string;
    agent_name: string;
    nvm_environment: string;
    nvm_agent_id: string;
    nvm_plan_id: string;
    credits_per_request: number;
    enabled: boolean;
  }> {
    return this.request(
      "POST",
      `/api/nevermined/agents/${encodeURIComponent(agentName)}/config`,
      config
    );
  }

  /**
   * Get Nevermined config for an agent (no decrypted key)
   */
  async getNeverminedConfig(agentName: string): Promise<{
    id: string;
    agent_name: string;
    nvm_environment: string;
    nvm_agent_id: string;
    nvm_plan_id: string;
    credits_per_request: number;
    enabled: boolean;
  }> {
    return this.request(
      "GET",
      `/api/nevermined/agents/${encodeURIComponent(agentName)}/config`
    );
  }

  /**
   * Enable or disable Nevermined payments for an agent
   */
  async toggleNevermined(
    agentName: string,
    enabled: boolean
  ): Promise<{ detail: string; enabled: boolean }> {
    return this.request(
      "PUT",
      `/api/nevermined/agents/${encodeURIComponent(agentName)}/config/toggle?enabled=${enabled}`
    );
  }

  /**
   * Get payment history for an agent
   */
  async getNeverminedPayments(
    agentName: string,
    limit: number = 50
  ): Promise<Array<{
    id: string;
    agent_name: string;
    execution_id?: string;
    action: string;
    subscriber_address?: string;
    credits_amount?: number;
    tx_hash?: string;
    remaining_balance?: number;
    success: boolean;
    error?: string;
    created_at: string;
  }>> {
    return this.request(
      "GET",
      `/api/nevermined/agents/${encodeURIComponent(agentName)}/payments?limit=${limit}`
    );
  }

  /**
   * What an agent can still spend from its Nevermined card mandate (ent#966).
   * Live from Nevermined; the body is returned as the backend sends it.
   */
  async getAgentSpending(agentName: string): Promise<Record<string, unknown>> {
    return this.request(
      "GET",
      `/api/nevermined/agents/${encodeURIComponent(agentName)}/delegation`
    );
  }

  /**
   * Revoke an agent's Nevermined card mandate (ent#966). Owner or admin,
   * human keys only — the backend refuses agent keys with 403.
   */
  async revokeAgentDelegation(agentName: string): Promise<{
    revoked: boolean;
    delegation_id: string;
    env_removed: boolean;
    env_note: string | null;
  }> {
    return this.request(
      "DELETE",
      `/api/nevermined/agents/${encodeURIComponent(agentName)}/delegation`
    );
  }

  // ============================================================================
  // Channel Groups (Issue #349 - Proactive Messaging)
  // ============================================================================

  /**
   * List Telegram groups for an agent
   */
  async listTelegramGroups(agentName: string): Promise<Array<{
    id: number;
    binding_id: number;
    chat_id: string;
    chat_title: string | null;
    chat_type: string;
    trigger_mode: string;
    welcome_enabled: boolean;
    welcome_text: string | null;
    is_active: boolean;
    created_at: string;
    updated_at: string;
    // ent#600: group conversation context (TelegramGroupConfigResponse)
    context_enabled: boolean;
    context_status: "all_messages" | "tagged_only" | "unconfirmed" | "off";
    context_hint: string | null;
    last_untagged_seen_at: string | null;
  }>> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/telegram/groups`
    );
  }

  /**
   * Send a proactive message to a Telegram group
   */
  async sendTelegramGroupMessage(
    agentName: string,
    chatId: string,
    message: string,
    intent?: GroupIntentFields
  ): Promise<{
    ok: boolean;
    message_id?: number;
    chat_id: string;
    group_title?: string;
  } & IntentResult> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/telegram/groups/${encodeURIComponent(chatId)}/messages`,
      { message, ...definedOnly(intent) }
    );
  }

  /**
   * List the Slack channels an agent is bound to (#350)
   */
  async listSlackChannels(agentName: string): Promise<{
    channels: Array<{
      channel_type: string;
      channel_id: string;
      channel_name: string | null;
      team_id: string;
      workspace_name: string | null;
      is_dm_default: boolean;
    }>;
    count: number;
  }> {
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/slack/channels`
    );
  }

  /**
   * Send a proactive message to a Slack channel (#350)
   */
  async sendSlackChannelMessage(
    agentName: string,
    channelId: string,
    message: string,
    threadTs?: string,
    intent?: GroupIntentFields
  ): Promise<{
    sent: boolean;
    channel_type: string;
    channel_id: string;
    channel_name?: string | null;
    thread_ts?: string | null;
  } & IntentResult> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/slack/channels/${encodeURIComponent(channelId)}/messages`,
      { ...(threadTs ? { message, thread_ts: threadTs } : { message }), ...definedOnly(intent) }
    );
  }

  // ============================================================================
  // Sequential Agent Loops (#740)
  // ============================================================================

  async startAgentLoop(
    agentName: string,
    data: {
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
    }
  ): Promise<{
    loop_id: string;
    status: string;
    agent_name: string;
    max_runs: number;
    on_failure?: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/loops`,
      data
    );
  }

  async getLoopStatus(loopId: string): Promise<LoopStatus> {
    return this.request<LoopStatus>(
      "GET",
      `/api/loops/${encodeURIComponent(loopId)}`
    );
  }

  async stopAgentLoop(
    loopId: string
  ): Promise<{ loop_id: string; status: string }> {
    return this.request(
      "POST",
      `/api/loops/${encodeURIComponent(loopId)}/stop`
    );
  }

  // ============================================================================
  // Agent Self-Reminders (#1296)
  // ============================================================================

  async setReminder(
    agentName: string,
    data: {
      message: string;
      delay_seconds?: number;
      fire_at?: string;
      model?: string;
      timeout_seconds?: number;
      allowed_tools?: string[];
    }
  ): Promise<{
    id: string;
    agent_name: string;
    message: string;
    fire_at: string;
    status: string;
    created_at: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/reminders`,
      data
    );
  }

  async listReminders(agentName: string, status?: string): Promise<unknown> {
    const query = status
      ? `?status=${encodeURIComponent(status)}`
      : "";
    return this.request(
      "GET",
      `/api/agents/${encodeURIComponent(agentName)}/reminders${query}`
    );
  }

  async cancelReminder(
    agentName: string,
    reminderId: string
  ): Promise<{ id: string; status: string }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(agentName)}/reminders/${encodeURIComponent(reminderId)}/cancel`
    );
  }

  /**
   * Export an agent's runtime data (`/home/developer/data`) inline as a
   * base64 tar (#1169). Only succeeds for small datasets — large data must
   * use the streaming download endpoint (413 otherwise). The tar embeds a
   * self-describing manifest.json.
   * @param name - Agent name
   */
  async exportAgentData(name: string): Promise<{
    agent_name: string;
    size_bytes: number;
    format: string;
    filename: string;
    tar_base64: string;
  }> {
    return this.request(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/data/export?format=base64`
    );
  }

  /**
   * Restore a base64 tar into an agent's `data/` directory (#1169). The
   * backend delegates to the agent-server restore primitive, which enforces
   * the `data/**` allowlist and rejects path traversal. Uploaded as multipart
   * (the binary doesn't fit the JSON request path).
   * @param name - Agent name
   * @param tarBase64 - base64-encoded tar, typically from exportAgentData
   */
  async importAgentData(
    name: string,
    tarBase64: string
  ): Promise<{
    agent_name: string;
    restored: string[];
    skipped: string[];
    bytes_received: number;
  }> {
    if (!this.token) {
      throw new Error(
        "Not authenticated. Call authenticate() first or setToken()."
      );
    }
    const buf = Buffer.from(tarBase64, "base64");
    const form = new FormData();
    form.append(
      "tarball",
      new Blob([buf], { type: "application/x-tar" }),
      "data.tar"
    );
    const response = await turnFetch(
      `${this.baseUrl}/api/agents/${encodeURIComponent(name)}/data/import`,
      {
        method: "POST",
        headers: { Authorization: `Bearer ${this.token}` },
        body: form,
      }
    );
    if (!response.ok) {
      const error = await response.text();
      throw new Error(`API error (${response.status}): ${error}`);
    }
    return response.json() as Promise<{
      agent_name: string;
      restored: string[];
      skipped: string[];
      bytes_received: number;
    }>;
  }

  // ============================================================================
  // Git Sync (#905) — direct, deterministic (non-LLM) git operations
  // ============================================================================

  /** Live git status for an agent (branch, remote, changes, sync_status). */
  async getGitStatus(name: string, requestId?: string): Promise<unknown> {
    return this.request<unknown>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/git/status`,
      undefined,
      false,
      requestId,
    );
  }

  /** Stage, commit, and push agent changes to the working branch. */
  async gitSync(
    name: string,
    body: { message?: string; paths?: string[]; strategy?: string },
    requestId?: string,
  ): Promise<unknown> {
    return this.request<unknown>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/git/sync`,
      body,
      false,
      requestId,
    );
  }

  /** Recent commit history for an agent. */
  async getGitLog(name: string, limit: number, requestId?: string): Promise<unknown> {
    return this.request<unknown>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/git/log?limit=${encodeURIComponent(String(limit))}`,
      undefined,
      false,
      requestId,
    );
  }

  /** Pull latest changes from GitHub with the given conflict strategy. */
  async gitPull(name: string, strategy: string, requestId?: string): Promise<unknown> {
    return this.request<unknown>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/git/pull`,
      { strategy },
      false,
      requestId,
    );
  }

  /** Persisted git sync-state row (#389) for an agent. */
  async getGitSyncState(name: string, requestId?: string): Promise<unknown> {
    return this.request<unknown>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/git/sync-state`,
      undefined,
      false,
      requestId,
    );
  }

  /** Destructive recovery: adopt origin/main, preserving instance state (#384). */
  async resetToMainPreserveState(name: string, requestId?: string): Promise<unknown> {
    return this.request<unknown>(
      "POST",
      `/api/agents/${encodeURIComponent(name)}/git/reset-to-main-preserve-state`,
      undefined,
      false,
      requestId,
    );
  }

  // ==========================================================================
  // A2A control plane (trinity-enterprise#160, abilityai/trinity-enterprise#761)
  // The INBOUND management endpoints (config/exposure/allow-list) proxy the
  // ENTITLEMENT-GATED enterprise router (`/api/enterprise/a2a/*`) — a 403 in an
  // unentitled build, a 404 in an OSS-only build. The served card is the OSS
  // #737 endpoint.
  //
  // The three OUTBOUND endpoint methods below are different: by ruling, outbound
  // control is available in every edition, so they address the OSS settings
  // routes over the platform-wide endpoint store (#736) — the same store the
  // runtime outbound call resolves against. No entitlement is involved on any
  // build, so a failure there is never "not licensed".
  // ==========================================================================

  /** Full A2A control state for one agent (exposure, card URL, allow-list, endpoints). */
  async getA2AConfig(name: string): Promise<unknown> {
    return this.request<unknown>(
      "GET",
      `/api/enterprise/a2a/${encodeURIComponent(name)}/config`,
    );
  }

  /** Toggle whether the agent is exposed over A2A. */
  async setA2AExposure(name: string, enabled: boolean): Promise<unknown> {
    return this.request<unknown>(
      "PUT",
      `/api/enterprise/a2a/${encodeURIComponent(name)}/exposure`,
      { enabled },
    );
  }

  /** The served A2A Agent Card JSON (OSS #737 endpoint). */
  async getA2ACard(name: string): Promise<unknown> {
    return this.request<unknown>(
      "GET",
      `/api/agents/${encodeURIComponent(name)}/a2a/agent-card`,
    );
  }

  /** Add and/or remove inbound identities on the agent's A2A allow-list. */
  async updateA2AInboundAllowlist(
    name: string,
    body: { add?: string[]; remove?: string[] },
  ): Promise<unknown> {
    return this.request<unknown>(
      "POST",
      `/api/enterprise/a2a/${encodeURIComponent(name)}/inbound-allowlist`,
      body,
    );
  }

  /**
   * Register (or update by name) an outbound external A2A endpoint (#736 store).
   *
   * Takes no agent name: the store is platform-scope, so there is nothing to
   * scope the write to. The route is admin and human-only — deciding where a
   * credentialed server-side request may go is a grant, not a use (Invariant
   * #8). `credentials` is write-only; `clear_credentials` removes a stored one.
   * `credential_kind` labels it — omitted, the store infers it from the value.
   */
  async registerA2AEndpoint(
    body: {
      name: string;
      url: string;
      credentials?: string;
      clear_credentials?: boolean;
      /** `payment_token` makes the credential ride as x402 payment (#3185). */
      credential_kind?: "api_key" | "payment_token";
      auth_scheme?: "bearer" | "aauth"; // ent#862
    },
  ): Promise<{ endpoint?: unknown; enabled?: boolean; hint?: string }> {
    return this.request<{ endpoint?: unknown; enabled?: boolean; hint?: string }>(
      "PUT",
      `/api/settings/a2a-endpoints`,
      body,
    );
  }

  /**
   * The registered outbound endpoints plus the outbound kill-switch state
   * (credentials never returned — each row reports `has_credentials` only).
   */
  async listA2AEndpoints(): Promise<{ endpoints?: unknown[]; enabled?: boolean }> {
    return this.request<{ endpoints?: unknown[]; enabled?: boolean }>(
      "GET",
      `/api/settings/a2a-endpoints`,
    );
  }

  /** Remove one outbound endpoint by id or name (first match wins). */
  async removeA2AEndpoint(ref: string): Promise<{ removed?: string }> {
    return this.request<{ removed?: string }>(
      "DELETE",
      `/api/settings/a2a-endpoints/${encodeURIComponent(ref)}`,
    );
  }
  // a2a_exposed is surfaced natively on GET /api/agents (ent#157), so list_agents
  // / get_agent carry it without a separate fetch — no client merge needed.

  // ==========================================================================
  // A2A runtime — OUTBOUND calls (abilityai/trinity#736)
  //
  // Distinct from the ent#160 control plane above in two ways that matter:
  //  - these hit OSS routes on /api/agents, NOT the entitlement-gated
  //    /api/enterprise/a2a/*. The epic's ruling is "Outbound = OSS", so a
  //    404 here means the kill switch is off or the build predates the
  //    feature — never "not licensed".
  //  - they carry their own AbortController. `request()` uses a bare `fetch`
  //    with no signal, and nginx is `proxy_read_timeout 86400`, so without one
  //    the MCP client's own 30-60s gateway timeout fires first: the agent sees
  //    `fetch failed` while the credentialed outbound call completes anyway.
  //    The side effect happened and, because `task_id` only comes back on
  //    success, the agent would hold no handle to poll. Aborting on OUR side
  //    first lets us return a structured receipt instead (the #914 shape).
  // ==========================================================================

  /** Bound below the MCP client's gateway abort so WE give up first (see above). */
  private a2aTimeoutMs(): number {
    // `||` not `??`: a set-but-empty env var must coalesce to the default.
    // `Number('')` is 0, which would abort every call instantly (the #1076 class).
    return Number(process.env.MCP_A2A_TIMEOUT_MS || 40000);
  }

  private async a2aFetch(path: string, body: unknown): Promise<unknown> {
    if (!this.token) {
      throw new Error("Not authenticated. Call authenticate() first or setToken().");
    }
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), this.a2aTimeoutMs());
    try {
      const response = await turnFetch(`${this.baseUrl}${path}`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${this.token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      if (!response.ok) {
        throw new ApiError(response.status, await response.text(), response.headers);
      }
      return await response.json();
    } finally {
      clearTimeout(timeoutId);
    }
  }

  /** Task an external A2A agent through a PRE-REGISTERED endpoint (#736). */
  async callA2AAgent(
    name: string,
    body: {
      endpoint: string;
      message: string;
      dedup_label: string;
      context_id?: string;
      task_id?: string;
      execution_id?: string;
    },
  ): Promise<unknown> {
    return this.a2aFetch(`/api/agents/${encodeURIComponent(name)}/a2a/call`, body);
  }

  /** Poll a remote A2A task by id on the same registered endpoint (#736). */
  async getA2ATask(
    name: string,
    body: { endpoint: string; task_id: string },
  ): Promise<unknown> {
    return this.a2aFetch(`/api/agents/${encodeURIComponent(name)}/a2a/task`, body);
  }

  /**
   * Obtain (or resume obtaining) a person token for a resource as `name`
   * (trinity-enterprise#878). Own-key only on the backend; the response never
   * carries the token. Same bounded fetch as the A2A hop: the backend waits on
   * the person server for up to `wait` + 8 s.
   */
  async requestPersonToken(
    name: string,
    body: {
      resource: string;
      pending_handle?: string;
      wait?: number;
      execution_id?: string;
      trigger_source?: "mcp" | "api" | "script";
    },
  ): Promise<unknown> {
    return this.a2aFetch(`/api/agents/${encodeURIComponent(name)}/aauth/person-token`, body);
  }

  /**
   * Call an allow-listed AAuth resource as `name`, or resume a pending call by
   * its handle (trinity-enterprise#879). Own-key only on the backend; the
   * response never carries a token. Same bounded fetch as the A2A hop: the
   * backend's own budget is 25 s, under the 40 s gateway deadline.
   */
  async callAAuthResource(name: string, body: Record<string, unknown>): Promise<unknown> {
    return this.a2aFetch(`/api/agents/${encodeURIComponent(name)}/aauth/resource-call`, body);
  }

  // --- Credential vault (trinity-enterprise#279) ----------------------------
  // Agent-facing discovery + fetch. Both are agent-scoped-key-only on the
  // backend; `request()` throws a typed `ApiError` on any non-2xx so the tool
  // can branch on the status + detail shape.

  /** List the credentials granted to the calling key's agent (never values). */
  async getAvailableCredentials(): Promise<
    Array<{ name: string; description?: string | null; kind: string }>
  > {
    return this.request("GET", "/api/enterprise/credential-vault/available");
  }

  /** Fetch a granted credential's plaintext value by name (#279). */
  async fetchCredential(body: {
    name: string;
    execution_id?: string;
  }): Promise<{ name: string; kind: string; value: string }> {
    return this.request("POST", "/api/enterprise/credential-vault/fetch", body);
  }

  // --- Workspace Projects (trinity-enterprise#661) ---------------------------
  // Agent-key routes: only projects the calling agent is ACTIVE on, and only in
  // a turn whose audience is internal. `turn` is the platform-supplied
  // X-Trinity-Execution-Id of THIS request (#2392) — the backend decides the
  // audience from that row, so it is forwarded, never chosen by the tool.

  private projectRequest<T>(method: string, path: string, turn?: string, body?: unknown): Promise<T> {
    return this.request<T>(method, path, body, false, undefined, turn ? { "X-Trinity-Execution-Id": turn } : undefined);
  }

  private projectPath(projectId: string, tail = ""): string {
    return `/api/enterprise/projects/agent/projects/${encodeURIComponent(projectId)}${tail}`;
  }

  /** List the projects the calling key's agent works on. */
  async listMyProjects(turn?: string): Promise<Array<Record<string, unknown>>> {
    const res = await this.projectRequest<{ projects: Array<Record<string, unknown>> }>(
      "GET", "/api/enterprise/projects/agent/projects", turn);
    return res.projects;
  }

  /** Read one project the calling key's agent works on (uniform 404 otherwise). */
  async getMyProject(projectId: string, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("GET", this.projectPath(projectId), turn);
  }

  async listProjectTasks(projectId: string, status = "open", turn?: string, view?: string,
                         milestone?: string): Promise<Array<Record<string, unknown>>> {
    const viewQuery = view ? `&view=${encodeURIComponent(view)}` : "";
    // trinity-enterprise#1233: one milestone's tasks (`none`: under no milestone); sent only when set.
    const milestoneQuery = milestone ? `&milestone=${encodeURIComponent(milestone)}` : "";
    const res = await this.projectRequest<{ tasks: Array<Record<string, unknown>> }>(
      "GET", this.projectPath(projectId, `/tasks?status=${encodeURIComponent(status)}${viewQuery}${milestoneQuery}`), turn);
    return res.tasks;
  }

  async createProjectTask(projectId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, "/tasks"), turn, body);
  }

  async updateProjectTask(projectId: string, taskId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("PATCH", this.projectPath(projectId, `/tasks/${encodeURIComponent(taskId)}`), turn, body);
  }

  async addProjectTaskNote(projectId: string, taskId: string, body: string, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, `/tasks/${encodeURIComponent(taskId)}/log`), turn, { body });
  }

  async getProjectLog(projectId: string, limit = 50, turn?: string): Promise<Array<Record<string, unknown>>> {
    const res = await this.projectRequest<{ entries: Array<Record<string, unknown>> }>(
      "GET", this.projectPath(projectId, `/log?limit=${limit}`), turn);
    return res.entries;
  }

  /** trinity-enterprise#1193: one budget-sized part of a brief marked for agents. */
  async readProjectContext(projectId: string, itemId: string, offset = 0, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("GET",
      this.projectPath(projectId, `/context/${encodeURIComponent(itemId)}?offset=${offset}`), turn);
  }

  // trinity-enterprise#1237: the platform's file spaces (`<kind>:<id>`), agent door.
  private spaceFilesPath(space: string, name?: string): string {
    const base = `/api/enterprise/files/agent/spaces/${encodeURIComponent(space)}/files`;
    return name === undefined ? base : `${base}/${encodeURIComponent(name)}`;
  }

  async listPlatformFiles(space: string, cursor?: string, turn?: string): Promise<Record<string, unknown>> {
    const q = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
    return this.projectRequest("GET", this.spaceFilesPath(space) + q, turn);
  }

  async readPlatformFile(space: string, name: string, offset = 0, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("GET", `${this.spaceFilesPath(space, name)}?offset=${offset}`, turn);
  }

  async writePlatformFile(space: string, name: string, content: string, ifRevision?: number, turn?: string): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { content };
    if (ifRevision !== undefined) body.if_revision = ifRevision;
    return this.projectRequest("PUT", this.spaceFilesPath(space, name), turn, body);
  }

  async removePlatformFile(space: string, name: string, ifRevision: number, turn?: string): Promise<void> {
    await this.projectRequest("DELETE", `${this.spaceFilesPath(space, name)}?if_revision=${ifRevision}`, turn);
  }

  async addProjectLogEntry(projectId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, "/log"), turn, body);
  }

  async linkToProject(projectId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, "/items"), turn, body);
  }

  // v3: the steward's digest and health.
  async getStewardDigest(turn?: string): Promise<Array<Record<string, unknown>>> {
    const res = await this.projectRequest<{ projects: Array<Record<string, unknown>> }>(
      "GET", "/api/enterprise/projects/agent/stewarding", turn);
    return res.projects;
  }

  async setProjectHealth(projectId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, "/health"), turn, body);
  }

  /**
   * trinity-enterprise#1105: a project's runs, newest first. Only the filters
   * that are set go on the query string; the cursor is opaque and passed back as-is.
   */
  async listProjectExecutions(
    projectId: string,
    filters: Record<string, string | number | undefined> = {},
    turn?: string,
  ): Promise<Record<string, unknown>> {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(filters)) {
      if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
    }
    const tail = qs.toString() ? `/executions?${qs.toString()}` : "/executions";
    return this.projectRequest("GET", this.projectPath(projectId, tail), turn);
  }

  /**
   * trinity-enterprise#1235: the steward starts a task's run on a named agent.
   * `idempotencyKey` is derived by the tool from its arguments (Invariant #18).
   */
  async startProjectTask(projectId: string, taskId: string, agent: string, turn?: string,
                         idempotencyKey?: string): Promise<Record<string, unknown>> {
    const headers: Record<string, string> = {};
    if (turn) headers["X-Trinity-Execution-Id"] = turn;
    if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
    return this.request("POST", this.projectPath(projectId, `/tasks/${encodeURIComponent(taskId)}/runs`),
      { agent }, false, undefined, headers);
  }

  /** trinity-enterprise#588: create a project on the agent's OWNER's behalf (projects.manage). */
  async createProjectAsAgent(body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", "/api/enterprise/projects/agent/projects", turn, body);
  }

  /** trinity-enterprise#588: import one of the agent's OWN folder projects (projects.manage). */
  async importProjectAsAgent(path: string, turn?: string): Promise<Record<string, unknown>> {
    // No steward: another agent as steward needs an approval (propose_project_changes, #1194 ruling).
    return this.projectRequest("POST", "/api/enterprise/projects/agent/projects/import", turn, { path });
  }

  /** trinity-enterprise#980: the steward proposes people and owners; the creator approves once. */
  async proposeProjectChanges(projectId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, "/proposals"), turn, body);
  }

  /** trinity-enterprise#1234: the steward's kickoff plan, for a person to approve once. */
  async proposeProjectPlan(projectId: string, body: Record<string, unknown>, turn?: string): Promise<Record<string, unknown>> {
    return this.projectRequest("POST", this.projectPath(projectId, "/plan-proposals"), turn, body);
  }

  // --- Role assignments (trinity-enterprise#500) ----------------------------

  /**
   * Read the role assignments recorded for one agent — who its primary human
   * is and which stakeholders fill which role.
   *
   * The response SHAPE depends on the caller: an agent reading its own roster
   * or an owner/admin gets the full list, any other permitted human gets their
   * own row plus the primary. An agent calling for a DIFFERENT agent gets the
   * same uniform 404 as a non-existent one — the backend self-scopes agent
   * principals, because an agent-scoped key resolves to its owner carrying the
   * owner's role and would otherwise read the whole fleet on an admin-owned
   * install.
   */
  async getAgentAssignments(name: string): Promise<unknown> {
    return this.request(
      "GET",
      `/api/enterprise/assignments/agents/${encodeURIComponent(name)}`,
    );
  }
}
