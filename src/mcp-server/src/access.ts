/**
 * Agent-access policy for the MCP tool surface (abilityai/trinity-enterprise#628).
 *
 * Before this module, "does this tool check the caller's permission edge?" was a
 * discipline: `checkAgentAccess` was called inside each tool's `execute` by
 * whoever remembered, in ten spellings across nine modules, and the tool added
 * last (`run_agent_loop`) called nothing — so an agent-scoped key could start a
 * loop on any same-owner sibling with no `agent_permissions` edge. Same class as
 * the admin gate before #1890: five patched call sites meant the GATE was wrong.
 *
 * This module makes it a mechanism with three parts:
 *
 *   1. `checkAgentEdge` — ONE implementation of the agent-scope rule (P-02):
 *      system bypasses; an agent key reaches itself and its permitted targets;
 *      a user key is passed through because the backend already scopes it; any
 *      other scope is denied (an allowlist, #2323 — never a fallthrough).
 *   2. `TOOL_ACCESS_POLICY` — every registered tool declares how it treats an
 *      agent target: `enforce` (gated here, at registration), `in-tool` (the
 *      tool resolves its target itself and gates it), `baselined` (ungated at
 *      the MCP layer; the entry names who holds the line), or `none` (no agent
 *      target). The table IS the audit ent#628 asked for, reviewed in code.
 *   3. `policyFor` — consulted by `server.ts` for every tool it registers. A
 *      tool with no row, an `enforce` row naming a parameter the tool does not
 *      declare, or a `none` row on a tool whose parameters name an agent, throws
 *      at startup. A tool added tomorrow cannot register without a row.
 *   4. `accessDenied` — the ONE serialiser for a returned denial (#2807). It
 *      stamps the per-call context so `withAudit` records the refusal; a deny
 *      site that serialises its own envelope fails `audit-denial.test.ts`.
 *
 * Not the only fence. Since abilityai/trinity-enterprise#629 the backend narrows
 * an agent key itself (`dependencies.agent_may_reach`): it reaches itself, the
 * agents it holds an edge to, and the agents it spawned — and only itself and
 * its spawned agents for owner-level routes — and never past what the agent's
 * owner can open (trinity#4577: the `/reach` answer this layer reads carries
 * the same owner bound, so the fence and the backend agree). This table is the
 * first fence and the readable refusal; the backend is the one that holds.
 *
 * Leaf module: imports `client.js` and `types.js` only.
 */

import { TrinityClient } from "./client.js";
import type { AgentAccessCheckResult, McpAuthContext, ToolOutcome } from "./types.js";

// ---------------------------------------------------------------------------
// Client resolution (moved from tools/chat.ts so the wrapper below and the
// tools share one implementation)
// ---------------------------------------------------------------------------

/**
 * Resolve the Trinity client for a request.
 * When requireApiKey is true, REQUIRES the MCP API key from the auth context.
 * When requireApiKey is false, uses the base client (backward compatibility).
 */
export function resolveClient(
  baseClient: TrinityClient,
  requireApiKey: boolean,
  authContext?: McpAuthContext
): TrinityClient {
  if (requireApiKey) {
    if (!authContext?.mcpApiKey) {
      throw new Error("MCP API key authentication required but no API key found in request context");
    }
    const userClient = new TrinityClient(baseClient.getBaseUrl());
    userClient.setToken(authContext.mcpApiKey);
    return userClient;
  }
  return baseClient;
}

// ---------------------------------------------------------------------------
// The gate
// ---------------------------------------------------------------------------

/** The #186 shape: one reason for "does not exist" and "not yours", no owner. */
export function uniformDenial(targetAgentName: string): AgentAccessCheckResult {
  return { allowed: false, reason: `Agent '${targetAgentName}' not found or not accessible` };
}

// ---------------------------------------------------------------------------
// The one serialiser for a returned denial (#2807)
// ---------------------------------------------------------------------------

/**
 * The subset of the tool-call context `accessDenied` writes. `session?` is
 * listed so the `{ session?: McpAuthContext }` object every tool already types
 * its context as passes TypeScript's weak-type check; the wrapper's fuller
 * `ToolCallContext` (audit.ts) is structurally a superset.
 */
export interface DenyCallContext {
  session?: McpAuthContext;
  outcome?: ToolOutcome;
}

/**
 * Serialise a denial envelope AND record that this call was refused.
 *
 * Every gate on this surface RETURNS its denial — the JSON the caller reads is
 * the contract (agents parse it), so throwing was never an option — but
 * `withAudit` labels a call by throw/no-throw, so a returned denial used to be
 * audited as `success: true` (#2807). The fix is a stamp: this helper writes
 * `context.outcome = { kind: "denied", reason }` on the PER-CALL context object
 * (FastMCP builds one per `execute`; #905 already stamps `requestId` there) and
 * the wrapper reads it after `execute`. The envelope is serialised exactly as
 * before — same keys, same order, same `null, 2` — so nothing a caller parses
 * changes.
 *
 * `auditReason` is for compound denials whose caller-facing reason is
 * deliberately uniform (`Loop '<id>' not found or not accessible`, `Report not
 * found`): the operator's admin-only row may carry the internal reason the site
 * already logs. Never stamp `context.session` — that object is shared by every
 * call on the session (`verify_login` relies on it).
 */
export function accessDenied(
  context: DenyCallContext | undefined,
  envelope: Record<string, unknown>,
  auditReason?: string
): string {
  if (context) {
    const reason =
      auditReason ??
      (typeof envelope.reason === "string" ? envelope.reason : undefined) ??
      (typeof envelope.error === "string" ? envelope.error : undefined) ??
      "Access denied";
    context.outcome = { kind: "denied", reason };
  }
  return JSON.stringify(envelope, null, 2);
}

/**
 * The agent-scope permission edge (P-02), decided at the MCP layer.
 *
 * - no auth context → allowed (dev mode installs no `authenticate`; the backend gates)
 * - `system` → allowed (Phase 11.1: the system agent talks to everyone)
 * - `agent` → itself, or a target with an `agent_permissions` edge from it or
 *   that it spawned, which the agent's owner can open
 *   (`GET /api/agents/{caller}/reach/{target}`, decided from the database and
 *   read FAIL-CLOSED: any error is "not reachable", ent#629, trinity#4577). The
 *   refusal is the same whether `/reach` said no or failed, so it does not tell
 *   a missing agent from one the caller cannot reach (#186). A key row with no
 *   agent name is denied, not promoted to the user rule.
 * - `user` → allowed HERE: the backend already scopes a user key to what its
 *   owner can access (`AuthorizedAgent*` / `assert_agent_access`), and it does so
 *   by ROLE and per-user grant, which this layer cannot see (#2824).
 * - anything else → denied. `mcp_api_keys.scope` is free text; a scope nobody
 *   has invented yet is least-privileged, never `user` (#2323, types.ts).
 */
