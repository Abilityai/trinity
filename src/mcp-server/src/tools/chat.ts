/**
 * Chat & Communication Tools
 *
 * MCP tools for interacting with Trinity agents: chat, get history, get logs
 * Includes access control for agent-to-agent collaboration.
 */

import { z } from "zod";
import { createHash } from "crypto";
import { TrinityClient, isDepthRefusal, isGateResult, isRateLimitedRun, type DepthRefusal, type GateResult } from "../client.js";
import { toolFailed, toolUnsure, type ToolCallContext } from "../audit.js";
import { MANUAL_EXECUTION_ID, isWellFormedExecutionId, resolveExecutionId } from "./execution_id.js";
import type { McpAuthContext, AgentAccessCheckResult } from "../types.js";
import { accessDenied, checkAgentEdge, resolveClient, uniformDenial } from "../access.js";
import { DELEGATION_CONTRACT, DELEGATION_RULE, readNotResend } from "../delegation_contract.js";

/**
 * RELIABILITY-006 (#525): derive a deterministic Idempotency-Key for an MCP
 * tool call. A transport-level retry of the same call (same caller, agent,
 * mode, model, message) resolves to the same key, so the backend short-circuits
 * the duplicate instead of dispatching a second execution. Byte-identical
 * requests within the 24h TTL dedupe — standard idempotency semantics.
 */
export function deriveMcpIdempotencyKey(parts: (string | undefined)[]): string {
  const h = createHash("sha256");
  h.update(parts.map((p) => p ?? "").join(" "));
  return `mcp:${h.digest("hex")}`;
}

/**
 * Check if caller has access to target agent
 *
 * Access rules for System-scoped keys (Phase 11.1):
 * - ALWAYS allowed - system agent bypasses all permission checks
 *
 * Access rules for User-scoped keys:
 * - Same owner: Always allowed
 * - Shared agent: Allowed
 * - Admin: Always allowed (bypass)
 * - Otherwise: Denied
 *
 * Access rules for Agent-scoped keys (Phase 9.10):
 * - Self: Always allowed
 * - Target in permitted list: Allowed
 * - Otherwise: Denied (even if same owner)
 */
async function checkAgentAccess(
  client: TrinityClient,
  authContext: McpAuthContext | undefined,
  targetAgentName: string
): Promise<AgentAccessCheckResult> {
  // If no auth context, allow (auth may be disabled)
  if (!authContext) {
    return { allowed: true };
  }

  // System and agent scopes: the canonical edge gate (ent#628, ../access.ts) —
  // one implementation of P-02 shared with every tool the registration wrapper
  // gates, so the reason a caller reads is the same on every tool.
  if (authContext.scope === "system" || authContext.scope === "agent") {
    return checkAgentEdge(client, authContext, targetAgentName);
  }

  // #2323: an allowlist, not a fallthrough. Only a user key gets the ownership /
  // sharing rule below; a scope this code has not heard of is least-privileged.
  if (authContext.scope !== "user") {
    return uniformDenial(targetAgentName);
  }

  // User-scoped keys: use existing ownership/sharing rules
  const callerOwner = authContext.userId;

  // #186: a non-existent agent and an existing-but-inaccessible one MUST return
  // a byte-identical reason, and we MUST NOT disclose the owner's username — a
  // user-scoped caller could otherwise enumerate agents and learn who owns them.
  const uniformDenied = {
    allowed: false as const,
    reason: `Agent '${targetAgentName}' not found or not accessible`,
  };

  // Get target agent info
  const targetAgent = await client.getAgentAccessInfo(targetAgentName);
  if (!targetAgent) {
    return uniformDenied;
  }

  // Check access rules
  // 1. Same owner - allowed
  if (callerOwner === targetAgent.owner) {
    return { allowed: true };
  }

  // 2. Shared agent - allowed
  if (targetAgent.is_shared) {
    return { allowed: true };
  }

  // 3. Admin bypass — check the role, not the username (#4654: a renamed admin
  //    would lose access; a user named "admin" without the role would gain it)
  if (authContext.userRole === "admin") {
    return { allowed: true };
  }

  // Otherwise - denied (uniform reason, no owner disclosure)
  return uniformDenied;
}

// resolveClient lives in ../access.ts (ent#628) — one implementation shared by
// every tool module and by the registration-time gate in server.ts.

/**
 * Parameters for a single chat_with_agent-style call (agent name bound
 * separately). Mirrors the chat_with_agent schema minus `agent_name`.
 */
export interface RunAgentChatParams {
  message: string;
  parallel?: boolean;
  model?: string;
  allowed_tools?: string[];
  system_prompt?: string;
  timeout_seconds?: number;
  async?: boolean;
  inject_result?: boolean;
  chat_session_id?: string;
  /** ent#224/#3232: the model-typed execution_id. A non-empty value other than
   *  `manual` opts a call into report-back (sync parallel needs it; async
   *  dispatches default to the platform turn without it); `manual` opts out.
   *  Which id goes out is `resolveReportBack`'s call — the header turn wins. */
  execution_id?: string;
  /** ent#1105: the project to attribute the run to; forwarded only when set. */
  project_id?: string;
  /** #4538: `false` declines the turn started on the caller when the run ends.
   *  Only `false` is forwarded; `true` and absent are the default. */
  wake?: boolean;
}

/**
 * #4538: the `wake` parameter's text, shared by `chat_with_agent` and every
 * dedicated `chat_with_<agent>` tool. It is taught here and not in the tool
 * description or the delegation contract: parameter descriptions are not cut
 * at Claude Code's 2,048-character cap, and the contract's `none` line ("set a
 * reminder") is for a caller that will not read the result in this turn.
 */
export const WAKE_PARAM_DESCRIPTION =
  "Set `false` when you will read the answer in this turn (a sync call, or an async call you poll " +
  "before you end the turn). No turn is started on you when the run ends, and the receipt says " +
  '`wake: "none"`, `wake_reason: "caller_declined"`; read the result with `get_execution_result` ' +
  "and set no reminder for it. A sync call that answers inline never wakes you. Omit it to keep the default.";

/**
 * #2806: the tool result for a chain-depth refusal — the backend's refusal
 * verbatim (`retryable: false` and its "do not retry" message), logged so the
 * refusal is visible in the MCP server's own output.
 */
function depthRefusalResult(refusal: DepthRefusal, context: ToolCallContext | undefined): string {
  console.log(
    `[Chain Depth #2806] refused -> ${refusal.agent} (depth ${refusal.depth} > ${refusal.max_depth})`,
  );
  return toolFailed(context, { ...refusal });
}

/**
 * ent#1760: a gate's refusal is a refusal on the result. An approval it is
 * waiting for is not a refusal, and nothing has run: the result says `unsure`.
 */
function gateAnswer(gate: GateResult, context: ToolCallContext | undefined): string {
  return gate.status === "refused" ? toolFailed(context, { ...gate }) : toolUnsure(context, { ...gate });
}

/**
 * ent#568: a receipt the BACKEND wrote tells a REST caller to "poll GET
 * /api/agents/{name}/executions/{execution_id}" — a request an MCP caller
 * cannot make, read at the very moment it decides whether to re-send. Keep
 * every field and say what an MCP caller does instead (the backend's text stays
 * right for its REST callers).
 *
 * The leads claim nothing about liveness: the backend stores the async receipt
 * as the idempotency snapshot at dispatch time and replays it for 24 h, after the
 * run may have finished (since #3245 a run that ended failed/cancelled is no
 * longer replayed — an identical re-send starts a new run — but one that
 * succeeded, or may still report back, is). Three shapes: async `accepted` /
 * `queued`, and the `queued_timeout` a sync `/task` stores when its long-poll
 * gives up — told apart from the MCP server's own `queued_timeout` (client.ts),
 * which already carries `readNotResend`, by that sentence. Every other field is
 * kept, including `idempotent_replay: true` on a replay (#3245).
 */
