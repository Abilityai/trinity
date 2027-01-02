// Types for Trinity API responses

/**
 * #3242: the ONE platform-reserved approval answer — "none of the offered
 * options; the instruction is in `response_text`". Mirrors `SOMETHING_ELSE` in
 * `src/backend/services/operator_queue_choices.py` and
 * `src/frontend/src/utils/operatorQueue.js` (parity-tested).
 */
export const SOMETHING_ELSE = "(something else)";

/** #2991: `POST /api/agents/{name}/start` — skill delivery rides the response. */
export interface StartAgentResult {
  message: string;
  skills_injection?: string;
  skills_result?: {
    status: string;
    reason?: string | null;
    conflicts?: string[];
    skills?: Record<string, { status: string; code?: string; warnings?: string[] }>;
  };
}

export interface Agent {
  name: string;
  status: string;
  port: number;  // SSH port only - UI no longer exposed externally
  created: string;
  resources: {
    cpu: string;
    memory: string;
  };
  container_id?: string;
  mcp_exposed?: boolean;  // #846 — exposed as a dedicated chat_with_<slug> MCP tool
  // trinity-enterprise#1007: create-time kind from the `trinity.kind` label;
  // null = unknown (never defaulted).
  kind?: "agent" | "deployment" | null;
  // trinity-enterprise#15: present on the create response for a copy-import
  import_snapshot?: {
    source_repo: string;
    source_branch: string;
    head_sha: string;
    file_count: number;
  };
}

export interface AgentConfig {
  name: string;
  base_image?: string;
  resources?: {
    cpu: string;
    memory: string;
  };
  tools?: string[];
  mcp_servers?: string[];
  custom_instructions?: string;
  port?: number;  // SSH port - ui_port removed for security
  template?: string;
  // trinity-enterprise#1383: omitted = the instance default runtime.
  runtime?: string;
  runtime_model?: string;
  source_branch?: string;  // Branch to track (default: main). Can also use github:owner/repo@branch syntax.
  // trinity-enterprise#15: GitHub-repo import intent ("copy" | "clone" | "fork").
  import_intent?: string;
  // trinity-enterprise#93 / #1007: fork-to-own. No github_pat over MCP — tool
  // args land in transcripts; the backend uses the caller's saved token.
  fork_to_own?: {
    destination_repo: string;
    private?: boolean;
  };
  // trinity-enterprise#69: ephemeral "ghost" agent budget — at least one of
  // max_executions/ttl_seconds; entitlement-gated at the backend.
  ephemeral?: {
    max_executions?: number;
    ttl_seconds?: number;
  };
}

export interface ChatResponse {
  response: string;
  timestamp: string;
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  timestamp: string;
}

export interface Template {
  id: string;
  display_name: string;
  description: string;
  mcp_servers: string[];
  resources: {
    cpu: string;
    memory: string;
  };
}

export interface TokenResponse {
  /** Absent when a second factor is pending (#2322) — always check before use. */
  access_token?: string;
  token_type?: string;
  mfa_required?: boolean;
  challenge_token?: string;
}

// Agent-to-Agent Collaboration Types

/**
 * MCP Authentication Context
 * Extends Record<string, unknown> to satisfy FastMCP's session type requirements
 */
export interface McpAuthContext extends Record<string, unknown> {
  userId: string;        // Username of the key owner ("anonymous" pre-login, #848)
  userEmail?: string;    // Email of the key owner
  keyId?: string;        // MCP API key ID (AUDIT-001: for execution origin tracking)
  keyName: string;       // Name of the MCP API key
  agentName?: string;    // Agent name if scope is 'agent', 'system', or 'connector'
  // user=human, agent=regular agent, system=bypasses all permissions,
  // connector=end-user consumption key bound to one agent (ent#46),
  // anonymous=keyless pre-login session that may only call the inline-auth
  // tools until verify_login upgrades it (#848),
  // portal_delegate=trusted issuer that exchanges an end-user email for a portal
  // session and nothing else (ent#163).
  // ops / ops_write=bounded machine credentials for ops tooling (#2323 reads,
  // #3180 writes); neither is in OPERATOR_SCOPES, so neither gets MCP tools.
  //
  // #1854: `portal_delegate` was missing here, so a fifth live value arrived as
  // a runtime string outside the declared union — the backend column is
  // free-text with no CHECK constraint, and every scope check in this codebase
  // is an equality test, so an unlisted value silently falls through to the
  // "user-scoped keys see all accessible agents" branch. Keep this union
  // exhaustive against `mcp_api_keys.scope`; anything not listed must be
  // treated as least-privileged, never as `user`.
  scope: "user" | "agent" | "system" | "connector" | "portal_delegate" | "anonymous" | "ops" | "ops_write" | "oauth";
  // Populated for EVERY key scope, and it is the key OWNER's role: an
  // agent-scoped key owned by an admin has `userRole === "admin"`. Never read
  // it without first checking the scope allowlist.
  userRole?: string;     // Role of the key owner ("admin", "creator", "user") — set from /api/mcp/validate
  mcpApiKey?: string;    // The actual MCP API key (for user-scoped requests to Trinity backend)
  // #2392: X-Trinity-Execution-Id of THIS request (turn id or "manual"); wins over an agent-supplied execution_id.
  executionId?: string;