export async function checkAgentEdge(
  client: TrinityClient,
  authContext: McpAuthContext | undefined,
  targetAgentName: string
): Promise<AgentAccessCheckResult> {
  if (!authContext) {
    return { allowed: true };
  }
  if (authContext.scope === "system") {
    console.log(`[System Agent Access] ${authContext.agentName || "system"} -> ${targetAgentName} (bypassing permissions)`);
    return { allowed: true };
  }
  if (authContext.scope === "agent") {
    const callerAgentName = authContext.agentName;
    if (!callerAgentName) {
      return uniformDenial(targetAgentName);
    }
    if (callerAgentName === targetAgentName) {
      return { allowed: true };
    }
    if (await client.isAgentPermitted(callerAgentName, targetAgentName)) {
      return { allowed: true };
    }
    return {
      allowed: false,
      reason:
        `Permission denied: Agent '${callerAgentName}' is not permitted to communicate with '${targetAgentName}'. ` +
        `Ask an operator to check this agent's permission to call '${targetAgentName}' and its owner's access to ` +
        `'${targetAgentName}'. A missing agent and one you cannot reach get the same answer.`,
    };
  }
  if (authContext.scope === "user") {
    return { allowed: true };
  }
  return uniformDenial(targetAgentName);
}

// ---------------------------------------------------------------------------
// Who may SEE a human-only tool (the #3435 shape, one home since
// abilityai/trinity-enterprise#719)
// ---------------------------------------------------------------------------

/**
 * The human-only rule a tool's backend route follows, and the key scopes that
 * rule admits. A tool is listed to exactly those scopes, so no key is shown a
 * tool that its scope can never call (#3435). Visibility is decided by scope
 * alone: within a listed scope the route still decides who passes (the agent's
 * owner, the room's moderator, the admin role), so a key that is listed a tool
 * can still be refused by it for who it is.
 *
 *   - `person`      — the PERSON rule (`require_person`, or
 *                     `is_person_principal` inline): a signed-in session or the
 *                     person's own `user`-scoped key. Listed to `user` keys.
 *   - `interactive` — `require_interactive`: a signed-in session only (a route
 *                     that binds a credential). Listed to no key.
 *   - `admin`       — `require_admin` on a human-only admin read. Listed to
 *                     `user` and `system` keys; the backend admits an
 *                     administrator only, so a non-admin's `user` key is shown
 *                     the tool and refused.
 *
 * An ALLOW-list over `mcp_api_keys.scope`, which is free text (#848, #2323): a
 * context with an unknown scope, a non-string scope or no scope, and a missing
 * auth context, are all refused. A validated key whose row carries no scope
 * never reaches this predicate scope-less: `server.ts` authenticate maps it to
 * `user`, the same default the backend applies to that key (the column's
 * `DEFAULT 'user'`, `dependencies.py` `scope or "user"`), so its listing still
 * equals what the route admits. FastMCP consults `canAccess` only when an auth
 * context exists, so the keyless dev mode (`MCP_REQUIRE_API_KEY=false`) still
 * lists every tool.
 */
export type HumanOnlyRule = "person" | "interactive" | "admin";

const HUMAN_ONLY_TOOL_SCOPES: Readonly<Record<HumanOnlyRule, ReadonlySet<string>>> = {
  person: new Set(["user"]),
  interactive: new Set(),
  admin: new Set(["user", "system"]),
};

/** The `canAccess` predicate for a tool whose backend route follows `rule`. */
export function humanOnlyToolAccess(rule: HumanOnlyRule): (auth: unknown) => boolean {
  const scopes = HUMAN_ONLY_TOOL_SCOPES[rule];
  return (auth: unknown): boolean => {
    const scope = (auth as { scope?: unknown } | null | undefined)?.scope;
    return typeof scope === "string" && scopes.has(scope);
  };
}

/**
 * trinity-enterprise#1322: the project tools' listing. A project tool acts as
 * the calling agent (its own key) or as the person (their own user-scoped key,
 * on the Workspace routes); no other scope can act on a project, so no other
 * scope is shown one. An allow-list over the free-text scope (#848, #2323).
 */
const PROJECT_TOOL_SCOPES: ReadonlySet<string> = new Set(["agent", "user"]);

/** `canAccess` for a project tool both an agent key and a person's user key call. */
export function projectToolAccess(auth: unknown): boolean {
  const scope = (auth as { scope?: unknown } | null | undefined)?.scope;
  return typeof scope === "string" && PROJECT_TOOL_SCOPES.has(scope);
}

/** `canAccess` for a tool only an agent's own key calls (a proposal, a task's run). */
export function agentKeyToolAccess(auth: unknown): boolean {
  return (auth as { scope?: unknown } | null | undefined)?.scope === "agent";
}

/**
 * The sentence every `person` or `interactive` tool's description carries: which
 * keys can never call it, and so are not shown it. It is what the predicate
 * lists, stated once.
 */
export const HUMAN_ONLY_KEYS_NOT_SHOWN: Readonly<Record<Exclude<HumanOnlyRule, "admin">, string>> = {
  person: "Agent-scoped and system-scoped keys can never call it, so their sessions are not shown it.",
  interactive: "No MCP key (user, agent or system scope) can call it, so no key session is shown it.",
};

/**
 * The caller sentence of a `person` or `interactive` tool that acts on one agent
 * as its owner or an admin. A tool whose route names a different caller (a
 * room's moderator, a person with access to a queue item's agent) writes its own
 * WHO MAY CALL sentence and appends `HUMAN_ONLY_KEYS_NOT_SHOWN[rule]`.
 */
export const HUMAN_ONLY_WHO_MAY_CALL: Readonly<Record<Exclude<HumanOnlyRule, "admin">, string>> = {
  person:
    "WHO MAY CALL: the agent's owner or an admin, as a person: a signed-in session or their own user-scoped key. " +
    HUMAN_ONLY_KEYS_NOT_SHOWN.person,
  interactive:
    "WHO MAY CALL: the agent's owner or an admin, from a signed-in session only. " +
    HUMAN_ONLY_KEYS_NOT_SHOWN.interactive,
};

/** The `TOOL_ACCESS_POLICY` owner of a tool listed by `humanOnlyToolAccess`. */
export const HUMAN_ONLY_POLICY_OWNER: Readonly<Record<Exclude<HumanOnlyRule, "admin">, string>> = {
  person:
    "backend require_person (abilityai/trinity-enterprise#719): a signed-in session or the person's own " +
    "user-scoped key; the tool's canAccess lists it to user keys only",
  interactive:
    "backend require_interactive (abilityai/trinity-enterprise#719): a signed-in session only; " +
    "the tool's canAccess lists it to no key",
};