function asyncReceipt<T extends object>(agent: string, response: T): T {
  const r = response as { status?: unknown; execution_id?: unknown; message?: unknown };
  const id = r.execution_id;
  if (typeof id !== "string") return response;
  let lead: string;
  if (r.status === "accepted") {
    lead = `Accepted by '${agent}' as ${id} — it may still be running or already done.`;
  } else if (r.status === "queued") {
    lead = `Queued on '${agent}' as ${id} — it may have run since.`;
  } else if (r.status === "queued_timeout" && !String(r.message ?? "").includes("Do not re-send:")) {
    lead = `The platform stopped waiting for ${id} on '${agent}' — it may still be running.`;
  } else {
    return response;
  }
  return { ...response, message: `${lead} ${readNotResend(agent, id)}` };
}

/**
 * #3232: how a chat_with_* call runs, which decides whether it can carry a parent.
 * `task-async` = parallel+async, `task-sync` = parallel sync, `pull` = the #946
 * pull-routed sequential call (always an async receipt), `chat` = sequential
 * /chat, which carries its parent to the backend only when the call ends in a
 * receipt (#3295: `armChatReportBack`, after the fact — the body never has it).
 */
export type ReportBackRoute = "task-async" | "task-sync" | "pull" | "chat";

/**
 * Why a call reports nothing, in precedence order. The first three are decided
 * before the call; the last two only on the sequential `/chat` route, from its
 * outcome (#3295): `answered_inline` — the reply came back, so there is nothing
 * to report later; `not_armed` — a receipt came back but the backend refused
 * to attach the report (or the agent was busy and nothing ran).
 */
export type ReportBackReason = "disabled" | "manual_session" | "invalid_execution_id" | "answered_inline" | "not_armed";

/** The fields a result gains when a parent is (or, for an opted-in call, cannot be) sent. */
export interface ReportBackFields {
  report_back: "requested" | "off";
  report_back_reason?: ReportBackReason;
  report_back_note?: string;
}

export interface ReportBackInput {
  route: ReportBackRoute;
  isSelfTask: boolean;
  injectResult: boolean;
  /** The model-typed `execution_id` param, raw. */
  typed: string | undefined;
  /** The platform turn header (#2392), already format-checked: a turn id, `manual`, or undefined. */
  header: string | undefined;
  /** MCP_REPORT_BACK_ENABLED. */
  enabled: boolean;
  /** For the log line only. */
  caller: string | undefined;
  target: string;
}

export interface ReportBackDecision {
  /** default = no typed id, async route, header names a turn; typed = opted in; opt_out = typed `manual`. */
  arm: "default" | "typed" | "opt_out" | "none";
  parentExecutionId?: string;
  fields?: ReportBackFields;
  logLine: string;
}

/**
 * #3232 (D5): the one `execution_id` parameter text, published by
 * `chat_with_agent` and every dedicated `chat_with_<agent>` so the promise cannot
 * drift between them. It lives in the PARAMETER description (not cut at Claude
 * Code's 2,048-character tool-description cap; the tool descriptions and
 * DELEGATION_CONTRACT stay byte-unchanged). It must state the default on its own:
 * it is the only text a model sees when a default-armed call ends in an error.
 */
export const EXECUTION_ID_PARAM_DESCRIPTION =
  "Report-back to the Slack, Telegram or Workspace conversation you are serving. It is on by default " +
  "for async delegation (parallel=true, async=true, or a sequential call this platform routes as a task), " +
  "and for a sequential call that comes back with a receipt instead of the reply: " +
  "when the delegated run ends, success or failure, it posts a note there, and runs it delegates onward may " +
  "post their own. An error from an async call, or from one you opted in, does not mean nothing will post: the run may have started. " +
  "Pass \"manual\" to turn it off for this call. For a sync " +
  "call, pass your own execution_id (from your Execution Context, not one from a receipt) to ask for it. " +
  "The result's report_back field says whether it was requested; even requested is not a guarantee (the " +
  "conversation may not allow such notes, or the send may fail). The note may arrive before or after your " +
  "own reply: give your own answer, and if you follow up later, add what is new rather than repeat it. A " +
  "sequential call that answers with the reply itself does not report back. A repeated identical request " +
  "returns the earlier run, which reports wherever that run was asked to; do not re-send or reword it to " +
  "change that. Optional.";

/** On default-armed results: the call reports back although nothing was typed. */
export const REPORT_BACK_DEFAULT_NOTE =
  "Report-back is on by default: when this run ends it posts its outcome into the Slack, Telegram or " +
  "Workspace conversation your turn is serving, if there is one and it allows such notes, possibly after " +
  "your reply; runs it delegates onward may post too. If you follow up yourself (or set a reminder to), add " +
  "what is new; do not repeat the outcome. Repeating this exact call from this same turn replays this run " +
  "instead of starting another; never re-send or reword this call to change that. To stop it on a later call, " +
  "pass execution_id=\"manual\".";

/**
 * #3296: on a receipt the backend REPLAYED. Keys are scoped to the caller's
 * turn, so a replay only answers a repeat from this same turn — the run it
 * names was asked to report here. What it must not claim is a fresh request.
 */
export const REPORT_BACK_REPLAY_NOTE =
  "This repeats an earlier identical call from this same turn (or an earlier attempt of this run): no new " +
  "run was started, and the receipt names that earlier run. It reports into this conversation once when it " +
  "ends, and may already have. Do not re-send this one.";

/**
 * #3296 review: a replay on the TYPED arm. The key does not carry a typed id
 * (Invariant #18), so with no header turn two typed ids collapse onto one key,
 * and the replayed run reports into the parent the FIRST call named.
 */
export const REPORT_BACK_TYPED_REPLAY_NOTE =
  "This repeats an earlier identical call: no new run was started, and the receipt names that earlier " +
  "run. It reports once, into the execution the earlier call named, which may not be the one you named " +
  "now. Do not re-send this one.";

/**
 * On `report_back: off` results of an opted-in call. Future-only, and never on a
 * `queued_timeout` / `agent_busy` / `rate_limited` result: the delegation contract tells the caller
 * not to re-send (or to re-send word for word) on exactly those, and a re-send
 * shaped differently changes the idempotency key and runs the work twice.
 */
export const REPORT_BACK_OFF_NOTES: Record<ReportBackReason, string> = {
  disabled: "Report-back is switched off on this platform, so nothing reports back. Do not re-send this one.",
  manual_session:
    "This session has no execution to report back to, so nothing reports back. Do not re-send this one.",
  invalid_execution_id:
    "The execution_id you passed is not an execution id, so nothing reports back. Next time pass your own " +
    "execution_id from your Execution Context. Do not re-send this one.",
  answered_inline:
    "This call answered with the reply itself, so nothing reports back later: you have the result. " +
    "Do not re-send this one.",
  not_armed:
    "The platform could not attach a report to this run, so nothing reports back; read it with " +
    "get_execution_result when you follow up. Do not re-send this one.",
};

/**
 * #3232: the one rule for whether a chat_with_* call carries `parent_execution_id`
 * (so ent#224/ent#265 can report the delegated run's end into the caller's
 * conversation) and what the result says about it. Pure; called once per call.
 *
 * - **Async dispatches default on**: with nothing typed, `task-async` and `pull`
 *   send the platform header turn when it names a real turn — the caller's turn
 *   ends with a receipt, so the child's note is usually the person's only news.
 *   A self-task with `inject_result` is excluded (it already named a destination).
 * - **Sequential /chat defaults on too (#3295)**, under the same rule — but its
 *   parent never travels in the `/chat` body. `runAgentChat` sends it through
 *   `armChatReportBack` only when the call ends in a `queued_timeout` receipt,
 *   so a call that answers inline is never armed and cannot double-post. The
 *   `fields` here are what a RECEIPT carries; `chatRouteFields` picks the
 *   result fields from the outcome.
 * - **Sync parallel is opt-in**: a typed id arms it (the caller answers inline,
 *   so a default would double-post). A typed `manual` opts out everywhere.
 * - **Header first**: the header turn wins over a typed id (resumed sessions copy
 *   stale ids) — `resolveExecutionId`, the house rule. A typed id is forwarded only
 *   if it passes the header's own format check; `manual` is never forwarded.
 * - `enabled=false` sends nothing anywhere.
 *
 * Decides only the body field and the result fields — never `callerTurn`, the
 * turn header forwarded to the backend, which the skill gate reads.
 */