  // --- abilityai/trinity-enterprise#1859: the core tool list ---------------
  /** "core" when the backend's key check says this agent key gets the core list and the finder. */
  toolList?: "core";
  /** The agent's denied Trinity tools, bare names, from the backend's key check (`*` = all). */
  deniedTools?: string[];
  /** The same, as the agent's container enforces them (the agent server's header). */
  agentDeniedTools?: string[];

  // --- #848 inline email auth (anonymous scope only) ---------------------
  // Mutated IN PLACE by verify_login. FastMCP hands every tool the same auth
  // object by reference, so an in-place upgrade is observed by all subsequent
  // calls on the session without any library support. The session's advertised
  // advertised tool list is deliberately NOT keyed on login state — behaviour
  // flips, visibility does not. (FastMCP does re-filter live sessions; a
  // login-keyed gate would just flip at reconciler timing. See server.ts.)
  /** Set once the OTP is verified. Absent ⇒ still pre-login. */
  verifiedEmail?: string;
  /** Email awaiting a code, set by request_login. Not proof of anything. */
  pendingEmail?: string;
  /** Opaque per-session id, for correlating rate limits and audit rows. */
  sessionId?: string;
  /**
   * Agent names this verified email may reach, as resolved by the backend at
   * verify time. Used only to pick a default and to give a helpful error when
   * several are available — it is NOT the authorization boundary. The backend
   * re-gates every call on `email_has_agent_access`, so a stale or tampered
   * list here cannot widen access.
   */
  agents?: string[];
}

export interface AgentAccessInfo {
  name: string;
  owner: string;         // Owner username
  is_shared: boolean;    // Whether agent is shared
}

export interface AgentAccessCheckResult {
  allowed: boolean;
  reason?: string;       // Denial reason if not allowed
}

/**
 * #2807: the outcome a tool RETURNED rather than threw, stamped on the
 * per-call tool context and read by the audit wrapper after `execute` — the
 * same seam #905 uses for `requestId`. Either kind makes the row
 * `success: false` with `error: reason`.
 *
 * - `denied`: an AUTHORIZATION refusal, by the MCP gate or by the backend.
 *   Stamped by `access.ts::accessDenied`; the row also says `denied: true`.
 * - `failed` (#4026): any other failure the tool returned instead of throwing:
 *   an operational refusal (a 409 blocker, a 503 retryable), a route this
 *   build lacks, a rejected request, a lost connection. Stamped by
 *   `audit.ts::toolFailed`; the row carries no `denied` key.
 */
export interface ToolOutcome {
  kind: "denied" | "failed";
  /**
   * What the AUDIT row records as `error`. `toolFailed` never stamps an empty
   * `failed` reason (an empty `error` is dropped from the row); `accessDenied`
   * records the reason it is given, as it always has.
   */
  reason: string;
  /** #4250: a `failed` call that may still have made its change. Marked `unsure` on the result. */
  unknown?: true;
}

/**
 * The backend's `LoopStatusResponse` (routers/loops.py), as far as the MCP
 * layer relies on it. `agent_name` is the field the loop-id tools gate on
 * (ent#628): a loop is addressed by id, so the agent it belongs to is only
 * known after the resolve. Everything else is passed through untouched.
 */
export interface LoopStatus {
  loop_id: string;
  agent_name: string;
  status: string;
  [key: string]: unknown;
}

// Agent Template Info Types