// ---------------------------------------------------------------------------
// The policy table
// ---------------------------------------------------------------------------

export type ToolAccessPolicy =
  /** `server.ts` wraps `execute`: `params[param]`, when present, must pass `checkAgentEdge`. */
  | { kind: "enforce"; param: string }
  /** The tool resolves its own target (an id, a bound agent, a module-local gate) and gates it itself. */
  | { kind: "in-tool"; how: string }
  /** Ungated at the MCP layer. `owner` names the issue or the backend fence that holds the line. */
  | { kind: "baselined"; owner: string }
  /** No agent target. Checked against the tool's parameters at registration. */
  | { kind: "none"; why: string };

/**
 * Parameter names that address an agent. A `none` row on a tool declaring one
 * of these fails registration. `name` is deliberately absent: it names an agent
 * only in `agents.ts` and a playbook, room, credential or subscription
 * elsewhere — those tools carry explicit rows instead.
 */
export const AGENT_TARGET_PARAMS: ReadonlySet<string> = new Set([
  "agent_name",
  "agent",
  "agents",
  "target_agent",
  "source_agent",
]);

const ADMIN_ONLY =
  "backend rejects agent principals (require_admin / assert_admin / reject_agent_principal, #1890)";
const PERSON_ONLY = HUMAN_ONLY_POLICY_OWNER.person;
const INTERACTIVE_ONLY = HUMAN_ONLY_POLICY_OWNER.interactive;
const KEY_ADMIN_ONLY =
  "backend require_admin (#1890): admin + human-only; hidden from agent sessions by a per-tool canAccess (#3435)";
const TEARDOWN_HUMAN_ONLY =
  "backend fence: the gated route requires role 'creator' AND a HUMAN caller — reject_agent_principal plus a credential-kind refusal, because one call removes N agents without delete_agent's per-agent spawn-scope check (abilityai/trinity-enterprise#454)";
const REMINDER_SELF_GATE = "backend self-gate: reminders.py assert_own_agent refuses an agent key naming another agent (abilityai/trinity-enterprise#840)";
const SKILL_MANAGER_FENCE =
  "backend fence: routers/skills.py get_skill_managed_agent_by_name refuses an agent key whose agent does not hold the skills.manage capability — on a sibling AND on itself (abilityai/trinity-enterprise#596)";
const SKILL_GATE_FENCE =
  "backend fence: routers/skill_gate.py — writes take require_person_or_capability(skills.manage, self_person_only): a person who owns the agent or an admin, or a holder on an agent its owner owns, never itself; reads are own-gates-only for an agent key (get_skill_gate_readable_agent_by_name) (abilityai/trinity-enterprise#753)";
const SKILL_SOURCES_ADMIN =
  "no agent target — library source management; backend require_admin + reject_agent_principal refuse agent and connector principals (#1890), and the tool's own canAccess allow-lists user/system scope (abilityai/trinity-enterprise#692)";
const CONNECTOR_SCOPE = "connector scope — the key is bound to one agent; backend _enforce_connector_scope (ent#46)";
const ROOMS_SERVICE = "room membership is the rooms service's decision (ent#169, ent#443), not a per-agent permission edge";
const EVENT_EDGE = "backend gates by agent_permissions edge itself (event_subscriptions.py, uniform 403)";
const CHAT_GATE = "chat.ts checkAgentAccess → checkAgentEdge for agent/system scope, its own user-scope rule otherwise";
const SCHEDULES_GATE = "schedules.ts checkAgentAccess: reads are {self} ∪ permitted, writes are self-only";
const EXECUTIONS_GATE = "executions.ts checkAgentAccess ({self} ∪ permitted)";
const REPORTS_GATE = "reports.ts checkAgentAccess ({self} ∪ permitted)";
const OPERATOR_QUEUE_GATE = "operator_queue.ts checkAgentAccess ({self} ∪ permitted)";
const GIT_GATE = "git.ts `run` wrapper → checkAgentAccess ({self} ∪ permitted)";
const A2A_GATE = "a2a.ts checkAgentAccess ({self} ∪ permitted)";
const A2A_OUTBOUND_ADMIN =
  ADMIN_ONLY + "; OSS settings route over the platform-wide outbound endpoint registry, admin + human-only";
const A2A_OUTBOUND_LIST =
  "a2a.ts refuses agent-scoped keys itself (human_only, no round trip) — the OSS settings route behind it is admin + human-only, not self-scoped, so a permission lookup would be inert";
const ASSIGNMENTS_SELF =
  "assignments.ts — an agent key reads only its own roster (fails closed without an agent name); user/system keys are scoped by the backend, whose 404 is uniform (ent#500)";
const GRANTS_OWNER_TIER =
  "backend fence: agent_config.py OwnedAgentByName — an agent key reads itself or an agent it spawned, never through a permission edge; a person key only as owner or admin (ent#164, ent#756). An `enforce` row would admit an edge peer the route refuses (trinity-enterprise#991)";
const A2A_CALL_SELF = "a2a_call.ts checkSelf — self-only by design (an agent spends only its own endpoint credential)";
const AGENTS_INLINE = "agents.ts inline getPermittedAgents filter ({self} ∪ permitted)";
const ACT_AS =
  "self-acting (resolveActingAgent): an agent or system key acts as itself and an agent_name naming another agent is refused; a user key's agent_name rides X-Trinity-Act-As-Agent, which the backend admits only for an admin's user key and holds to that one agent (dependencies.admit_act_as / get_self_acting_agent / assert_own_agent, trinity-enterprise#1024)";
const PROJECT_KEY =
  "routed by the key's scope (trinity-enterprise#1322): an agent key acts as itself on /api/enterprise/projects/agent/* and an agent_name naming another agent is refused; a person's user key acts as that person on the Workspace routes, with their Workspace permissions; listed to no other scope (projectToolAccess)";
const TERMINATE_MANAGE_TIER =
  "backend fence: chat.py terminate_agent_execution — get_authorized_agent plus agent_may_reach(manage=True): an agent key ends runs on itself or an agent it spawned, never through a permission edge; a shared person only their own turns (ent#875); uniform 404 (trinity-enterprise#1480). An `enforce` row would admit an edge peer the route refuses";
const LOOP_RESOLVE =
  "resolves the loop's agent (GET /api/loops/{id}) then checkAgentEdge; compound uniform denial (ent#628)";