export function resolveReportBack(input: ReportBackInput): ReportBackDecision {
  const typed = input.typed?.trim() ?? "";
  const headerTurn = input.header && input.header !== MANUAL_EXECUTION_ID ? input.header : undefined;
  const defaultsOn = input.route === "task-async" || input.route === "pull" || input.route === "chat";

  let arm: ReportBackDecision["arm"];
  if (typed === MANUAL_EXECUTION_ID) arm = "opt_out";
  else if (typed !== "") arm = "typed";
  else if (defaultsOn && headerTurn && !(input.isSelfTask && input.injectResult)) arm = "default";
  else arm = "none";

  const typedOk = arm === "typed" && isWellFormedExecutionId(typed);
  let parent: string | undefined;
  if (input.enabled) {
    if (arm === "default") {
      parent = headerTurn;
    } else if (arm === "typed") {
      const resolved = resolveExecutionId(
        input.header ? ({ executionId: input.header } as McpAuthContext) : undefined,
        typedOk ? typed : undefined,
      );
      parent = resolved === MANUAL_EXECUTION_ID ? undefined : resolved;
    }
  }

  let fields: ReportBackFields | undefined;
  if (arm === "default") {
    if (input.enabled) fields = { report_back: "requested", report_back_note: REPORT_BACK_DEFAULT_NOTE };
  } else if (arm === "typed") {
    if (parent !== undefined) {
      fields = { report_back: "requested" };
    } else {
      // No parent on a typed call has exactly these causes, in this order:
      // the switch is off; the session has no execution; the typed id is not
      // one and no header could stand in for it.
      const reason: ReportBackReason = !input.enabled
        ? "disabled"
        : input.header === MANUAL_EXECUTION_ID
          ? "manual_session"
          : "invalid_execution_id";
      fields = { report_back: "off", report_back_reason: reason, report_back_note: REPORT_BACK_OFF_NOTES[reason] };
    }
  }

  const source = parent === undefined ? "none" : parent === headerTurn ? "header" : "typed";
  const overridden = arm === "typed" && source === "header" && typed !== parent;
  const verdict = !fields
    ? "n/a"
    : fields.report_back === "off"
      ? `off:${fields.report_back_reason}`
      : "requested";
  const logLine =
    `[Report-Back #3232] ${input.caller ?? "unknown"} -> ${input.target} ` +
    `caller_turn=${input.header ?? "none"} route=${input.route} arm=${arm} parent=${parent ?? "none"} ` +
    `source=${source} overridden=${overridden} report_back=${verdict}`;

  return { arm, parentExecutionId: parent, fields, logLine };
}

/**
 * ent#1102: put the wake fields on a result the call answered with, beside the
 * report-back fields and under the same rule — gate results, depth refusals and
 * thrown errors stay byte-unchanged, because none of them is a dispatch and
 * nothing will end.
 */
function withWake<T extends object>(result: T, fields: WakeFields | undefined): T {
  return fields ? { ...result, ...fields } : result;
}

/**
 * #3232: put the report-back fields on a result the call answered with. Never
 * called for gate results, depth refusals or thrown errors — those stay
 * byte-unchanged. The remedy note on `off` is left off `queued_timeout` /
 * `agent_busy` / `rate_limited` (see REPORT_BACK_OFF_NOTES).
 */
function withReportBack<T extends object>(result: T, fields: ReportBackFields | undefined): T {
  if (!fields) return result;
  // #3296: a replayed receipt says it repeats an earlier run rather than
  // reading as a fresh request. A typed-arm `requested` carries no note on a
  // fresh run (the caller asked); on a replay it says where the report goes,
  // since the replayed run reports into the parent the FIRST call named.
  if (
    fields.report_back === "requested" &&
    (result as { idempotent_replay?: unknown }).idempotent_replay === true
  ) {
    const note = fields.report_back_note !== undefined ? REPORT_BACK_REPLAY_NOTE : REPORT_BACK_TYPED_REPLAY_NOTE;
    return { ...result, ...fields, report_back_note: note };
  }
  const status = (result as { status?: unknown }).status;
  if (fields.report_back === "off" && (status === "queued_timeout" || status === "agent_busy" || status === "rate_limited")) {
    const { report_back_note: _note, ...rest } = fields;
    return { ...result, ...rest };
  }
  return { ...result, ...fields };
}

/**
 * #3296 review: the turn a delegation's idempotency key is scoped to — the
 * retry chain's ORIGINAL execution when the caller's turn is a scheduler retry
 * (the backend links each retry to it in `retry_of_execution_id`), else the
 * turn itself. Read from the caller's own execution row; any failure to read
 * it falls back to the turn (the #3296 behaviour: a retry then runs a second
 * child rather than the call failing). No turn → undefined, so the key stays
 * byte-identical to the pre-#3296 one.
 */
export async function delegationTurnScope(
  apiClient: TrinityClient,
  sourceAgent: string | undefined,
  callerTurn: string | undefined,
): Promise<string | undefined> {
  if (!callerTurn || !sourceAgent) return callerTurn;
  try {
    const row = await apiClient.getExecution(sourceAgent, callerTurn);
    const root = row?.retry_of_execution_id;
    return typeof root === "string" && root.length > 0 ? root : callerTurn;
  } catch (err) {
    console.warn(
      `[#3296] retry-chain lookup failed for ${sourceAgent}/${callerTurn}; scoping to the turn: ${String(err)}`,
    );
    return callerTurn;
  }
}

/**
 * ent#1102 — what the receipt says about the WAKE: whether the caller will be
 * told the run ended, or has to come back for it itself.
 *
 * The backend now dispatches a turn on the caller when a delegated run reaches
 * a terminal (`caller_wake_service`), so "set a reminder and poll" is no longer
 * the only way to learn an outcome — and for a run that will be reported it is
 * the wrong move. The delegation contract teaches the field; this decides it.
 *
 * Pure, and deliberately silent when it cannot know. Four stand-downs are
 * knowable right here, whatever the policy says — there is nobody to wake, or
 * nothing ran, or the caller already holds the reply, or the ending has its own
 * reaction (a self-task's caller IS the callee; a `fan_out` leg ends into the
 * batch join, #2524). The POLICY is the backend's to report, because only it
 * reads the per-agent flag and the instance default: `policyEnabled` is what
 * the dispatch answer said. When the answer carries no opinion we return
 * `undefined` and the receipt makes NO claim, rather than promising a wake that
 * an owner may have switched off — a receipt that says `on_ending` and then
 * goes quiet costs exactly what ent#1102 set out to remove.
 */
export type WakeValue = "on_ending" | "none";
export type WakeReason =
  | "nothing_ran"
  | "answered_inline"
  | "self_task"
  | "fan_out"
  | "no_caller"
  | "opted_out"
  | "caller_declined"
  | "no_return_path";
export interface WakeFields {
  wake: WakeValue;
  wake_reason?: WakeReason;
}
export interface WakeInput {
  /** How the call ended — the same three outcomes report-back reads. */
  outcome: ChatOutcome;
  /** Is there an agent to wake? A human's call has nobody to tell. */
  hasCaller: boolean;
  /** The caller dispatched to itself: the wake would be its own ending. */
  isSelfTask: boolean;
  /** A `fan_out` leg; the batch join is the ending's own reaction. */
  batch?: boolean;
  /** What the dispatch answer said about this caller's wake policy. */
  policyEnabled?: boolean;
  /** #4538: the dispatch answer says THIS call declined its wake (`wake: false`). */
  declined?: boolean;
  /** #4818: the dispatch answer says nothing reaches this caller's own caller
   *  after its turn (a public-link visitor, a paid or an inbound A2A call). */
  noReturnPath?: boolean;
}