export interface AgentCommand {
  name: string;
  description: string;
}

export interface AgentTemplateInfo {
  has_template: boolean;
  agent_name: string;
  name?: string;
  display_name?: string;
  tagline?: string;
  description?: string;
  version?: string;
  author?: string;
  resources?: {
    cpu?: string;
    memory?: string;
  };
  capabilities?: string[];
  commands?: AgentCommand[];
  mcp_servers?: string[];
  sub_agents?: string[];
  platforms?: string[];
  tools?: string[];
  skills?: string[];
  use_cases?: string[];
  status?: "running" | "stopped";
  /**
   * ent#1102: whether a delegated run's ending wakes this agent, and which
   * layer decided — the standing policy behind a receipt's `wake` field.
   * `source`: "agent" (the owner's own tri-state), "legacy_resume" (ent#329's
   * pre-tri-state opt-in), "instance" (the instance default), "unreadable"
   * (fail-closed: the flag could not be read, so no turn is spent) or
   * "no_owner" (no live ownership row — nobody to bill, so no turn is spent).
   */
  wake_on_ending?: {
    effective: boolean;
    source: "agent" | "legacy_resume" | "instance" | "unreadable" | "no_owner";
  };
}

// SSH Access Types

export interface SshConnectionInfo {
  command: string;
  host: string;
  port: number;
  user: string;
  // trinity-enterprise#1168: the host interface Docker publishes this agent's
  // SSH port on ("0.0.0.0" = every interface; null when unknown).
  bind_address?: string | null;
}

export interface SshAccessResponse {
  status: string;
  agent: string;
  auth_method: "key";  // #1615: password auth removed
  connection: SshConnectionInfo;
  expires_at: string;
  expires_in_hours: number;
  // trinity-enterprise#1168: always present (possibly empty) — e.g. "bound to
  // loopback, jump through the host" or "recreate to apply the binding".
  warnings?: string[];
  instructions: string[];
}

// Schedule Management Types

export interface Schedule {
  id: string;
  agent_name: string;
  name: string;
  cron_expression: string;
  message: string;
  enabled: boolean;
  timezone: string;
  description?: string;
  created_at: string;
  updated_at: string;
  last_run_at?: string;
  next_run_at?: string;
  timeout_seconds: number;
  allowed_tools?: string[];
  model?: string;
  // Validation configuration (VALIDATE-001). The backend has returned these
  // on every read since the feature landed; they were missing from the write
  // surface only. #2759
  validation_enabled?: boolean;
  validation_prompt?: string;
  validation_timeout_seconds?: number;
  // ent#498: deliver this schedule's output into that person's Workspace
  // conversation with the agent. Absent = no delivery.
  deliver_to_workspace_email?: string;
  // #4281: the tier this schedule's runs get, computed live from its creator.
  // `shared_person` runs have no shell and no owner-added tools; `seat` runs
  // have the creator's seat access (trinity-enterprise#1623); null means the
  // backend could not compute it (never a guessed "owner").
  runs_as?: "owner" | "seat" | "shared_person" | null;
  runs_as_reason?: { code: string; message: string } | null;
  created_by_you?: boolean;
  // The creator's display name, else username: only for the agent's owner
  // tier and for an agent key that is not acting for a shared person.
  created_by?: string | null;
  // trinity-enterprise#1623: beside `created_by`, whether that creator can
  // still open the agent; false = the schedule does not run. Null = not told.
  created_by_has_access?: boolean | null;
  // #4902: whether this schedule will fire, and when not, why — never true
  // for a schedule held by a fixed, readable reason. `next_run_at` is null
  // whenever `will_fire` is not true. `will_fire` null = not computed.
  will_fire?: boolean | null;
  held_by?: ScheduleHeldBy | null;
  will_fire_reason?: string | null;
}

/** What holds a schedule, in the order a cron fire meets it (#4902). */
export type ScheduleHeldBy =
  | "schedule_disabled"
  | "autonomy_off"
  | "sync_frozen"
  | "workspace_unreachable"
  | "agent_stopped";