/**
 * One row per registered static tool, keyed by tool NAME (a module rename moves
 * nothing here). Dynamic tools (`chat_with_<slug>`, #846) pass their policy to
 * `registerDynamicTool` explicitly.
 */
export const TOOL_ACCESS_POLICY: Readonly<Record<string, ToolAccessPolicy>> = {
  // --- tool-finder.ts (abilityai/trinity-enterprise#1859) ---
  find_tools: { kind: "none", why: "no agent target; lists only tools the session may call" },
  call_tool: {
    kind: "in-tool",
    how: "runs the target tool's own registered execute (its enforce gate and audit row) after its own canAccess, the agent's denied tools and its own schema",
  },
  // --- agents.ts ---
  list_agents: { kind: "in-tool", how: AGENTS_INLINE },
  get_agent: { kind: "enforce", param: "name" },
  // trinity-enterprise#1512: run limits. The read is the GET /guardrails access tier;
  // the set's route keeps the guardrails gate (a person, or an agent holding
  // agents.manage on a sibling), and the tool is listed to a person's user key only.
  get_agent_run_limits: { kind: "enforce", param: "agent_name" },
  set_agent_run_limits: { kind: "baselined", owner: PERSON_ONLY },
  get_agent_info: { kind: "in-tool", how: AGENTS_INLINE },
  get_agent_compatibility_report: { kind: "in-tool", how: AGENTS_INLINE },
  create_agent: { kind: "none", why: "creates the agent; `name` is the new agent's name, not a target" },
  rename_agent: { kind: "baselined", owner: PERSON_ONLY },
  delete_agent: { kind: "enforce", param: "name" },
  // trinity-enterprise#1486: a deleted agent is in no one's reach, so the agent check cannot apply; the admin
  // recovery routes are require_admin, and both tools are hidden from agent sessions (canAccess).
  list_deleted_agents: { kind: "none", why: "no agent target; " + KEY_ADMIN_ONLY },
  recover_agent: { kind: "baselined", owner: KEY_ADMIN_ONLY },
  start_agent: { kind: "enforce", param: "name" },
  stop_agent: { kind: "enforce", param: "name" },
  list_templates: { kind: "none", why: "no agent target" },
  list_runtimes: { kind: "none", why: "no agent target" },
  get_credential_status: { kind: "enforce", param: "name" },
  inject_credentials: { kind: "baselined", owner: PERSON_ONLY },
  export_credentials: { kind: "baselined", owner: PERSON_ONLY },
  import_credentials: { kind: "baselined", owner: INTERACTIVE_ONLY },
  export_agent_data: { kind: "enforce", param: "name" },
  import_agent_data: { kind: "enforce", param: "name" },
  get_credential_encryption_key: { kind: "none", why: "no agent target; " + KEY_ADMIN_ONLY },
  get_agent_ssh_access: { kind: "baselined", owner: ADMIN_ONLY },
  deploy_local_agent: { kind: "none", why: "creates the agent; `name` is the new agent's name, not a target" },
  initialize_github_sync: { kind: "baselined", owner: PERSON_ONLY },
  get_agent_github_pat_status: { kind: "enforce", param: "agent_name" },
  set_agent_github_pat: { kind: "baselined", owner: PERSON_ONLY },
  // --- chat.ts ---
  chat_with_agent: { kind: "in-tool", how: CHAT_GATE },
  get_chat_history: { kind: "enforce", param: "agent_name" },
  get_agent_logs: { kind: "enforce", param: "agent_name" },
  fan_out: { kind: "in-tool", how: CHAT_GATE },
  // --- systems.ts ---
  deploy_system: { kind: "none", why: "a system manifest, not an agent" },
  // NOT `none`: unlike its siblings this tool does name agents (`agents`, the
  // confirmed removal set) and deletes them. `agents` IS in
  // AGENT_TARGET_PARAMS, so a `none` row here would not merely have said
  // something false — `policyFor` throws on it at startup, and the server
  // would refuse to boot. The shape check is what makes this row load-bearing
  // rather than decorative.
  teardown_system: { kind: "baselined", owner: TEARDOWN_HUMAN_ONLY },
  list_systems: { kind: "none", why: "no agent target" },
  restart_system: { kind: "none", why: "a system name, not an agent" },
  get_system_manifest: { kind: "none", why: "a system name, not an agent" },
  apply_system: {
    kind: "none",
    why: "a system manifest, no agent target; person-only: its own canAccess shows it to user-scoped sessions alone, and the backend's require_person refuses every other key",
  },
  // --- docs.ts ---
  get_agent_requirements: { kind: "none", why: "no agent target" },
  ask_trinity: { kind: "none", why: "no agent target" },
  // --- skills.ts ---
  list_skills: { kind: "none", why: "no agent target" },
  get_skill: { kind: "none", why: "a skill name, not an agent" },
  get_skills_library_status: { kind: "none", why: "no agent target" },
  list_skill_sets: { kind: "none", why: "no agent target" },
  assign_skill_to_agent: { kind: "baselined", owner: SKILL_MANAGER_FENCE },
  set_agent_skills: { kind: "baselined", owner: SKILL_MANAGER_FENCE },
  sync_agent_skills: { kind: "baselined", owner: SKILL_MANAGER_FENCE },
  unassign_skill_set: { kind: "baselined", owner: SKILL_MANAGER_FENCE },
  get_agent_skills: { kind: "enforce", param: "agent_name" },
  list_skill_gates: { kind: "baselined", owner: SKILL_GATE_FENCE },
  set_skill_gate: { kind: "baselined", owner: SKILL_GATE_FENCE },
  clear_skill_gate: { kind: "baselined", owner: SKILL_GATE_FENCE },
  run_skill: { kind: "none", why: "runs on the calling agent; a skill name, not an agent" },
  // --- skill_sources.ts (ent#692) ---
  list_skill_sources: { kind: "none", why: SKILL_SOURCES_ADMIN },
  register_skill_source: { kind: "none", why: SKILL_SOURCES_ADMIN },
  update_skill_source: { kind: "none", why: SKILL_SOURCES_ADMIN },
  delete_skill_source: { kind: "none", why: SKILL_SOURCES_ADMIN },
  sync_skill_source: { kind: "none", why: SKILL_SOURCES_ADMIN },
  sync_skill_library: { kind: "none", why: SKILL_SOURCES_ADMIN },
  list_runnable_skills: { kind: "none", why: "no agent target" },
  // --- schedules.ts ---
  list_agent_schedules: { kind: "in-tool", how: SCHEDULES_GATE },
  create_agent_schedule: { kind: "in-tool", how: SCHEDULES_GATE },
  get_agent_schedule: { kind: "in-tool", how: SCHEDULES_GATE },
  update_agent_schedule: { kind: "in-tool", how: SCHEDULES_GATE },
  delete_agent_schedule: { kind: "in-tool", how: SCHEDULES_GATE },
  toggle_agent_schedule: { kind: "in-tool", how: SCHEDULES_GATE },
  trigger_agent_schedule: { kind: "in-tool", how: SCHEDULES_GATE },
  get_schedule_executions: { kind: "in-tool", how: SCHEDULES_GATE },
  get_agent_autonomy: { kind: "in-tool", how: SCHEDULES_GATE },
  set_agent_autonomy: { kind: "baselined", owner: PERSON_ONLY },
  // --- tags.ts ---
  list_tags: { kind: "none", why: "no agent target" },
  get_agent_tags: { kind: "enforce", param: "agent_name" },
  tag_agent: { kind: "enforce", param: "agent_name" },
  untag_agent: { kind: "enforce", param: "agent_name" },
  set_agent_tags: { kind: "enforce", param: "agent_name" },
  // --- notifications.ts ---
  send_notification: { kind: "none", why: "no agent target" },
  // --- reports.ts ---
  report: { kind: "in-tool", how: ACT_AS + " — self-published; the backend self-gates the path agent (#918)" },
  record_metrics: { kind: "in-tool", how: ACT_AS + " — self-recorded; the backend self-gates the path agent (ent#478)" },
  refresh_metric_definitions: { kind: "in-tool", how: ACT_AS + " — self-scoped; reconciles the calling agent's own template (ent#478)" },
  // ent#727: `agent` is the cross-agent read. Unlike the `baselined` rows, the
  // backend RE-CHECKS this edge (routers/agent_files.py `_metric_read_gate`),
  // so this route is closed for ent#629's purposes, not on its work list.
  get_metrics: { kind: "enforce", param: "agent" },
  get_objectives: { kind: "in-tool", how: ACT_AS + " — self-scoped read; the backend self-gates the path agent (ent#666)" },
  list_reports: { kind: "in-tool", how: REPORTS_GATE },
  get_report: { kind: "in-tool", how: "reports.ts resolves the report's agent, then " + REPORTS_GATE },
  // --- canvas.ts ---
  set_canvas: { kind: "in-tool", how: ACT_AS + " — the calling agent's own canvas (ent#438)" },
  patch_canvas: { kind: "in-tool", how: ACT_AS + " — the calling agent's own canvas (ent#438)" },
  get_canvas: { kind: "in-tool", how: ACT_AS + " — the calling agent's own canvas (ent#438)" },
  list_canvases: { kind: "in-tool", how: ACT_AS + " — the calling agent's own canvases (ent#438)" },
  clear_canvas: { kind: "in-tool", how: ACT_AS + " — the calling agent's own canvas (ent#438)" },
  // --- files.ts ---
  share_file: { kind: "none", why: "the calling agent's own public folder (FILES-001)" },
  // --- pipelines.ts ---
  list_agent_pipelines: { kind: "enforce", param: "agent_name" },
  get_agent_pipeline_state: { kind: "enforce", param: "agent_name" },
  // --- subscriptions.ts ---
  register_subscription: { kind: "none", why: "`name` is the subscription's name, not an agent" },
  list_subscriptions: { kind: "none", why: "no agent target" },
  assign_subscription: { kind: "baselined", owner: INTERACTIVE_ONLY },
  clear_agent_subscription: { kind: "baselined", owner: PERSON_ONLY },
  get_agent_auth: { kind: "enforce", param: "agent_name" },  // also: the secrets branch is assert_admin
  delete_subscription: { kind: "none", why: "a subscription name, not an agent" },
  // --- monitoring.ts ---
  get_fleet_health: { kind: "none", why: "no agent target" },
  get_fleet_sync_audit: {
    kind: "none",
    why: "no agent target; the backend scopes the rows via accessible_agent_names (an agent key sees its owner's set, trinity-enterprise#707 D12)",
  },
  get_agent_health: { kind: "enforce", param: "agent_name" },
  trigger_health_check: { kind: "enforce", param: "agent_name" },
  // --- nevermined.ts ---
  configure_nevermined: { kind: "baselined", owner: INTERACTIVE_ONLY },
  get_nevermined_config: { kind: "enforce", param: "agent_name" },
  toggle_nevermined: { kind: "baselined", owner: PERSON_ONLY },
  get_nevermined_payments: { kind: "baselined", owner: ADMIN_ONLY },
  get_agent_spending: { kind: "enforce", param: "agent_name" },
  revoke_agent_delegation: { kind: "enforce", param: "agent_name" },
  // --- executions.ts ---
  list_recent_executions: { kind: "in-tool", how: EXECUTIONS_GATE },
  get_execution_result: { kind: "in-tool", how: EXECUTIONS_GATE },
  get_fan_out_result: { kind: "in-tool", how: EXECUTIONS_GATE },
  get_agent_activity_summary: { kind: "in-tool", how: EXECUTIONS_GATE },
  cancel_execution: { kind: "baselined", owner: TERMINATE_MANAGE_TIER },
  search_executions: {
    kind: "baselined",
    owner:
      "backend rejects agent principals on the enterprise execution-search route (reject_agent_principal, abilityai/trinity-enterprise#653); the tool's own canAccess allow-lists system/user scope",
  },
  // --- events.ts ---
  emit_event: { kind: "none", why: "emits as the calling agent (EVT-001)" },
  subscribe_to_event: { kind: "baselined", owner: EVENT_EDGE },
  list_event_subscriptions: { kind: "none", why: "the calling agent's own subscriptions" },
  delete_event_subscription: { kind: "none", why: "a subscription id owned by the calling agent" },
  // --- channels.ts ---
  list_channel_groups: { kind: "enforce", param: "agent_name" },
  send_group_message: { kind: "enforce", param: "agent_name" },
  // --- messages.ts ---
  send_message: { kind: "enforce", param: "agent_name" },
  // --- voice.ts ---
  send_voice_reply: { kind: "enforce", param: "agent_name" },  // also: effect-guarded per execution (#1084)
  // --- memory.ts ---
  write_user_memory: { kind: "enforce", param: "agent_name" },
  search_memory: { kind: "enforce", param: "agent_name" },  // ent#1028 — same self-fence as the write
  // --- decisions.ts (ent#638) --- the target is only ever the seat's own agent
  record_decision: { kind: "enforce", param: "agent_name" },
  list_seat_decisions: { kind: "enforce", param: "agent_name" },
  get_autonomy: { kind: "enforce", param: "agent_name" },
  // --- loops.ts ---
  run_agent_loop: { kind: "enforce", param: "agent_name" },
  get_loop_status: { kind: "in-tool", how: LOOP_RESOLVE },
  stop_loop: { kind: "in-tool", how: LOOP_RESOLVE },
  // --- reminders.ts ---
  set_reminder: { kind: "baselined", owner: REMINDER_SELF_GATE },
  list_reminders: { kind: "baselined", owner: REMINDER_SELF_GATE },
  cancel_reminder: { kind: "baselined", owner: REMINDER_SELF_GATE },
  // --- voip.ts ---
  call_user: { kind: "enforce", param: "agent_name" },  // also: server-gated + rate-limited (VOIP-001)
  // --- operator_queue.ts ---
  list_operator_queue: { kind: "in-tool", how: OPERATOR_QUEUE_GATE },
  get_operator_queue_item: { kind: "in-tool", how: "operator_queue.ts resolves the item's agent, then " + OPERATOR_QUEUE_GATE },
  respond_to_operator_queue: {
    kind: "in-tool",
    how:
      "operator_queue.ts resolves the item's agent, then " + OPERATOR_QUEUE_GATE +
      "; the backend then refuses every key but a person's (reject_non_person_principal, trinity-enterprise#611)",
  },
  get_my_ask: { kind: "in-tool", how: ACT_AS + " — self-acting: the agent comes from the key (resolveActingAgent); the backend re-checks identity (trinity-enterprise#611)" },
  ask_operator: { kind: "in-tool", how: ACT_AS + " — self-acting: the agent comes from the key (resolveActingAgent), `to` is a role and never an agent; the backend re-checks identity (trinity-enterprise#611)" },
  withdraw_ask: { kind: "in-tool", how: ACT_AS + " — self-acting: the agent comes from the key (resolveActingAgent), request_id names one of its own asks; the backend re-checks identity and ownership (trinity-enterprise#901)" },
  ask_for_credential: { kind: "none", why: "self-acting: the agent comes from the key (resolveActingAgent), the ask goes to its own primary person; the backend re-checks identity (trinity-enterprise#1066)" },
  // --- git.ts ---
  get_git_status: { kind: "in-tool", how: GIT_GATE },
  git_sync: { kind: "in-tool", how: GIT_GATE },
  get_git_log: { kind: "in-tool", how: GIT_GATE },
  git_pull: { kind: "in-tool", how: GIT_GATE },
  get_git_sync_state: { kind: "in-tool", how: GIT_GATE },
  reset_to_main_preserve_state: { kind: "in-tool", how: GIT_GATE },
  // --- rooms.ts ---
  create_room: { kind: "baselined", owner: ROOMS_SERVICE },
  list_rooms: { kind: "none", why: "no agent target" },
  read_room: { kind: "none", why: "a room id; membership is the rooms service's (ent#169)" },
  post_to_room: { kind: "none", why: "a room id; membership is the rooms service's (ent#169)" },
  close_room: { kind: "none", why: "a room id; membership is the rooms service's (ent#169)" },
  // --- a2a.ts ---
  get_agent_a2a_config: { kind: "in-tool", how: A2A_GATE },
  set_agent_a2a_exposure: { kind: "baselined", owner: ADMIN_ONLY + "; enterprise route, human-only" },
  get_agent_a2a_card: { kind: "enforce", param: "agent_name" },
  set_a2a_inbound_allowlist: { kind: "baselined", owner: ADMIN_ONLY + "; enterprise route, human-only" },
  register_a2a_endpoint: { kind: "baselined", owner: A2A_OUTBOUND_ADMIN },
  list_a2a_endpoints: { kind: "in-tool", how: A2A_OUTBOUND_LIST },
  remove_a2a_endpoint: { kind: "baselined", owner: A2A_OUTBOUND_ADMIN },
  // --- a2a_call.ts ---
  call_a2a_agent: { kind: "in-tool", how: A2A_CALL_SELF },
  get_a2a_task: { kind: "in-tool", how: A2A_CALL_SELF },
  // --- aauth.ts ---
  request_person_token: {
    kind: "none",
    why: "self-acting (resolveActingAgent, agent scope only — there is no agent_name parameter); the backend requires the agent's OWN key and answers 403 aauth_agent_only to anyone else (trinity-enterprise#878)",
  },
  call_aauth_resource: {
    kind: "none",
    why: "self-acting (same seam as request_person_token, agent scope only); the backend requires the agent's OWN key (403 aauth_agent_only) BEFORE consulting the resource allow-list, which is the operator's grant (trinity-enterprise#879)",
  },
  // --- credential_vault.ts ---
  list_available_credentials: { kind: "none", why: "the calling agent's own grants (ent#279)" },
  fetch_credential: { kind: "none", why: "`name` is a credential; the backend scopes it to the calling agent (ent#279)" },
  // --- projects.ts ---
  list_projects: { kind: "in-tool", how: PROJECT_KEY + " — the calling agent's own active projects (ent#661)" },
  get_project: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  list_project_tasks: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  create_project_task: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  update_project_task: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  add_project_task_note: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  get_project_log: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  read_project_context: { kind: "in-tool", how: PROJECT_KEY + " — a project id and a context item marked for agents; the backend answers only for a project the calling agent is active on, in an internal turn (ent#1193)" },
  add_project_log_entry: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  link_to_project: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on (ent#661)" },
  get_steward_digest: { kind: "in-tool", how: PROJECT_KEY + " — the calling agent's own stewarded projects (ent#661 v3)" },
  list_project_executions: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only for a project the calling agent is active on, in its own live turn, and fences rows it may not open (ent#1105)" },
  start_project_task: { kind: "in-tool", how: "self-acting (resolveActingAgent): an agent key only, listed to agent keys only (agentKeyToolAccess, trinity-enterprise#1322) — a project id; the backend answers only when the calling agent is the project's steward, in the mode a person set (ent#1235)" },
  set_project_health: { kind: "in-tool", how: PROJECT_KEY + " — a project id; the backend answers only when the calling agent is its active steward (ent#661 v3)" },
  create_project: { kind: "in-tool", how: PROJECT_KEY + " — creates on the calling agent's OWN owner's behalf; the backend gates it on projects.manage (ent#588)" },
  import_project: { kind: "in-tool", how: PROJECT_KEY + " — a path in the calling agent's OWN files; the backend gates it on projects.manage (ent#588)" },
  // `agents` are never acted on by the caller: the backend checks each against the rosters of
  // the agent's primary contacts, nothing happens until one of them approves, and adding one
  // someone else owns still raises that owner's consent ask (R39). The gate is projects.manage.
  // trinity-enterprise#1322: a person's acts on a project, on the Workspace routes with their own user key.
  set_project_lifecycle: { kind: "baselined", owner: PERSON_ONLY },
  update_project_settings: { kind: "baselined", owner: PERSON_ONLY },
  set_steward_waking: { kind: "baselined", owner: PERSON_ONLY },
  manage_project_members: { kind: "baselined", owner: PERSON_ONLY },
  decide_project_runs: { kind: "baselined", owner: PERSON_ONLY },
  propose_project_changes: { kind: "baselined", owner: "trinity-enterprise#1089: projects/proposals.py — the agent's primary approves (ent#816 first answer wins) + the agent owner's consent ask" },
  propose_project_plan: { kind: "baselined", owner: "trinity-enterprise#1234: projects/plan.py — the steward only; its primary who may change the project approves once, through the proposals path" },
  // --- declared_workflows.ts (trinity-enterprise#1550) ---
  list_declared_workflows: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow or run id; the backend answers an agent key only for a workflow it is a station of, one uniform 404 otherwise (trinity-enterprise#1550)" },
  get_declared_workflow: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow or run id; the backend answers an agent key only for a workflow it is a station of, one uniform 404 otherwise (trinity-enterprise#1550)" },
  list_workflow_runs: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow or run id; the backend answers an agent key only for a workflow it is a station of, one uniform 404 otherwise (trinity-enterprise#1550)" },
  get_workflow_run: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow or run id; the backend answers an agent key only for a workflow it is a station of, one uniform 404 otherwise (trinity-enterprise#1550)" },
  declare_workflow: { kind: "baselined", owner: PERSON_ONLY },
  save_workflow_version: { kind: "baselined", owner: PERSON_ONLY },
  approve_workflow_station: { kind: "baselined", owner: PERSON_ONLY },
  reject_workflow_station: { kind: "baselined", owner: PERSON_ONLY },
  withdraw_workflow_station: { kind: "baselined", owner: PERSON_ONLY },
  start_workflow_run: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow id; the backend accepts an agent key only for a workflow a person named it a starter of, in the current agreed version, in a turn that is its owner's own and running now; one uniform 403 (`agent_not_a_starter`) for a workflow that does not name it or does not exist (trinity-enterprise#1655)" },
  pause_workflow: { kind: "baselined", owner: PERSON_ONLY },
  resume_workflow: { kind: "baselined", owner: PERSON_ONLY },
  archive_workflow: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1655
  restore_workflow: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1655
  cancel_workflow_run: { kind: "baselined", owner: PERSON_ONLY },
  retry_workflow_step: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1552
  get_workflow_measures: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow slug; the backend answers an agent key only for a workflow it is a station of, one uniform 404 otherwise (trinity-enterprise#1554)" },
  list_workflow_waiting: { kind: "in-tool", how: "door by key scope (user or agent, allow-list) — a workflow id or none; the backend answers an agent key only for workflows it is a station of with every email null, one uniform 404 otherwise (trinity-enterprise#1553)" },
  approve_workflow_step: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1553
  reject_workflow_step: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1553
  set_workflow_limits: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1553
  get_workflow_catalog: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1655
  get_workflow_form: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1655
  check_workflow: { kind: "baselined", owner: PERSON_ONLY }, // trinity-enterprise#1655
  record_workflow_step_output: { kind: "baselined", owner: "trinity-enterprise#1550: assert_own_agent first, then the caller's platform-stamped acting turn must be the step's live execution (turn_not_live)" },
  // --- platform_files.ts ---
  list_platform_files: { kind: "in-tool", how: ACT_AS + " — a space id; the backend resolves the space's access for the calling agent on every call (uniform 404 otherwise) (ent#1237)" },
  read_platform_file: { kind: "in-tool", how: ACT_AS + " — a space id and a file name; the backend resolves the space's and the file's access for the calling agent on every call (ent#1237)" },
  write_platform_file: { kind: "in-tool", how: ACT_AS + " — a space id and a file name; the backend resolves write access for the calling agent on every call (ent#1237)" },
  remove_platform_file: { kind: "in-tool", how: ACT_AS + " — a space id and a file name; the backend resolves write access for the calling agent on every call (ent#1237)" },
  // --- assignments.ts ---
  get_agent_assignments: { kind: "in-tool", how: ASSIGNMENTS_SELF },
  // --- permissions.ts ---
  get_agent_permissions: { kind: "enforce", param: "agent_name" },
  get_agent_capability_grants: { kind: "baselined", owner: GRANTS_OWNER_TIER },
  // --- member_progress.ts ---
  set_member_progress: { kind: "enforce", param: "agent_name" },
  // ent#1424: names no agent; user-scoped keys only, and the backend answers only the owner's own key on a private instance.
  ask_trinity_assistant: { kind: "none", why: "instance-level assistant turn; no agent target, user scope only (ent#1424)" },
  // --- connector.ts (connector / anonymous tiers) ---
  list_playbooks: { kind: "baselined", owner: CONNECTOR_SCOPE },
  run_playbook: { kind: "baselined", owner: CONNECTOR_SCOPE },
  ask: { kind: "baselined", owner: CONNECTOR_SCOPE },
  get_result: { kind: "baselined", owner: CONNECTOR_SCOPE },
  // --- auth.ts (#848 inline auth, anonymous tier) ---
  request_login: { kind: "none", why: "no agent target" },
  verify_login: { kind: "none", why: "no agent target" },
};

// ---------------------------------------------------------------------------
// Registration-time assertion + the enforce wrapper
// ---------------------------------------------------------------------------

export class ToolAccessPolicyError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ToolAccessPolicyError";
  }
}

/** The parameter names a tool declares, read from its zod object schema. */
export function toolParamNames(tool: { parameters?: unknown }): string[] {
  const shape = (tool.parameters as { shape?: Record<string, unknown> } | undefined)?.shape;
  return shape ? Object.keys(shape) : [];
}

/**
 * The policy a tool registers under, or a thrown `ToolAccessPolicyError`.
 * Called by `server.ts` for EVERY tool it registers — static ones look their
 * name up in `TOOL_ACCESS_POLICY`, dynamic ones pass `explicit`. The three
 * shape checks make the table say something the code can contradict.
 */
export function policyFor(
  tool: { name: string; parameters?: unknown },
  explicit?: ToolAccessPolicy
): ToolAccessPolicy {
  const policy = explicit ?? TOOL_ACCESS_POLICY[tool.name];
  if (!policy) {
    throw new ToolAccessPolicyError(
      `tool '${tool.name}' has no entry in TOOL_ACCESS_POLICY (src/access.ts). Every tool declares how it treats an ` +
        `agent target: enforce:{param} (gated at registration), in-tool:<how>, baselined:<owner>, or none:<why>.`
    );
  }
  const params = toolParamNames(tool);
  if (policy.kind === "enforce" && !params.includes(policy.param)) {
    throw new ToolAccessPolicyError(
      `tool '${tool.name}' is enforce:{param:"${policy.param}"} but declares no such parameter (has: ${params.join(", ") || "none"})`
    );
  }
  if (policy.kind === "none") {
    const targets = params.filter((p) => AGENT_TARGET_PARAMS.has(p));
    if (targets.length > 0) {
      throw new ToolAccessPolicyError(
        `tool '${tool.name}' is declared none (no agent target) but its parameters name an agent: ${targets.join(", ")}`
      );
    }
  }
  return policy;
}

/** The subset of the tool-call context this wrapper reads. */
interface AccessCallContext {
  session?: McpAuthContext;
}

/**
 * Wrap a tool's `execute` so that, when the caller supplies the target
 * parameter, `checkAgentEdge` runs BEFORE the tool does anything. An absent
 * parameter passes through untouched — the tool's own resolution applies (an
 * agent key defaults to itself; a user key is told the parameter is required).
 *
 * The denial is RETURNED, in the same envelope every other gate on this surface
 * returns, so callers that read `success` and callers that read `error` both
 * see it. `accessDenied` stamps the call context so `withAudit` records the
 * refusal as one (#2807) — the envelope bytes are unchanged.
 */
export function withAgentAccess<P extends Record<string, unknown>>(
  toolName: string,
  execute: (params: P, context?: AccessCallContext) => Promise<string>,
  policy: Extract<ToolAccessPolicy, { kind: "enforce" }>,
  resolve: (context?: AccessCallContext) => TrinityClient
): (params: P, context?: AccessCallContext) => Promise<string> {
  return async (params: P, context?: AccessCallContext) => {
    const target = params?.[policy.param];
    if (typeof target !== "string" || !target) {
      return execute(params, context);
    }
    const authContext = context?.session;
    const access = await checkAgentEdge(resolve(context), authContext, target);
    if (!access.allowed) {
      const caller = authContext?.agentName || authContext?.userId || "unknown";
      console.log(`[Access Denied] ${toolName}: ${caller} -> ${target}: ${access.reason}`);
      return accessDenied(context, { success: false, error: "Access denied", reason: access.reason, caller, target });
    }
    return execute(params, context);
  };
}

/**
 * The agent a SELF-ACTING tool acts as (#2975).
 *
 * `report`, the canvas tools and the metrics tools take no target parameter on
 * purpose — they act as the caller, so there is nothing to spoof and the
 * identity has to come from the key. Each resolved it itself with
 * `scope === "agent" && agentName`, which refused the platform's own
 * `trinity-system`: its key is `scope: "system"` (`system_agent_service`
 * mints it agent-scoped and then flips the scope), and #1816 makes that
 * permanent — the orchestrator's key is never re-minted as `agent`, so
 * "issue it an agent-scoped key instead" is not available. The system agent
 * could read everything and publish nothing: its daily fleet-health report and
 * its canvas both fell back to files and the operator queue.
 *
 * ONE home for the rule, for the ent#628 reason the permission edge has one:
 * ten spellings across nine modules is how the tenth ships with the old rule.
 *
 * It stays an ALLOWLIST over `mcp_api_keys.scope` — a free-text column with no
 * CHECK constraint (#1854, #2323), so a denylist is open at the top:
 *
 *   - `agent`  → the calling agent. Unchanged.
 *   - `system` → the agent the key was minted FOR, and only when the key
 *     carries one. The name comes from the key row, never from a parameter,
 *     so this widens identity by exactly zero: a system key already reaches
 *     every agent's data on the read surfaces.
 *   - `user`   → the agent named by `requested` (trinity-enterprise#1024). The
 *     backend decides whether this key may: only an admin's is admitted.
 *   - everything else — `connector`, `portal_delegate`, `ops`, `anonymous`,
 *     and whatever ships next — is refused. `connector` is the
 *     one worth naming: it carries an `agentName` too (it is bound to one
 *     agent), and it is an END USER's consumption key. Letting it through
 *     would let a client publish reports as the agent serving them.
 *
 * A `system` key with no `agentName` is refused as well: there is no identity
 * to attribute the write to, and inventing one is exactly the spoof these
 * tools are shaped to prevent.
 */
export const SELF_ACTING_SCOPES: ReadonlySet<string> = new Set(["agent", "system"]);

export function resolveActingAgent(
  authContext: McpAuthContext | undefined,
  what: string,
  requested?: string,
): string {
  const scope = authContext?.scope;
  const agentName = authContext?.agentName;
  const target = typeof requested === "string" && requested.trim() ? requested.trim() : undefined;
  if (scope !== undefined && SELF_ACTING_SCOPES.has(scope) && agentName) {
    // An agent's own key acts as that agent only; naming itself is harmless.
    if (target !== undefined && target !== agentName) {
      throw new Error(
        `${what}: this key acts only as '${agentName}' and cannot act as '${target}'. ` +
          `Omit agent_name.`,
      );
    }
    return agentName;
  }
  // trinity-enterprise#1024: a user-scoped key may name the agent it acts for.
  // The BACKEND decides whether this key may (only an admin's user key is
  // admitted, `dependencies.admit_act_as`); this layer only asks.
  if (scope === "user") {
    if (target !== undefined) return target;
    throw new Error(
      `${what}: this call requires a key that carries an agent identity (an ` +
        `agent-scoped key), or agent_name. This key is 'user'-scoped: pass agent_name — ` +
        `an admin's user key can act on behalf of any agent it administers.`,
    );
  }
  throw new Error(
    `${what}: this call requires a key that carries an agent identity — an ` +
      `agent-scoped key, the platform orchestrator's system-scoped key, or an ` +
      `admin's user key with agent_name. This key is ${scope ? `'${scope}'-scoped` : "unscoped"}` +
      `${agentName ? "" : " and names no agent"}.`,
  );
}

/**
 * trinity-enterprise#1024: the client a self-acting tool calls with. For a
 * user-scoped key the requests carry `X-Trinity-Act-As-Agent` (an admin acting
 * on behalf of `agentName`); for an agent or system key, the client unchanged.
 */
export function actingClient(
  client: TrinityClient,
  authContext: McpAuthContext | undefined,
  agentName: string,
): TrinityClient {
  return authContext?.scope === "user" ? client.asAgent(agentName) : client;
}

/** The parameter every self-acting tool takes (ent#1024), one description. */
export const ACT_AS_PARAM_DESCRIPTION =
  "Only for an admin's user key: the agent to act on behalf of. An agent's own key " +
  "always acts as itself — omit this.";