/**
 * ent#1102 — the policy out of a backend dispatch answer.
 *
 * The backend stamps `wake_on_ending: {effective, source}` on every receipt it
 * answers a delegation with (`chat_execution_service._wake_on_ending_receipt`),
 * the same shape `get_agent_info` publishes. An answer without the key carries
 * no opinion — a human's call, a self-task, a receipt this MCP server
 * synthesised itself when its own fetch timed out — and `undefined` keeps the
 * receipt silent rather than guessing.
 *
 * A bare boolean is accepted as well: it is what a backend older than ent#1102
 * would send if the field were ever flattened, and reading the object's
 * truthiness instead of its `effective` would turn `{effective: false}` into a
 * promised wake — the one misreading that costs the caller a turn it was told
 * to expect and never gets.
 */
export function wakePolicyFromAnswer(answer?: unknown): boolean | undefined {
  if (!answer || typeof answer !== "object") return undefined;
  const raw = (answer as { wake_on_ending?: unknown }).wake_on_ending;
  if (typeof raw === "boolean") return raw;
  if (raw && typeof raw === "object" && "effective" in raw) {
    return Boolean((raw as { effective?: unknown }).effective);
  }
  return undefined;
}

/**
 * #4538 — did the backend record that this call declined its wake?
 *
 * A declined call is answered with `wake_on_ending: {effective: false, source:
 * "call"}`: its own layer, beside the owner's (`agent`, `legacy_resume`) and the
 * instance default. Read from the answer and never from the parameter this
 * server sent: a replay answers with the FIRST call's receipt, and an older
 * backend ignores the field, so the caller's word alone proves nothing.
 */
export function wakeDeclinedByCall(answer?: unknown): boolean {
  if (!answer || typeof answer !== "object") return false;
  const raw = (answer as { wake_on_ending?: unknown }).wake_on_ending;
  if (!raw || typeof raw !== "object") return false;
  const verdict = raw as { effective?: unknown; source?: unknown };
  return verdict.source === "call" && verdict.effective === false;
}

/**
 * #4818 — did the backend find that the call came from a turn with no return
 * path?
 *
 * Answered with `wake_on_ending: {effective: false, source: "conversation"}`:
 * the turn's own caller (a public-link visitor, a paid call, an outside A2A
 * agent) hears nothing after the turn ends, so the backend does not run the
 * wake. Read before the policy: `wakePolicyFromAnswer` alone would print the
 * owner's `opted_out`, and the contract's answer to that — `set_reminder` — is
 * a turn that cannot reach the visitor either.
 */
export function wakeNoReturnPath(answer?: unknown): boolean {
  if (!answer || typeof answer !== "object") return false;
  const raw = (answer as { wake_on_ending?: unknown }).wake_on_ending;
  if (!raw || typeof raw !== "object") return false;
  const verdict = raw as { effective?: unknown; source?: unknown };
  return verdict.source === "conversation" && verdict.effective === false;
}

export function resolveWake(input: WakeInput): WakeFields | undefined {
  const no = (wake_reason: WakeReason): WakeFields => ({ wake: "none", wake_reason });
  if (!input.hasCaller) return no("no_caller");
  if (input.outcome === "busy") return no("nothing_ran");
  if (input.outcome === "inline") return no("answered_inline");
  if (input.isSelfTask) return no("self_task");
  if (input.batch) return no("fan_out");
  if (input.declined) return no("caller_declined");
  if (input.noReturnPath) return no("no_return_path");
  if (input.policyEnabled === false) return no("opted_out");
  if (input.policyEnabled === true) return { wake: "on_ending" };
  return undefined;
}

/**
 * The three `none` reasons a RECEIPT stays silent about, for the same reason
 * `chatRouteFields` prints nothing on a default-armed inline answer: the caller
 * has no wake expectation to correct, so the field would be noise on a result
 * that is otherwise byte-unchanged. A person's call has no agent to wake; a
 * call that answered inline already carries the reply the wake would announce;
 * a self-task's caller IS the callee and is the one turn in the system that
 * cannot be waiting on itself.
 *
 * The decision above still names them — it is the full verdict, and the places
 * that EXPLAIN a wake (audit rows, `get_agent_info`) want the reason even when
 * the receipt does not print it. Only `nothing_ran`, `fan_out`, `opted_out`,
 * `caller_declined` (#4538, the receipt confirming the caller's own choice) and
 * `no_return_path` (#4818, read the result in this turn) reach a caller that
 * dispatched to a sibling and would otherwise be entitled to expect a turn.
 */
const WAKE_REASONS_THE_RECEIPT_KEEPS_QUIET = new Set<WakeReason>([
  "no_caller",
  "answered_inline",
  "self_task",
]);

/** What `resolveWake`'s verdict puts on the result the call answers with. */
export function wakeReceiptFields(input: WakeInput): WakeFields | undefined {
  const verdict = resolveWake(input);
  if (!verdict) return undefined;
  if (verdict.wake_reason && WAKE_REASONS_THE_RECEIPT_KEEPS_QUIET.has(verdict.wake_reason)) {
    return undefined;
  }
  return verdict;
}

/** How a sequential `/chat` call ended, which decides what it says about report-back (#3295). */
export type ChatOutcome = "inline" | "receipt" | "busy";

/** #4538: a `/task` answer that is a receipt (the run goes on), not the reply. */
const RECEIPT_STATUSES = new Set(["accepted", "queued", "queued_timeout"]);
function isReceiptAnswer(answer: unknown): boolean {
  if (!answer || typeof answer !== "object") return false;
  const status = (answer as { status?: unknown }).status;
  return typeof status === "string" && RECEIPT_STATUSES.has(status);
}

/**
 * #3295: the result fields for the sequential `/chat` route, from the decision
 * AND the outcome. `armed` is `armChatReportBack`'s answer for a receipt:
 * `true`/`undefined` (unknown — the backend may have processed it) keep the
 * decision's `requested`; an explicit `false` says `off`/`not_armed`.
 *
 * - **inline**: the caller has the reply. Default-armed → no fields (today's
 *   result, byte-identical); typed with a parent → `off`/`answered_inline`.
 * - **receipt**: the decision's fields, unless the backend refused the arm.
 * - **busy**: nothing ran. Default-armed → no fields; typed → `off`/`not_armed`.
 *
 * A typed call that resolved to no parent (`disabled`, `manual_session`,
 * `invalid_execution_id`) keeps that reason whatever the outcome; opt-out and
 * `none` carry nothing, as everywhere else.
 */
export function chatRouteFields(
  decision: ReportBackDecision,
  outcome: ChatOutcome,
  armed?: boolean,
): ReportBackFields | undefined {
  const { arm, parentExecutionId: parent, fields } = decision;
  if (!fields) return undefined;
  if (fields.report_back === "off") return fields;
  if (outcome === "receipt") {
    return armed === false ? { report_back: "off", report_back_reason: "not_armed" } : fields;
  }
  if (arm === "default" || parent === undefined) return undefined;
  const reason: ReportBackReason = outcome === "inline" ? "answered_inline" : "not_armed";
  return { report_back: "off", report_back_reason: reason, report_back_note: REPORT_BACK_OFF_NOTES[reason] };
}

/**
 * The shared chat_with_agent execution body (#846).
 *
 * Single source of truth for chatting with one agent — used verbatim by the
 * `chat_with_agent` tool AND every dynamically-registered dedicated
 * `chat_with_<slug>` tool, so there is NO logic fork. Preserves every existing
 * routing decision: the #946 pull-routing branch, self-task / parallel paths,
 * idempotency route tokens (#525/#946 D8), the #914 gateway-timeout receipt,
 * sourceAgent collaboration tagging, and access denial via checkAgentAccess.
 */