export interface ScheduleCreate {
  name: string;
  cron_expression: string;
  message: string;
  timezone?: string;
  description?: string;
  enabled?: boolean;
  timeout_seconds?: number;
  allowed_tools?: string[];
  model?: string;
  // RETRY-001: Retry configuration
  max_retries?: number;
  retry_delay_seconds?: number;
  // VALIDATE-001: Post-execution validation configuration
  validation_enabled?: boolean;
  validation_prompt?: string;
  validation_timeout_seconds?: number;
  // ent#498: deliver this schedule's output into that person's Workspace
  // conversation with the agent. Absent = no delivery.
  deliver_to_workspace_email?: string;
}

export interface ScheduleUpdate {
  name?: string;
  cron_expression?: string;
  message?: string;
  timezone?: string;
  description?: string;
  enabled?: boolean;
  timeout_seconds?: number;
  allowed_tools?: string[];
  model?: string;
  // RETRY-001: Retry configuration
  max_retries?: number;
  retry_delay_seconds?: number;
  // VALIDATE-001: Post-execution validation configuration
  validation_enabled?: boolean;
  validation_prompt?: string;
  validation_timeout_seconds?: number;
  // ent#498: `null` CLEARS the delivery target (the handler uses exclude_unset,
  // so omitting keeps it) — hence nullable here and not merely optional.
  deliver_to_workspace_email?: string | null;
}

export interface ScheduleExecution {
  id: string;
  schedule_id: string;
  agent_name: string;
  status: "pending" | "running" | "success" | "failed" | "cancelled" | "skipped" | "pending_retry";
  started_at: string;
  completed_at?: string;
  duration_ms?: number;
  message: string;
  response?: string;
  error?: string;
  // Backend `routers/chat.py` also emits "agent" (agent-to-agent), "chat"
  // (web UI), "task" (parallel task), "fan_out", etc. Widen to string so
  // the TS surface tolerates the full set without lagging behind the backend.
  triggered_by: string;
  context_used?: number;
  context_max?: number;
  cost?: number;
  tool_calls?: string;
  execution_log?: string;
  model_used?: string;
  claude_session_id?: string;
  // #2958: JSON array of auto-compaction events ({trigger, pre_tokens,
  // post_tokens, duration_ms, timestamp}); null when the turn did not compact.
  compact_metadata?: string | null;
  // #4281: JSON object; `restricted_turn` is set on a run held to a shared
  // person's access by the schedule that started it.
  turn_integrity?: string | null;
  source_agent_name?: string;
  source_user_email?: string;
  // AUDIT-001: MCP key origin tracking — used by #914 chat-timeout
  // recovery to scope the executions lookup to the calling key.
  source_mcp_key_id?: string;
  source_mcp_key_name?: string;
  // FANOUT-001: the batch this subtask belongs to. Written on every row of a
  // fan-out at dispatch, which is what makes #2670's gateway-timeout receipt
  // resolvable — one id shared by N rows, so finding ANY row finds the batch.
  fan_out_id?: string;
  // RETRY-001: Retry tracking
  attempt_number?: number;
  retry_of_execution_id?: string;
  retry_scheduled_at?: string;
  // ent#1105: the project an edition attributed this run to — present only
  // when the reader may see that project; absent otherwise.
  project_id?: string | null;
}

/** The aggregated result a completed `POST /fan-out` returns. */
export interface FanOutDispatchResult {
  fan_out_id: string;
  status: string;
  total: number;
  completed: number;
  failed: number;
  results: Array<{
    id: string;
    status: string;
    response?: string;
    error?: string;
    error_code?: string;
    execution_id?: string;
    cost?: number;
    context_used?: number;
    duration_ms?: number;
  }>;
}

/**
 * #2670: what a `fan_out` call answers with when the MCP server aborts its own
 * fetch before the gateway does. The batch keeps running; this is what to poll.
 *
 * `fan_out_id` rather than `execution_id` — the #914/#2661 receipts name one
 * row, and a batch is N rows sharing one id, so the aggregate is the only thing
 * a single id can honestly point at.
 */
export interface FanOutTimeoutReceipt {
  status: "fan_out_timeout";
  agent: string;
  fan_out_id: string;
  /** The subtask rows found at abort time. May be a SUBSET — a slot-starved
   *  subtask has no row yet — so it is evidence, never a manifest. */
  execution_ids: string[];
  task_count: number;
  message: string;
}