export async function runAgentChat(
  baseClient: TrinityClient,
  requireApiKey: boolean,
  agentChatPullEnabled: boolean,
  agent_name: string,
  params: RunAgentChatParams,
  context: any,
  /** #3232 MCP_REPORT_BACK_ENABLED: false sends no parent on any route. */
  reportBackEnabled: boolean = true
): Promise<string> {
  const {
    message,
    parallel,
    model,
    allowed_tools,
    system_prompt,
    execution_id,
    timeout_seconds,
    async: asyncMode,
    inject_result,
    chat_session_id,
    project_id,
    wake,
  } = params;
  // #4538: only a real `false` declines; nothing else leaves this server.
  const declineWake = wake === false;

  // Get auth context from FastMCP session. Read unconditionally (mirrors
  // operator_queue.ts) so the #946 scope-based pull routing is decidable
  // in tests; behaviour-equivalent in production (see chat_with_agent note).
  const authContext = context?.session as McpAuthContext | undefined;
  // trinity-enterprise#751: the caller's turn as the PLATFORM saw it (#2392) —
  // never the model-typed `execution_id` param. `manual` means no execution.
  const callerTurn =
    authContext?.executionId && authContext.executionId !== MANUAL_EXECUTION_ID
      ? authContext.executionId
      : undefined;

  // Get authenticated client for this request
  const apiClient = resolveClient(baseClient, requireApiKey, authContext);

  const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);

  if (!accessCheck.allowed) {
    console.log(`[Access Denied] ${authContext?.agentName || authContext?.userId || "unknown"} -> ${agent_name}: ${accessCheck.reason}`);
    return accessDenied(context, {
      error: "Access denied",
      reason: accessCheck.reason,
      caller: authContext?.agentName || authContext?.userId,
      target: agent_name,
    });
  }

  // Pass source agent for collaboration tracking
  const sourceAgent = authContext?.scope === "agent" ? authContext.agentName : undefined;

  // SELF-EXEC-001: Detect self-call (agent calling itself)
  const isSelfTask = sourceAgent !== undefined && sourceAgent === agent_name;

  // ent#1102: the wake fields for whatever this call ends up answering with.
  // `wake_on_ending` is the dispatch answer's own report of the caller's policy;
  // an answer that does not carry it leaves the receipt silent rather than
  // promising a turn the backend may not spend.
  const wakeFields = (outcome: ChatOutcome, answer?: unknown): WakeFields | undefined =>
    wakeReceiptFields({
      outcome,
      hasCaller: sourceAgent !== undefined,
      isSelfTask,
      policyEnabled: wakePolicyFromAnswer(answer),
      declined: wakeDeclinedByCall(answer),
      noReturnPath: wakeNoReturnPath(answer),
    });

  // #946 pull pilot: route a SEQUENTIAL agent→agent call through the
  // durable async /task path instead of the synchronous held /chat. Gated
  // on the MCP-side flag (MCP_AGENT_CHAT_PULL_ENABLED) AND scope='agent'
  // AND non-self. Parallel calls already use /task, so this only affects
  // the sequential branch below.
  //
  // Why self-task is EXCLUDED (Codex finding, deliberate asymmetry from
  // scope='agent'): a self-task carries inject_result / chat_session_id
  // semantics (SELF-EXEC-001) that write the result back into the caller's
  // OWN chat session — an interactive contract a fire-and-forget /task
  // receipt would silently break. scope='user' (human-facing) stays
  // synchronous for the same reason: the pilot's blast radius is
  // agent→agent delegation only, never a human's chat turn.
  const usePullRouting =
    !parallel &&
    agentChatPullEnabled &&
    authContext?.scope === "agent" &&
    !isSelfTask;

  // #3232: whether this call carries the caller's turn as the child's parent
  // (report-back), decided once. `callerTurn` above is untouched by it.
  const reportBack = resolveReportBack({
    route: parallel ? (asyncMode ? "task-async" : "task-sync") : usePullRouting ? "pull" : "chat",
    isSelfTask,
    injectResult: inject_result === true,
    typed: execution_id,
    header: authContext?.executionId,
    enabled: reportBackEnabled,
    caller: sourceAgent || authContext?.userId,
    target: agent_name,
  });
  console.log(reportBack.logLine);

  // Log collaboration or self-task
  if (authContext?.scope === "agent") {
    if (isSelfTask) {
      console.log(`[Self-Task] ${authContext.agentName} calling itself (${parallel ? 'parallel' : 'sequential'}, inject_result=${inject_result})`);
    } else {
      console.log(`[Agent Collaboration] ${authContext.agentName} -> ${agent_name} (${parallel ? 'parallel' : 'sequential'})`);
    }
  }

  // Build MCP key info for execution origin tracking (AUDIT-001)
  const mcpKeyInfo = authContext ? {
    keyId: authContext.keyId,
    keyName: authContext.keyName,
  } : undefined;

  // #946 (D8): the dispatch ROUTE is part of the idempotency identity.
  // The backend derives the same `agent:{name}` idempotency scope for BOTH
  // /chat and /task, so a sequential agent→agent call dispatched as sync
  // /chat (flag OFF) vs async /task (flag ON) must NOT share a key — else a
  // flag flip mid-soak could replay a wrong-shape snapshot across endpoints.
  // The pull-routed sequential call therefore gets a distinct token, while
  // a transport retry WITHIN one mode keeps the same key (still dedupes).
  // Today's parallel / self-task / scope='user' tokens are unchanged, so no
  // in-flight key is invalidated on deploy.
  const routeToken = usePullRouting ? "chat-pull-task" : (parallel ? "task" : "chat");

  // #3296: the turn this delegation is made from is part of its identity. The
  // same text from a LATER turn is a new delegation that must run and report
  // into that turn; only a repeat from the same turn (a transport retry) may
  // replay. The turn is the PLATFORM-stamped one (`callerTurn`, #2392), never
  // the model-typed `execution_id`: Invariant #18 still holds — a re-send that
  // only adds, drops or changes report-back (a typed id, `manual`) keeps its
  // key, so it cannot run the work twice. Appended only when there is a turn,
  // so a key without one is byte-identical to before and nothing in flight for
  // user keys or manual sessions is invalidated.
  //
  // #3296 review: a scheduler retry is a NEW execution row
  // (`retry_of_execution_id` → the chain's original), so scoping by the raw
  // turn made every delegation of a retried scheduled run run a second child.
  // The scope is the retry chain's original execution, as the backend
  // records it; attempt 1 and its retries share one key and replay.
  const turnScope = await delegationTurnScope(apiClient, sourceAgent, callerTurn);

  // RELIABILITY-006 (#525): deterministic key so a transport retry of this
  // exact call dedupes at the backend.
  const idempotencyKey = deriveMcpIdempotencyKey([
    sourceAgent || authContext?.userId,
    agent_name,
    routeToken,
    model,
    asyncMode ? "async" : "sync",
    message,
    ...(turnScope ? [`turn:${turnScope}`] : []),
    // ent#1105: a different project is a different dispatch; absent → key unchanged.
    ...(project_id ? [`project:${project_id}`] : []),
  ]);

  // Use parallel task mode or sequential chat mode based on parameter
  if (parallel) {
    // Parallel task mode - stateless, no queue
    const modeDesc = asyncMode ? 'async (fire-and-forget)' : 'sync';
    const taskDesc = isSelfTask ? 'self-task' : 'parallel task';
    console.log(`[Parallel Task] Sending ${taskDesc} to ${agent_name} (${modeDesc})`);
    const response = await apiClient.task(
      agent_name,
      message,
      {
        model,
        allowed_tools,
        system_prompt,
        timeout_seconds,
        async_mode: asyncMode,
        // SELF-EXEC-001: Pass inject_result and chat_session_id for self-tasks
        inject_result: isSelfTask ? inject_result : undefined,
        chat_session_id: isSelfTask ? chat_session_id : undefined,
        // ent#224/#3232: carry the caller's turn so the child inherits the
        // originating channel/thread and its completion is reported back there.
        parent_execution_id: reportBack.parentExecutionId,
        ...(project_id ? { project_id } : {}),  // ent#1105
        ...(declineWake ? { wake: false } : {}),  // #4538
      },
      sourceAgent,
      mcpKeyInfo,
      idempotencyKey,
      callerTurn
    );

    // trinity-enterprise#751: a gated skill — not run; a result, not an error.
    if (isGateResult(response)) return gateAnswer(response, context);

    // #2661: the parallel branch surfaces the gateway-timeout receipt exactly
    // as the sequential branch does below. Without the log line the two routes
    // are indistinguishable in the MCP server's own output, which is how the
    // 2026-09-08 cascade read as "chat_with_agent just fails sometimes".
    if (isDepthRefusal(response)) return depthRefusalResult(response, context);
    if ('status' in response && response.status === 'queued_timeout') {
      console.log(`[Task Timeout Recovery] Agent '${agent_name}' execution_id=${response.execution_id} — caller should poll get_execution_result (#2661)`);
    }
    // #4538: a sync answer that is the reply is `inline`, like the sequential
    // route's; only a receipt can say anything about a wake.
    const taskOutcome: ChatOutcome = isReceiptAnswer(response) ? "receipt" : "inline";
    return JSON.stringify(withWake(withReportBack(asyncReceipt(agent_name, response), reportBack.fields), wakeFields(taskOutcome, response)), null, 2);
  }

  // #946 pull pilot: agent→agent sequential call routed through the
  // durable async /task path. Returns an immediate {accepted|queued,
  // execution_id} receipt; the caller reads get_execution_result, or is woken
  // by the run's agent.task.* event if it subscribed (#1578).
  // Only async_mode and the parent (#3232) are forwarded: model/allowed_tools/system_prompt are
  // parallel-only and were never applied in sequential mode, so omitting
  // them preserves sequential semantics (agent defaults). The idempotency
  // key carries the pull route token (D8), so this can't collide with the
  // sync /chat snapshot under the shared agent:{name} scope.
  if (usePullRouting) {
    console.log(`[Agent Chat Pull #946] Routing ${sourceAgent} -> ${agent_name} via async /task`);
    const receipt = await apiClient.task(
      agent_name,
      message,
      {
        async_mode: true,
        parent_execution_id: reportBack.parentExecutionId,
        ...(project_id ? { project_id } : {}),  // ent#1105
        ...(declineWake ? { wake: false } : {}),  // #4538
      },
      sourceAgent,
      mcpKeyInfo,
      idempotencyKey,
      callerTurn
    );
    if (isGateResult(receipt)) return gateAnswer(receipt, context);
    if (isDepthRefusal(receipt)) return depthRefusalResult(receipt, context);
    return JSON.stringify(withWake(withReportBack(asyncReceipt(agent_name, receipt), reportBack.fields), wakeFields("receipt", receipt)), null, 2);
  }

  // Sequential chat mode - uses queue, maintains context
  const response = await apiClient.chat(
    agent_name, message, sourceAgent, mcpKeyInfo, idempotencyKey, callerTurn, project_id,
    declineWake ? { wake: false } : undefined,  // #4538
  );

  // trinity-enterprise#751: a gated skill — pending approval or refused by
  // name. Nothing ran; the model must not retry it or report it as done.
  if (isGateResult(response)) return gateAnswer(response, context);

  // #2806: chain-depth refusal — a result the model must stop on, not an error.
  if (isDepthRefusal(response)) return depthRefusalResult(response, context);

  // #914: MCP-server gateway timeout — task still running on agent.
  // Surface the structured receipt so the caller polls rather than retries.
  if ('status' in response && response.status === 'queued_timeout') {
    console.log(`[Chat Timeout Recovery] Agent '${agent_name}' execution_id=${response.execution_id} — caller should poll get_execution_result (#914)`);
    // #3295: the caller is NOT getting the reply, so this is the moment the
    // run is asked to report into the caller's conversation when it ends. The
    // backend inherits the destination through the same provenance guard a
    // /task child uses; a refusal reads as `off`/`not_armed`, an unanswered arm
    // as `requested` (it may well have landed).
    let armed: boolean | undefined;
    if (reportBack.parentExecutionId) {
      armed = await apiClient.armChatReportBack(
        agent_name, response.execution_id, reportBack.parentExecutionId, sourceAgent,
      );
      console.log(
        `[Report-Back #3295] ${sourceAgent || authContext?.userId || "unknown"} -> ${agent_name} ` +
        `execution_id=${response.execution_id} parent=${reportBack.parentExecutionId} ` +
        `armed=${armed === undefined ? "unknown" : armed}`,
      );
    }
    return JSON.stringify(withWake(withReportBack(response, chatRouteFields(reportBack, "receipt", armed)), wakeFields("receipt", response)), null, 2);
  }

  // #3244: a 429 that is not the admission refusal — the run may have started
  // (or ran and failed). A result the model reads, never "wait and retry".
  // #3295: the caller holds this outcome and the row was never armed, so it
  // reads as answered inline, never `requested`.
  if (isRateLimitedRun(response)) {
    console.log(`[Rate Limited] Agent '${agent_name}' answered 429 after dispatch, execution_id=${response.execution_id ?? "unknown"} (#3244)`);
    // ent#1760: whether it ran is not known, so it is not reported as done.
    return toolUnsure(context, { ...withWake(withReportBack(response, chatRouteFields(reportBack, "inline")), wakeFields("inline", response)) });
  }

  // Check if response is a queue status (agent busy)
  if ('queue_status' in response) {
    console.log(`[Queue Full] Agent '${agent_name}' is busy, queue is full`);
    // ent#1760: nothing ran; a refusal on the result.
    return toolFailed(context, withWake(withReportBack({
      status: "agent_busy",
      agent: agent_name,
      queue_status: response.queue_status,
      retry_after_seconds: response.retry_after,
      message: `Agent '${agent_name}' is currently busy. The execution queue is full. ` +
        `Please wait ${response.retry_after} seconds before retrying, or try a different agent. ` +
        `Consider using parallel=true for independent tasks.`,
      details: response.details,
    }, chatRouteFields(reportBack, "busy")), wakeFields("busy")), "agent_busy");
  }

  return JSON.stringify(withWake(withReportBack(response, chatRouteFields(reportBack, "inline")), wakeFields("inline", response)), null, 2);
}

/**
 * Create chat tools with the given client
 * @param client - Base Trinity client (provides base URL, no auth when requireApiKey=true)
 * @param requireApiKey - Whether API key authentication is enabled
 * @param agentChatPullEnabled - #946 pull pilot. When true, an agent→agent
 *   (scope='agent', non-self) *sequential* chat_with_agent is routed through the
 *   durable async /task path instead of the synchronous /chat. Default OFF —
 *   flag-OFF, scope='user', self-task, and parallel=true are all unchanged.
 * @param reportBackEnabled - #3232 MCP_REPORT_BACK_ENABLED. When false, no call
 *   sends `parent_execution_id` (default-armed or typed). Default ON.
 */
export function createChatTools(
  client: TrinityClient,
  requireApiKey: boolean,
  agentChatPullEnabled: boolean = false,
  reportBackEnabled: boolean = true
) {
  /**
   * Get Trinity client with appropriate authentication
   * When requireApiKey is true, REQUIRES MCP API key from auth context
   * When requireApiKey is false, uses the base client (backward compatibility)
   */
  const getClient = (authContext?: McpAuthContext): TrinityClient =>
    resolveClient(client, requireApiKey, authContext);

  return {
    // ========================================================================
    // chat_with_agent - Send a message to an agent
    // ========================================================================
    chatWithAgent: {
      name: "chat_with_agent",
      // ent#568: Claude Code shows the model only the first 2,048 characters of
      // a tool description (CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH); the old
      // 2,424-char text lost its async advice to that cut. So this is a lead,
      // one line of modes and the delegation contract; per-mode detail lives in
      // the parameter descriptions below, which are not cut.
      // delegation-contract.test.ts pins the published length.
      description:
        "Delegate a task to another agent and get back its reply or a receipt." +
        "\n\n**Modes:** `parallel=false` (default) continues a conversation with the agent; `parallel=true` runs " +
        "a stateless task; `async=true` answers with a receipt at once.\n\n" +
        DELEGATION_CONTRACT,
      parameters: z.object({
        agent_name: z.string().describe("The name of the agent to chat with"),
        message: z
          .string()
          .describe(
            "The message or task to send to the agent. Be clear and specific about what you want the agent to do."
          ),
        parallel: z
          .boolean()
          .optional()
          .default(false)
          .describe(
            "If true, run in parallel task mode (stateless, no queue). " +
            "Use for independent tasks that don't need conversation history. " +
            "Multiple parallel=true calls can run simultaneously. " +
            "If false (default), the message goes through the agent's execution queue and continues a " +
            "conversation, never a scheduled or other headless run's: the agent's own chat session when the " +
            "call serves the agent's owner, or the caller's own conversation with the agent when another " +
            "person calls with their own key or sign-in (on Codex and OpenCode that person's call starts " +
            "fresh each time). When you are an agent, a call made for someone other than the agent's owner " +
            "starts a fresh conversation each time, so put everything the agent needs in the message. " +
            "A turn that crosses the context limit can pay a one-off auto-compaction: it is recorded as " +
            "`compact_metadata`, readable via `get_execution_result`, and is not a sign the agent is degraded. " +
            "The agent's own session restarts after a model change or a `/api/chat/history` reset; the " +
            "reset also ends every person's conversation."
          ),
        model: z
          .string()
          .optional()
          .describe(
            "Model override for this request — short alias (sonnet, opus, haiku) or a full ID (e.g., 'claude-opus-4-8', 'claude-sonnet-4-6'). Only applies when parallel=true."
          ),
        allowed_tools: z
          .array(z.string())
          .optional()
          .describe(
            "Restrict which tools the agent can use (e.g., ['Read', 'Write']). Only applies when parallel=true."
          ),
        system_prompt: z
          .string()
          .optional()
          .describe(
            "Additional system prompt to append for this task. Only applies when parallel=true."
          ),
        timeout_seconds: z
          .number()
          .optional()
          .describe(
            "DEPRECATED (#1068): per-task timeout override. Prefer the target " +
            "agent's configured execution_timeout_seconds — this per-call value " +
            "is now clamped to that cap and will be removed in a future release. " +
            "If omitted, the agent cap applies (default 900s, max 7200s). " +
            "Only applies when parallel=true. In sync parallel mode it bounds only the agent-side run, " +
            "not how long this call waits."
          ),
        async: z
          .boolean()
          .optional()
          .default(false)
          .describe(
            "If true, return immediately with a receipt carrying the execution_id (fire-and-forget). " +
            "Only applies when parallel=true. Read the outcome with get_execution_result."
          ),
        inject_result: z
          .boolean()
          .optional()
          .default(false)
          .describe(
            "If true and this is a self-task (calling yourself), inject the result as a message " +
            "in your current chat session. Requires chat_session_id. Only applies to self-calls."
          ),
        chat_session_id: z
          .string()
          .optional()
          .describe(
            "Chat session ID to link this self-task to. Required for inject_result=true. " +
            "The result will be injected into this session when the task completes."
          ),
        execution_id: z
          .string()
          .optional()
          .describe(EXECUTION_ID_PARAM_DESCRIPTION),
        wake: z
          .boolean()
          .optional()
          .describe(WAKE_PARAM_DESCRIPTION),
        project_id: z
          .string()
          .min(1)
          .max(64)
          .optional()
          .describe(
            "Optional. The project to attribute this run to. Omit it: the platform attributes a run from your current turn on its own. " +
            "Refused before anything runs when the platform does not attribute runs to projects or the project does not fit this call."
          ),
      }),
      execute: async (
        {
          agent_name,
          message,
          parallel,
          model,
          allowed_tools,
          system_prompt,
          timeout_seconds,
          async: asyncMode,
          inject_result,
          chat_session_id,
          execution_id,
          project_id,
          wake,
        }: {
          agent_name: string;
          message: string;
          parallel?: boolean;
          model?: string;
          allowed_tools?: string[];
          system_prompt?: string;
          timeout_seconds?: number;
          async?: boolean;
          inject_result?: boolean;
          chat_session_id?: string;
          execution_id?: string;
          project_id?: string;
          wake?: boolean;
        },
        context: any
      ) => {
        // #846: delegate to the shared body so chat_with_agent and every
        // dedicated chat_with_<slug> tool run identical routing/idempotency/
        // access/timeout logic — no fork.
        return runAgentChat(
          client,
          requireApiKey,
          agentChatPullEnabled,
          agent_name,
          {
            message,
            parallel,
            model,
            allowed_tools,
            system_prompt,
            timeout_seconds,
            async: asyncMode,
            inject_result,
            chat_session_id,
            execution_id,
            project_id,
            wake,
          },
          context,
          reportBackEnabled
        );
      },
    },

    // ========================================================================
    // get_chat_history - Get conversation history with an agent
    // ========================================================================
    getChatHistory: {
      name: "get_chat_history",
      description:
        "Retrieve the conversation history with a specific agent. " +
        "Returns all messages exchanged with the agent in the current session. " +
        "Useful for reviewing what tasks have been assigned and their responses. " +
        // trinity-enterprise#1844: the calling agent reads this before it calls.
        "An agent's key reads the whole conversation only on its own agent and on an agent of the same owner, other than the system agent, that it may call or that it created. " +
        "On any other agent it gets at most its owner's own conversation, or a refusal; " +
        "while a turn that is not its owner's runs on the calling agent, it gets a refusal or an empty answer; " +
        "a run the calling agent started there stays readable with get_execution_result, unless the agent's key or name has changed since.",
      parameters: z.object({
        agent_name: z
          .string()
          .describe("The name of the agent to get chat history for"),
      }),
      execute: async ({ agent_name }: { agent_name: string }, context: any) => {
        const authContext = requireApiKey ? context?.session : undefined;
        const apiClient = getClient(authContext);
        const history = await apiClient.getChatHistory(agent_name);
        return JSON.stringify(history, null, 2);
      },
    },

    // ========================================================================
    // get_agent_logs - Get container logs for an agent
    // ========================================================================
    getAgentLogs: {
      name: "get_agent_logs",
      description:
        "Get the container logs for an agent. " +
        "Useful for debugging issues, checking startup messages, or monitoring agent activity. " +
        "Returns the most recent log lines from the agent's container. " +
        // trinity-enterprise#1844: the calling agent reads this before it calls.
        "An agent's key may read this only on its own agent and on an agent of the same owner, other than the system agent, that it may call or that it created. " +
        "On any other agent, and while a turn that is not its owner's runs on the calling agent, the platform refuses it.",
      parameters: z.object({
        agent_name: z
          .string()
          .describe("The name of the agent to get logs for"),
        lines: z
          .number()
          .optional()
          .default(100)
          .describe("Number of log lines to retrieve (default: 100)"),
      }),
      execute: async ({
        agent_name,
        lines,
      }: {
        agent_name: string;
        lines?: number;
      }, context: any) => {
        const authContext = requireApiKey ? context?.session : undefined;
        const apiClient = getClient(authContext);
        const logs = await apiClient.getAgentLogs(agent_name, lines || 100);
        return logs;
      },
    },

    // ========================================================================
    // fan_out - Parallel task dispatch and result collection (FANOUT-001)
    // ========================================================================
    fanOut: {
      name: "fan_out",
      description:
        "Fan out N independent tasks to an agent in parallel and collect all results. " +
        "Each task runs as a separate stateless execution with its own fresh context window. " +
        "Results are collected and returned together with per-task status. " +
        "All subtask executions are tracked on the dashboard with full observability. " +
        "\n\n**Use cases:** batch predictions, parallel analysis, ensemble methods, " +
        "any workload that is embarrassingly parallel. " +
        "\n\n**Concurrency:** Controlled by max_concurrency (default 3, max 10). " +
        "Tasks beyond the limit queue internally until a slot frees up. " +
        "\n\n**Timeout:** `timeout_seconds` bounds how long the backend WAITS for the batch, " +
        "not the tasks. Tasks still open at the deadline report status `running` (batch status " +
        "`deadline_exceeded`) and keep running — poll `get_fan_out_result` for their outcome." +
        "\n\n**async_mode:** set `async_mode: true` to get `{fan_out_id, status: 'accepted', total}` " +
        "back immediately and poll `get_fan_out_result(agent_name, fan_out_id)` instead of waiting. " +
        "Match results to your task ids by `task_id`." +
        "\n\n**Gateway timeout (#2670) — READ THIS BEFORE RETRYING.** A fan-out runs " +
        "longer than any single task in it, so this call is the most likely of all the " +
        "dispatch tools to outlive the MCP gateway. When it does, the tool returns " +
        "`{status: 'fan_out_timeout', agent, fan_out_id, execution_ids, task_count, message}` " +
        "instead of results — the batch is STILL RUNNING and nothing was lost. Poll " +
        "`get_fan_out_result(agent_name, fan_out_id)` for the aggregate. " +
        "\n\nThe delegation contract in `chat_with_agent`'s description applies here. " +
        DELEGATION_RULE +
        " An IDENTICAL re-send is deduplicated " +
        "server-side and answers with the same batch, but a REWORDED one derives a " +
        "different idempotency key and dispatches all N tasks a second time — N more " +
        "executions, N more times the cost, against an agent already working.",
      parameters: z.object({
        agent_name: z
          .string()
          .describe("The name of the agent to fan out tasks to (typically yourself)"),
        tasks: z
          .array(
            z.object({
              id: z.string().describe("Unique task identifier (alphanumeric, hyphens, underscores, max 64 chars)"),
              message: z.string().describe("The task message/prompt to execute"),
            })
          )
          .min(1)
          .max(50)
          .describe("Array of tasks to execute in parallel (1-50 tasks)"),
        timeout_seconds: z
          .number()
          .optional()
          .describe(
            "Deadline in seconds for waiting on the fan-out (max: 3600). Reaching it " +
            "does not stop the tasks. If omitted, the backend waits out the whole batch " +
            "(each sub-task is bounded by the target agent's execution_timeout_seconds)."
          ),
        max_concurrency: z
          .number()
          .optional()
          .default(3)
          .describe("Maximum number of tasks to run simultaneously (default: 3, max: 10)"),
        model: z
          .string()
          .optional()
          .describe("Model override for all subtasks — short alias (sonnet, opus, haiku) or a full ID (e.g., 'claude-opus-4-8', 'claude-sonnet-4-6')"),
        system_prompt: z
          .string()
          .optional()
          .describe("System prompt to append for all subtasks"),
        allowed_tools: z
          .array(z.string())
          .optional()
          .describe("Restrict which tools subtasks can use"),
        async_mode: z
          .boolean()
          .optional()
          .describe(
            "Return {fan_out_id, status: 'accepted'} immediately instead of waiting; " +
            "poll get_fan_out_result for the outcome (default: false)"
          ),
        project_id: z
          .string()
          .min(1)
          .max(64)
          .optional()
          .describe(
            "Optional. The project to attribute every subtask to. Omit it: the platform attributes runs from your current turn on its own. " +
            "Refused before anything runs when the platform does not attribute runs to projects or the project does not fit this call."
          ),
      }),
      execute: async (
        {
          agent_name,
          tasks,
          timeout_seconds,
          max_concurrency,
          model,
          system_prompt,
          allowed_tools,
          async_mode,
          project_id,
        }: {
          agent_name: string;
          tasks: Array<{ id: string; message: string }>;
          timeout_seconds?: number;
          max_concurrency?: number;
          model?: string;
          system_prompt?: string;
          allowed_tools?: string[];
          async_mode?: boolean;
          project_id?: string;
        },
        context: any
      ) => {
        const authContext = requireApiKey ? context?.session : undefined;
        const apiClient = getClient(authContext);

        const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);
        if (!accessCheck.allowed) {
          console.log(`[Access Denied] ${authContext?.agentName || authContext?.userId || "unknown"} -> ${agent_name}: ${accessCheck.reason}`);
          return accessDenied(context, {
            error: "Access denied",
            reason: accessCheck.reason,
          });
        }

        const sourceAgent = authContext?.scope === "agent" ? authContext.agentName : undefined;
        const mcpKeyInfo = authContext ? {
          keyId: authContext.keyId,
          keyName: authContext.keyName,
        } : undefined;

        console.log(`[Fan-Out] ${sourceAgent || "user"} -> ${agent_name}: ${tasks.length} tasks (concurrency=${max_concurrency || 3})`);

        // #3944 (the #3296 rule, for fan_out): the turn this fan-out is made
        // from is part of its identity. The same batch from a LATER turn is new
        // work that must run; only a repeat from the same turn (a transport
        // retry) may replay. The turn is the PLATFORM-stamped one (#2392), read
        // from the session as `chat_with_agent` reads it, and scoped to the
        // retry chain's original execution so a scheduler retry replays
        // attempt 1's batch instead of dispatching it again. No turn → nothing
        // appended, so the key is byte-identical to before.
        const session = context?.session as McpAuthContext | undefined;
        const callerTurn =
          session?.executionId && session.executionId !== MANUAL_EXECUTION_ID
            ? session.executionId
            : undefined;
        const turnScope = await delegationTurnScope(
          apiClient,
          session?.scope === "agent" ? session.agentName : undefined,
          callerTurn,
        );

        // RELIABILITY-006 (#525): deterministic key over the whole fan-out so a
        // transport retry replays the original batch instead of re-dispatching.
        const idempotencyKey = deriveMcpIdempotencyKey([
          sourceAgent || authContext?.userId,
          agent_name,
          "fan_out",
          model,
          JSON.stringify(tasks),
          // #2524: an async call's replay snapshot is the ACCEPTED receipt, so
          // a sync call with the same tasks must not share its key.
          ...(async_mode ? ["async"] : []),
          ...(turnScope ? [`turn:${turnScope}`] : []),
          // ent#1105: a different project is a different batch; absent → unchanged.
          ...(project_id ? [`project:${project_id}`] : []),
        ]);

        const response = await apiClient.fanOut(
          agent_name,
          tasks,
          {
            timeout_seconds,
            max_concurrency,
            model,
            system_prompt,
            allowed_tools,
            async_mode,
            ...(project_id ? { project_id } : {}),  // ent#1105
          },
          sourceAgent,
          mcpKeyInfo,
          idempotencyKey
        );

        if (isDepthRefusal(response)) return depthRefusalResult(response, context);
        return fanOutAnswer(response, context);
      },
    },
  };
}