/** #2670: one fan-out batch read back from its execution rows. */
export interface FanOutBatchStatus {
  agent_name: string;
  fan_out_id: string;
  /** `running` while any subtask can still change; then `completed` | `partial` | `failed`. */
  status: string;
  total: number;
  completed: number;
  failed: number;
  running: number;
  results: Array<{
    execution_id: string;
    /** The caller's own task id (#2524); absent on rows written before it was persisted. */
    task_id?: string;
    /** The EXECUTION status verbatim (`queued`/`running`/`success`/…), not the
     * dispatch response's two-value `completed`/`failed` pair — a live batch has
     * to distinguish "waiting for a slot" from "running". */
    status: string;
    message?: string;
    response?: string;
    error?: string;
    cost?: number;
    context_used?: number;
    duration_ms?: number;
    model_used?: string;
    started_at?: string;
    completed_at?: string;
  }>;
}

// Execution Query Types (MCP-007)

export interface ActivityTimelineResponse {
  count: number;
  start_time?: string;
  end_time?: string;
  activity_types?: string[];
  activities: ActivityEntry[];
}

export interface ActivityEntry {
  id: string;
  agent_name: string;
  activity_type: string;
  activity_state: string;
  started_at: string;
  completed_at?: string;
  duration_ms?: number;
  triggered_by: string;
  details?: string;
  error?: string;
}

export interface ScheduleToggleResult {
  status: "enabled" | "disabled";
  schedule_id: string;
  schedule_name?: string;
  next_run_at?: string | null;
  // #4902: whether this schedule will fire, and when not, why — never true
  // for a schedule held by a fixed, readable reason. `next_run_at` is null
  // whenever `will_fire` is not true. `will_fire` null = not computed.
  will_fire?: boolean | null;
  held_by?: ScheduleHeldBy | null;
  will_fire_reason?: string | null;
}

/** GET/PUT /api/agents/{name}/autonomy (#4902). */
export interface AgentAutonomyStatus {
  agent_name: string;
  autonomy_enabled: boolean;
  total_schedules: number;
  enabled_schedules: number;
  status?: string;
  message?: string;
}

/** One run limit: its value and where it came from (trinity-enterprise#1512). */
export interface RunLimitValue {
  value: number;
  /** `default` (unset), `declared` (a template or manifest wrote it) or `set_by_hand`. */
  source: "default" | "declared" | "set_by_hand";
}

/** An agent's run limits as GET /guardrails and PUT /run-limits answer them (trinity-enterprise#1512). */
export interface AgentRunLimits {
  limits: {
    max_turns_task: RunLimitValue;
    max_turns_chat: RunLimitValue;
    execution_timeout_sec: RunLimitValue;
  };
  runtime: string;
  /** False on Gemini and Codex: turn limits are stored but not enforced; the time limit still is. */
  turn_limit_enforced: boolean;
  note: string | null;
}

/** The limits a set call names; any omitted one is left as it is. */
export interface AgentRunLimitsUpdate {
  max_turns_task?: number;
  max_turns_chat?: number;
  execution_timeout_sec?: number;
}

export interface AgentRunLimitsSetResult {
  agent_name: string;
  message: string;
  restart_required: boolean;
  /** Each turn limit raised to the platform default: the value asked for and the value applied. */
  raised: Array<{ field: string; declared: number; applied: number }>;
  run_limits: AgentRunLimits;
}

export interface ScheduleTriggerResult {
  status: "triggered";
  schedule_id: string;
  // #1968: optional, and that is the honest declaration. This was typed as a
  // required `string` while the backend never sent the field at all — which is
  // precisely why the compiler stayed happy while every trigger interpolated
  // `undefined` into its success message. A current backend fills it in; an
  // older one still omits it, so callers must check rather than trust the type.
  execution_id?: string;
  message?: string;
}

// Subscription Management Types (SUB-001)

export interface Subscription {
  id: string;
  name: string;
  subscription_type?: string;
  rate_limit_tier?: string;
  owner_id: number;
  owner_email?: string;
  created_at: string;
  updated_at: string;
  agent_count: number;
}

export interface SubscriptionWithAgents extends Subscription {
  agents: string[];
}

export interface AgentAuthStatus {
  agent_name: string;
  auth_mode: "subscription" | "managed" | "api_key" | "not_configured";
  subscription_name?: string;
  subscription_id?: string;
  has_api_key: boolean;
}

// Operator Queue Types (OPS-001, #1101)