/**
 * ent#1760: a fan-out whose every task failed did not work; one where only some
 * tasks completed, some wait for an approval, some are still running or the
 * batch ran out of time is `unsure`. A task still open at the deadline keeps
 * running and may yet land (#2524), so a batch past its deadline with one task
 * failed and none completed is `unsure`, not a refusal. An accepted (async)
 * batch and a fully completed one are as before.
 */
function fanOutAnswer(response: unknown, context: ToolCallContext | undefined): string {
  const r = (response ?? {}) as {
    status?: unknown; total?: unknown; completed?: unknown; failed?: unknown; pending_approval?: unknown; results?: unknown;
  };
  const n = (v: unknown) => (typeof v === "number" ? v : 0);
  const body = { ...(response as Record<string, unknown>) };
  const rows = Array.isArray(r.results) ? r.results : [];
  const total = typeof r.total === "number" ? r.total : rows.length;
  // Every task is accounted for as failed: nothing landed and nothing still may.
  if (n(r.failed) > 0 && n(r.failed) >= total) return toolFailed(context, body, "fan_out: every task failed");
  if (n(r.failed) > 0 || n(r.pending_approval) > 0 || r.status === "deadline_exceeded" || r.status === "partial" || r.status === "running") {
    return toolUnsure(context, body);
  }
  return JSON.stringify(response, null, 2);
}