export interface OperatorQueueItem {
  id: string;
  agent_name: string;
  type: string;                       // alert | question | approval
  status: string;                     // pending | responded | acknowledged | expired | cancelled
  priority: string;                   // critical | high | medium | low
  title: string;
  question: string;
  options?: string | null;            // JSON array string (approval choices)
  context?: string | null;            // JSON metadata string
  execution_id?: string | null;
  created_at: string;
  expires_at?: string | null;
  response?: string | null;
  response_text?: string | null;
  // A person's identity — withheld from agent, system and other machine keys
  // (trinity-enterprise#715), as are `addressed_to_email`, `disposed_by_email`
  // and `resolved_to`. Only a person's JWT or user-scoped key reads them.
  responded_by_id?: string | null;
  responded_by_email?: string | null;
  responded_at?: string | null;
  acknowledged_at?: string | null;
  // trinity-enterprise#611 — how the ask ended (NULL on a row that ended before
  // the ledger: read `status`).
  disposition?: string | null;        // answered | cancelled | dismissed | expired
  disposed_at?: string | null;
  disposed_by?: string | null;        // person | timeout | platform (#3246) | agent (#3247: replaced its own ask)
  disposition_reason?: string | null; // the operator's optional cancel reason, or the platform's (condition_cleared | superseded), or the clock's outcome_unknown (an expired approval the platform did not hold, trinity-enterprise#844)
}

/**
 * An agent's own ask, read back by the request_id it chose
 * (GET /api/agents/{name}/operator-queue/{request_id}, trinity-enterprise#611).
 * A redacted projection: never a person's email.
 */
export interface OperatorQueueAskReadback {
  id: string;
  request_id: string;
  agent_name: string;
  type: string;
  priority: string;
  status: string;
  title: string;
  question: string;
  options?: unknown;
  created_at: string;
  expires_at?: string | null;
  response?: string | null;
  response_text?: string | null;
  responded_at?: string | null;
  disposition?: string | null;
  disposed_at?: string | null;
  disposed_by?: string | null;
  disposition_reason?: string | null;
  raised_by?: string | null;
  channel?: string | null;
  to_role?: string | null;
  proposal?: unknown;
  supersedes_expired?: string | null;
  replaces?: string | null;      // #3247: the ask this one replaced (request_id on get_my_ask)
  replaced_by?: string | null;   // #3247: the ask that replaced this one
  agent_ending?: "replaced" | "withdrawn" | null;  // trinity-enterprise#901: which ending the agent authored
}

/**
 * trinity-enterprise#901: the body of an agent withdrawing one of its own
 * pending asks (POST /api/agents/{name}/operator-queue/{request_id}/withdraw).
 * The backend refuses any other key (`extra="forbid"`).
 */
export interface OperatorAskWithdraw {
  reason: string;
}

/**
 * trinity-enterprise#611: an ask an agent raises as itself
 * (POST /api/agents/{name}/operator-queue). The backend validates every field
 * and names each refusal; this is the wire shape only.
 */
export interface OperatorAskCreate {
  request_id: string;
  title: string;
  question?: string;
  type?: "approval" | "question" | "alert" | "credential";   // credential: trinity-enterprise#1066, raised by ask_for_credential only
  priority?: "critical" | "high" | "medium" | "low";
  options?: string[];
  context?: Record<string, unknown> | null;
  proposal?: Record<string, unknown> | null;
  to?: "primary" | "approver" | "viewer" | "operator" | "project" | `role:${string}`;   // trinity-enterprise#1007: or a canon role id; ent#1134: or the turn's project
  expires_at?: string;
  supersedes_expired?: string;
  replaces?: string;   // #3247: request_id of one of the agent's own PENDING asks
}

/**
 * trinity-enterprise#611: the receipt a raise returns. It names the ROLE the
 * ask went to, never a person's email. `differs` is present on a replay only.
 */
export interface OperatorAskReceipt {
  status: "created" | "replayed" | "withdrawn";   // withdrawn: trinity-enterprise#901
  id: string;
  request_id: string;
  raised_by: "agent" | "gate" | null;   // null: a replay of a row older than the column
  channel: string;
  type: string;
  to_role: string;
  resolved: boolean;
  ask_status: string;
  disposition?: string | null;
  disposed_at?: string | null;
  expires_at?: string | null;
  wakes_on_ending: boolean;
  supersedes_expired?: string | null;
  replaces?: string | null;      // #3247: request_id of the ask this one replaced
  replaced_by?: string | null;   // #3247: request_id of the ask that replaced this one
  disposed_by?: string | null;
  agent_ending?: "replaced" | "withdrawn" | null;  // trinity-enterprise#901
  // abilityai/trinity-enterprise#1108 AC #4: the answer wake's status — `pending`
  // (answered, the agent was not running; its next start delivers it) | `owed`
  // (ent#1135: the wake is being delivered) | `woken` | null (no wake owed). On a
  // `created` receipt it is null; a replay carries it.
  wake_state?: "pending" | "owed" | "woken" | null;
  // trinity-enterprise#1109: where a credential lands when that is not the
  // asking agent — the agent and the host, never the key's variable name.
  credential_destination?: { agent_name: string; host: string } | null;
  differs?: string[];
}

export interface OperatorQueueListResponse {
  items: OperatorQueueItem[];
  count: number;
  // trinity-enterprise#815 — optional because an older backend omits them
  // (the tool then reports null + a warning); null when not verified.
  total?: number | null;
  has_more?: boolean | null;
  next_offset?: number | null;
  next_cursor?: string | null;
  warnings?: string[];
}

// Agent compatibility validation (#668)

export interface CompatibilityCheck {
  check_id: string;
  category: string;
  severity: string; // "hard" | "soft" | "info"
  type: string; // "static" | "ai"
  status: string; // "pass" | "fail" | "skipped"
  message: string;
  auto_fixable: boolean;
  explanation?: string | null;
  confidence?: number | null;
  detail?: Record<string, unknown> | null;
  skip_reason?: string | null;
}

export interface CompatibilityReport {
  agent_name: string;
  container_running: boolean;
  overall_status: string; // "compatible" | "issues" | "unavailable"
  runtime?: string | null;
  checks: CompatibilityCheck[];
  hard_count: number;
  soft_count: number;
  info_count: number;
  ai_ran_at?: string | null;
  static_ran_at?: string | null;
  message?: string | null;
}

// Agent workspace file browser (#919 — agent-pipeline introspection reads
// these via the existing GET /api/agents/{name}/files surface).

/**
 * One node in the recursive file tree returned by
 * `GET /api/agents/{name}/files`. Directories carry `children`; files carry
 * `size`. `path` is relative to `/home/developer`; `modified` is an ISO-8601
 * mtime string (used as the tie-breaker for latest-instance selection).
 */
export interface AgentFileNode {
  name: string;
  path: string;
  type: "file" | "directory";
  size?: number;
  modified?: string;
  children?: AgentFileNode[];
  file_count?: number;
}

export interface AgentFileTreeResponse {
  base_path: string;
  requested_path: string;
  tree: AgentFileNode[];
  total_files: number;
  show_hidden: boolean;
}

/**
 * Agent report metadata — the list-response shape (#918/#1538). Deliberately
 * carries NO `payload`: list is metadata, detail fetches the body, mirroring the
 * REST split so a broad listing can't dump every report's contents.
 */
export interface ReportSummary {
  id: string;
  agent_name: string;
  report_type: string;
  title: string;
  display_hint?: string | null;
  schema_version?: number;
  period_start?: string | null;
  period_end?: string | null;
  created_at: string;
}

// ---------------------------------------------------------------------------
// Execution search (enterprise `execution_search`, abilityai/trinity-enterprise#653)
// ---------------------------------------------------------------------------

export type ExecutionSearchField = "message" | "response" | "error";

export type ExecutionSearchMode = "substring" | "regex";

export interface ExecutionSearchParams {
  query: string;
  mode?: ExecutionSearchMode;
  agents?: string[];
  fields?: ExecutionSearchField[];
  status?: string;
  triggered_by?: string;
  hours?: number;
  limit?: number;
  offset?: number;
  context?: number;
}

export interface ExecutionSearchMatch {
  field: ExecutionSearchField;
  excerpt: string;
}

export interface ExecutionSearchHit {
  id: string;
  agent_name: string;
  status: string | null;
  started_at: string | null;
  completed_at: string | null;
  duration_ms: number | null;
  triggered_by: string | null;
  message: string;
  matches: ExecutionSearchMatch[];
}

export interface ExecutionSearchResult {
  query: string;
  mode: ExecutionSearchMode;
  fields: ExecutionSearchField[];
  hours: number;
  count: number;
  hits: ExecutionSearchHit[];
}
