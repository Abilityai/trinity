/**
 * Skills Management Tools
 *
 * MCP tools for managing Trinity agent skills:
 * - list_skills: List available skills from the library
 * - get_skill: Get skill details and content
 * - list_skill_sets: List the skill sets the library declares (ent#530)
 * - assign_skill_to_agent: Assign a skill (or `set:<name>`) to an agent
 * - unassign_skill_set: Remove a skill set from an agent (ent#530)
 * - sync_agent_skills: Inject assigned skills to a running agent
 * - list_skill_gates / set_skill_gate / clear_skill_gate: which skills on an
 *   agent need approval (trinity-enterprise#753)
 */

import { z } from "zod";
import { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { toolFailed } from "../audit.js";

/** ent#530: a skill SET wherever a skill name is accepted — `:` never occurs in a skill name. */
const SET_PREFIX = "set:";

/**
 * Skill information from the library.
 * ent#183: carries the frontmatter contract + package metadata.
 */
interface SkillInfo {
  name: string;
  description: string | null;
  path: string;
  content?: string;
  automation?: string | null;
  user_invocable?: boolean;
  allowed_tools?: unknown;
  requires?: { packages: string[]; binaries: string[]; env: string[] };
  multi_file?: boolean;
  file_count?: number;
  size_bytes?: number;
  version?: string | null;
  // ent#237 provenance. `source_name` only — never a URL, since this tool is
  // reachable by agent-scoped keys.
  source_id?: string | null;
  source_name?: string | null;
  shadowed_by?: Array<{ source_id: string; source_name: string }>;
  // ent#672 lifecycle. `superseded_by` is the library author's TEXT (one line,
  // <= 200 chars), not a resolved skill name, and is null unless deprecated.
  deprecated?: boolean;
  superseded_by?: string | null;
  // trinity-enterprise#753: `recommended` — gated by default where assigned.
  approval?: string | null;
}

/**
 * Skills library status
 */
interface SkillsLibraryStatus {
  configured: boolean;
  cloned: boolean;
  last_sync: string | null;
  skill_count: number;
  // ent#237: multi-source. `sources` is the real shape now; the flat
  // url/branch/commit_sha fields reflected only the FIRST source in resolution
  // order.
  //
  // ent#334: `url` is dropped here because the backend no longer sends it.
  // `GET /api/skills/library/status` is reachable by agent-scoped keys, while
  // repo URLs are admin-sensitive and served only by the admin-gated
  // `GET /api/skills/sources`; the route's `response_model` is now an
  // allow-list that omits the flat `url` and the per-source `url`. Only the
  // URL — `branch` and `commit_sha` are still sent (a ref name and a commit
  // hash are neither credentials nor a repo identity) and stay declared below.
  sources?: Array<{
    id: string;
    name: string;
    ref: string;
    ref_type: string;
    is_default: boolean;
    enabled: boolean;
    last_sync_status: string | null;
    // #5017: no commit synced for `ref` yet — never synced, or a checkout from an
    // earlier target (status `pending`, or `failed` while the start-up retry runs).
    sync_pending?: boolean;
    skill_count: number;
  }>;
  source_count?: number;
  enabled_source_count?: number;
  shadowed_count?: number;
  branch: string;
  commit_sha: string | null;
}

/**
 * Skill injection result (ent#183: per-skill status + warnings are the
 * honest-result contract — surface them even on success)
 */
interface SkillInjectionResult {
  success: boolean;
  skills_injected: number;
  skills_unchanged?: number;
  skills_failed: number;
  // #2914: same-named agent-authored dirs the platform refused to write into.
  skills_conflict?: number;
  conflicts?: string[];
  results: Record<string, {
    success: boolean;
    status?: string;
    files_written?: number;
    error?: string;
    warnings?: string[];
  }>;
}

/**
 * Create skills management tools with the given client
 */
// #2703 — the backend's per-skill delivery report, passed through verbatim.
interface SkillDelivery {
  status: "injected" | "partial" | "conflict" | "pending_start" | "in_progress" | "not_delivered";
  reason?: string;
  // #2914: names refused because the agent already has its own skill dir of
  // that name. Present whenever at least one requested name collided.
  conflicts?: string[];
  // ent#672: a deprecated skill's `warnings` lead with `deprecated` or
  // `deprecated:<successor>`, on every outcome. #3136: when the injection ran,
  // the same list carries its public codes (`missing_binary:<name>`, …).
  skills: Record<string, { status: string; error?: string; warnings?: string[] }>;
}

export function createSkillsTools(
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
    // list_skills - List available skills from library
    // ========================================================================
    listSkills: {
      name: "list_skills",
      description:
        "List all available skills from the skills library. " +
        "Returns skill names, descriptions, and paths. " +
        "Skills are loaded from the configured GitHub repository. " +
        "A skill the library is retiring carries `deprecated: true` and stays assignable; " +
        "`superseded_by` is the author's note on what replaces it (free text, not checked " +
        "against the library; null unless deprecated). " +
        "`approval: \"recommended\"` means the skill needs approval by default on every agent it is " +
        "assigned to (see list_skill_gates); null otherwise. " +
        "Use get_skill to get the full content of a specific skill.",
      parameters: z.object({}),
      execute: async (_params: unknown, context?: { session?: McpAuthContext }) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const skills = await apiClient.request<SkillInfo[]>(
          "GET",
          "/api/skills/library"
        );

        if (skills.length === 0) {
          return JSON.stringify({
            message: "No skills available. The skills library may not be configured or synced.",
            hint: "Add a skills source in Settings \u2192 Agents and sync it.",
            skills: []
          }, null, 2);
        }

        return JSON.stringify({
          count: skills.length,
          skills: skills.map(s => ({
            name: s.name,
            description: s.description || "No description",
            path: s.path,
            automation: s.automation ?? null,
            user_invocable: s.user_invocable ?? true,
            requires: s.requires ?? { packages: [], binaries: [], env: [] },
            allowed_tools: s.allowed_tools ?? null,
            multi_file: s.multi_file ?? false,
            file_count: s.file_count ?? 0,
            size_bytes: s.size_bytes ?? 0,
            version: s.version ?? null,
            source: s.source_name ?? null,
            // Non-empty => lower-precedence sources also ship this name and
            // are unreachable. Surfaced so an agent reading the catalog sees
            // the same conflict the UI shows (ent#237 AC#4).
            shadowed_by: (s.shadowed_by ?? []).map(x => x.source_name),
            // ent#672: named here because this map drops anything it does
            // not name — the lifecycle keys would stop at REST otherwise.
            deprecated: s.deprecated ?? false,
            superseded_by: s.superseded_by ?? null,
            // trinity-enterprise#753: `recommended` — the skill is gated by
            // default on every agent it is assigned to (list_skill_gates).
            approval: s.approval ?? null
          }))
        }, null, 2);
      },
    },

    // ========================================================================
    // get_skill - Get skill details and content
    // ========================================================================
    getSkill: {
      name: "get_skill",
      description:
        "Get full details for a specific skill from the library, including its content. " +
        "Use this to see what a skill teaches an agent to do before assigning it.",
      parameters: z.object({
        skill_name: z.string().describe("Name of the skill to retrieve"),
      }),
      execute: async (
        { skill_name }: { skill_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const skill = await apiClient.request<SkillInfo>(
          "GET",
          `/api/skills/library/${encodeURIComponent(skill_name)}`
        );

        return JSON.stringify(skill, null, 2);
      },
    },

    // ========================================================================
    // get_skills_library_status - Get library sync status
    // ========================================================================
    getSkillsLibraryStatus: {
      name: "get_skills_library_status",
      description:
        "Get the current status of the skills library. " +
        "Shows whether it's configured, synced, and how many skills are available.",
      parameters: z.object({}),
      execute: async (_params: unknown, context?: { session?: McpAuthContext }) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const status = await apiClient.request<SkillsLibraryStatus>(
          "GET",
          "/api/skills/library/status"
        );

        return JSON.stringify(status, null, 2);
      },
    },

    // ========================================================================
    // list_skill_sets - The skill SETS the library declares (ent#530)
    // ========================================================================
    listSkillSets: {
      name: "list_skill_sets",
      description:
        "List the skill sets the library's sources declare: each set's name, source, status " +
        "(`ok` | `partial` | `invalid` — only `ok` can be assigned), members with their versions " +
        "(each with `deprecated` when the library is retiring it), " +
        "problem codes, prerequisites and suggested schedules. Assign one with " +
        "assign_skill_to_agent using `set:<name>`; get_agent_skills lists the sets an agent holds.",
      parameters: z.object({}),
      execute: async (_params: unknown, context?: { session?: McpAuthContext }) => {
        const apiClient = getClient(context?.session);
        const sets = await apiClient.request<unknown[]>("GET", "/api/skills/library/sets");
        return JSON.stringify(sets, null, 2);
      },
    },

    // ========================================================================
    // assign_skill_to_agent - Assign a skill to an agent
    // ========================================================================
    assignSkillToAgent: {
      name: "assign_skill_to_agent",
      description:
        "Assign a skill to an agent and deliver it. On a running agent the package is injected " +
        "immediately; the response's `delivery` block says what happened per skill: " +
        "`injected` (available now), `pending_start` (agent stopped — applies on next start), " +
        "`in_progress` (still installing; the listing updates when it lands), " +
        "`conflict` (the agent already has its OWN skill directory of that name — the " +
        "agent-authored copy is kept and runs, the library package was not written; " +
        "unassign the library skill or rename the agent's — a sync will refuse again), or " +
        "`not_delivered` with a `reason` (`injection_in_progress`, `agent_not_ready`, " +
        "`docker_unavailable`, `injection_error`) — the assignment is kept either way and " +
        "sync_agent_skills is the manual retry. " +
        "A deprecated skill is still assigned and delivered; its entry in `delivery.skills` then carries " +
        "`warnings` with `deprecated:<successor>` (only when the author's note is shaped like a skill name — it is not checked against the library) or bare `deprecated` — on " +
        "every outcome, a stopped agent included. When the injection ran, the same list also carries " +
        "the codes sync_agent_skills reports: `missing_binary:<name>` / `missing_env:<KEY>` (a declared " +
        "dependency this agent lacks), `packages_not_checked` and the like — codes only; " +
        "`pending_start` and `in_progress` carry none. " +
        "Called with an agent key, this needs the skill-management permission an instance admin grants (it covers the calling agent's OWN skills too); without it the call is refused with `skill_management_not_permitted` and nothing changes. " +
        "Skills teach agents specific behaviors defined in SKILL.md files. " +
        "Pass `set:<name>` to assign a library skill SET — every member is assigned and delivered in " +
        "one act and kept current as a unit (members added upstream arrive on the next re-inject). " +
        "An unknown set, or a set naming a skill its source does not ship, is refused by name; the " +
        "response carries the set's status (prerequisites, suggested schedules — shown, never created).",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent to assign the skill to"),
        skill_name: z.string().describe("Name of the skill to assign, or `set:<name>` for a skill set"),
      }),
      execute: async (
        { agent_name, skill_name }: { agent_name: string; skill_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        // ent#530: `set:<name>` is a set — its own route, same ent#596 fence.
        if (skill_name.startsWith(SET_PREFIX)) {
          const setResult = await apiClient.request<unknown>(
            "POST",
            `/api/agents/${encodeURIComponent(agent_name)}/skill-sets/${encodeURIComponent(skill_name.slice(SET_PREFIX.length))}`
          );
          return JSON.stringify(setResult, null, 2);
        }

        // #2703: `delivery` rides the backend body unchanged (three-surface
        // sync, Invariant #13) — the tool never re-derives it.
        const result = await apiClient.request<{
          success: boolean;
          message: string;
          skill_name?: string;
          skill?: unknown;
          delivery?: SkillDelivery | null;
        }>(
          "POST",
          `/api/agents/${encodeURIComponent(agent_name)}/skills/${encodeURIComponent(skill_name)}`
        );

        return JSON.stringify(result, null, 2);
      },
    },

    // ========================================================================
    // set_agent_skills - Bulk update agent skills
    // ========================================================================
    setAgentSkills: {
      name: "set_agent_skills",
      description:
        "Set all skills for an agent (replaces existing assignments). " +
        "Use this to configure multiple skills at once. Added skills are delivered to a running " +
        "agent and dropped skills are removed from it; `delivery` and `removal` in the response " +
        "report each half honestly (see assign_skill_to_agent for the delivery vocabulary). " +
        "Called with an agent key, this needs the skill-management permission an instance admin grants (it covers the calling agent's OWN skills too); without it the call is refused with `skill_management_not_permitted` and nothing changes. " +
        "Entries of the form `set:<name>` ADD skill sets (each must be assignable); the agent's other sets " +
        "and their members are left as they are. Remove a set with unassign_skill_set.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent"),
        skills: z.array(z.string()).describe("List of skill names to assign; `set:<name>` entries are skill sets"),
      }),
      execute: async (
        { agent_name, skills }: { agent_name: string; skills: string[] },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const result = await apiClient.request<{
          success: boolean;
          agent_name: string;
          skills_assigned: number;
          skills: string[];
          sets?: string[];
          delivery?: SkillDelivery | null;
          removal?: unknown;
        }>(
          "PUT",
          `/api/agents/${encodeURIComponent(agent_name)}/skills`,
          { skills }
        );

        return JSON.stringify(result, null, 2);
      },
    },

    // ========================================================================
    // sync_agent_skills - Inject skills to running agent
    // ========================================================================
    syncAgentSkills: {
      name: "sync_agent_skills",
      description:
        "Inject all assigned skills into a running agent as full directory " +
        "packages (SKILL.md + scripts/ + resources) under .claude/skills/. " +
        "Unconditional repair: re-injects even unchanged skills. Agent must be " +
        "running. Per-skill warnings (missing deps, skipped files) are " +
        "reported even on success. A skill whose name matches a directory the " +
        "agent authored itself is reported under `conflicts` and left untouched " +
        "(the agent's copy runs); syncing again does not change that. " +
        "Called with an agent key, this needs the skill-management permission an instance admin grants (it covers the calling agent's OWN skills too); without it the call is refused with `skill_management_not_permitted` and nothing changes. ",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent to sync skills to"),
      }),
      execute: async (
        { agent_name }: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const result = await apiClient.request<SkillInjectionResult>(
          "POST",
          `/api/agents/${encodeURIComponent(agent_name)}/skills/inject`
        );

        // ent#183 honest results: warnings (missing deps, skipped files) must
        // surface even when every skill succeeded — never collapse to a bare
        // success message.
        const warnings: Record<string, string[]> = {};
        for (const [name, r] of Object.entries(result.results || {})) {
          if (r.warnings && r.warnings.length > 0) warnings[name] = r.warnings;
        }
        // #2914: a conflict is not a failure (success stays true — the platform
        // did exactly what it should: nothing) but it is never delivered, so it
        // must not vanish into the success message.
        const conflicts = result.conflicts ?? [];
        if (result.success) {
          return JSON.stringify({
            success: true,
            message: `Injected ${result.skills_injected} skills to agent ${agent_name}` +
              (result.skills_unchanged ? ` (${result.skills_unchanged} already up to date)` : "") +
              (conflicts.length ? ` — ${conflicts.length} name conflict(s), agent's own copy kept: ${conflicts.join(", ")}` : ""),
            skills_injected: result.skills_injected,
            skills_unchanged: result.skills_unchanged ?? 0,
            ...(conflicts.length ? { skills_conflict: conflicts.length, conflicts } : {}),
            ...(Object.keys(warnings).length > 0 ? { warnings } : {})
          }, null, 2);
        } else {
          return JSON.stringify({
            success: false,
            message: `Injected ${result.skills_injected} skills, ${result.skills_failed} failed`,
            skills_injected: result.skills_injected,
            skills_unchanged: result.skills_unchanged ?? 0,
            skills_failed: result.skills_failed,
            results: result.results
          }, null, 2);
        }
      },
    },

    // ========================================================================
    // get_agent_skills - Get skills assigned to an agent
    // ========================================================================
    getAgentSkills: {
      name: "get_agent_skills",
      description:
        "Get the list of skills assigned to an agent. Each entry carries " +
        "`delivery_status`: `conflict` when the agent has its own skill directory of " +
        "that name (the agent's copy runs; the library package was not installed), " +
        "null otherwise. `via_sets` names the assigned skill sets that bring a skill, and " +
        "`individual` is false when a skill is present ONLY through a set (unassigning that " +
        "set removes it). `sets` lists the agent's assigned sets. These rows are assignments " +
        "only — whether a held skill is deprecated is on its list_skills entry. " +
        "`peer_needs_grant` (abilityai/trinity-enterprise#662): a peer may run the skills an agent " +
        "declares itself; what was assigned from the library — individually or through a set — needs a " +
        "per-skill grant an instance admin gives beside the permission edge. Without it another agent's " +
        "call is refused with `skill_not_granted`; the agent itself and its schedules are unaffected. " +
        "A `conflict` row is the agent's own copy, so it needs no grant.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent"),
      }),
      execute: async (
        { agent_name }: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const authContext = context?.session;
        const apiClient = getClient(authContext);

        const skills = await apiClient.request<Array<{
          id: number;
          agent_name: string;
          skill_name: string;
          assigned_by: string;
          assigned_at: string;
          delivery_status?: string | null;
          individual?: boolean;
          via_sets?: string[];
        }>>(
          "GET",
          `/api/agents/${encodeURIComponent(agent_name)}/skills`
        );
        // ent#530: the set list is context, never a reason the skills read fails.
        let sets: Array<{ name: string; status: string }> | null = null;
        try {
          sets = await apiClient.request<Array<{ name: string; status: string }>>(
            "GET",
            `/api/agents/${encodeURIComponent(agent_name)}/skill-sets`
          );
        } catch {
          sets = null;
        }

        const conflicts = skills.filter(s => s.delivery_status === "conflict").map(s => s.skill_name);
        return JSON.stringify({
          agent_name,
          skill_count: skills.length,
          ...(conflicts.length ? { conflicts } : {}),
          ...(Array.isArray(sets) ? { sets: sets.map(x => ({ name: x.name, status: x.status })) } : {}),
          skills: skills.map(s => ({
            name: s.skill_name,
            assigned_by: s.assigned_by,
            assigned_at: s.assigned_at,
            // #2914: durable — survives the assign response the caller never saw.
            delivery_status: s.delivery_status ?? null,
            // ent#530: why the skill is present.
            individual: s.individual ?? true,
            via_sets: s.via_sets ?? [],
            // ent#662: a library skill is not on the default peer-callable surface.
            peer_needs_grant: s.delivery_status !== "conflict",
          }))
        }, null, 2);
      },
    },

    // ========================================================================
    // unassign_skill_set - Remove a skill set from an agent (ent#530)
    // ========================================================================
    unassignSkillSet: {
      name: "unassign_skill_set",
      description:
        "Unassign a skill set from an agent. Removes the members the set alone brought; a member " +
        "also assigned individually, or named by another set the agent holds, stays. " +
        "Called with an agent key, this needs the skill-management permission an instance admin grants (it covers the calling agent's OWN skills too); without it the call is refused with `skill_management_not_permitted` and nothing changes.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent"),
        set_name: z.string().describe("Name of the skill set (with or without the `set:` prefix)"),
      }),
      execute: async (
        { agent_name, set_name }: { agent_name: string; set_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const apiClient = getClient(context?.session);
        const name = set_name.startsWith(SET_PREFIX) ? set_name.slice(SET_PREFIX.length) : set_name;
        const result = await apiClient.request<unknown>(
          "DELETE",
          `/api/agents/${encodeURIComponent(agent_name)}/skill-sets/${encodeURIComponent(name)}`
        );
        return JSON.stringify(result, null, 2);
      },
    },

    // ========================================================================
    // Skill gates — which skills on an agent need approval (trinity-enterprise#753)
    // ========================================================================
    listSkillGates: {
      name: "list_skill_gates",
      description:
        "List the skill gates on an agent: which of its skills need approval before they run, " +
        "who approves each (`approver`: `primary` = the agent's primary person, `approver` where " +
        "the install offers it — see `approver_kinds` — or a canon role as `role:<id>`), and the " +
        "approval deadline in hours " +
        "(null = the 24-hour default). `origin` is `set` (set by a person or an orchestrator) or " +
        "`library_default` (the skills library recommends approval for that skill). " +
        "`approver_reachable: false` means nobody fills that approver kind right now, so a gated " +
        "request would be refused until someone does. `approvers` lists what may be picked: the " +
        "kinds, then the canon roles this agent's roster names (`kind` is the value to set, with " +
        "`label` and `role_id`), each with `reachable` and `viewer_fills`. " +
        "`cleared_defaults` are library defaults the " +
        "owner cleared. Called with an agent key, this reads the calling agent's OWN gates; an " +
        "agent holding the skill-management permission may also read an agent its owner owns.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent"),
      }),
      execute: async (
        { agent_name }: { agent_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const apiClient = getClient(context?.session);
        const result = await apiClient.request<unknown>(
          "GET",
          `/api/agents/${encodeURIComponent(agent_name)}/skill-gates`
        );
        return JSON.stringify(result, null, 2);
      },
    },

    setSkillGate: {
      name: "set_skill_gate",
      description:
        "Require approval before a skill runs on an agent, or change who approves it and how long " +
        "they have. Once gated, a request that invokes the skill on that agent waits for an approval " +
        "(the approver can run it directly), and the agent itself cannot load the skill outside an " +
        "approved run. Per agent: the same skill can be gated on one agent and not another. " +
        "`approver` is `primary` (default), `approver` where the install offers it, or a canon role " +
        "this agent's roster names as `role:<id>` (see `approvers` in list_skill_gates); " +
        "`deadline_hours` is 1 to 168, or null for the 24-hour default. On an existing gate, a field " +
        "you omit keeps its value. Any well-formed skill name may be gated — one the agent does not " +
        "have gates nothing until it does. Refused by name: `invalid_skill_name`, " +
        "`invalid_approver`, `approver_unavailable`, `unknown_role` (no one on this agent's roster " +
        "has that role), `invalid_deadline`, `ephemeral_agent`; and, for a new gate or a new approver, " +
        "`approver_unassigned` (nobody could approve: a person must be assigned in the agent's Access " +
        "tab), `approver_not_shared` (the people who fill it can't open this agent: share it with " +
        "them) or `gate_unavailable` (could not check: try again later). With `primary` and nobody in " +
        "that seat, the agent's owner approves, else its approvers, and never their own request. " +
        "`warnings` names the same two problems on a gate that was kept. " +
        "Needs the agent's owner or an admin; with an agent key, the skill-management permission, " +
        "only on an agent its owner owns, and never on the calling agent itself.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent the skill runs on"),
        skill_name: z.string().describe("Name of the skill to gate"),
        // trinity-enterprise#848: the role id is the backend's ROLE_ID_RE
        // (assignment_provider.py), pinned by tests/unit/test_ent848_gate_map_roles.py.
        approver: z.string().regex(/^(primary|approver|role:[A-Za-z0-9][A-Za-z0-9._-]{0,63})$/).optional()
          .describe("Who approves: `primary` (default), `approver`, or a canon role as `role:<id>`"),
        deadline_hours: z.number().int().min(1).max(168).nullable().optional()
          .describe("Hours an approver has (1-168); null for the 24-hour default"),
      }),
      execute: async (
        args: { agent_name: string; skill_name: string; approver?: string; deadline_hours?: number | null },
        context?: { session?: McpAuthContext }
      ) => {
        const apiClient = getClient(context?.session);
        // Only the fields the caller sent — an omitted field keeps its stored value.
        const body: Record<string, unknown> = {};
        if (args.approver !== undefined) body.approver = args.approver;
        if (args.deadline_hours !== undefined) body.deadline_hours = args.deadline_hours;
        const result = await apiClient.request<unknown>(
          "PUT",
          `/api/agents/${encodeURIComponent(args.agent_name)}/skill-gates/${encodeURIComponent(args.skill_name)}`,
          body
        );
        return JSON.stringify(result, null, 2);
      },
    },

    clearSkillGate: {
      name: "clear_skill_gate",
      description:
        "Remove the approval requirement from a skill on an agent. Idempotent: `changed` is false " +
        "when it was not gated. Clearing a library default on a skill the agent still holds keeps it " +
        "off (`cleared: tombstoned`) until the skill is unassigned. Needs the agent's owner or an " +
        "admin; with an agent key, the skill-management permission, only on an agent its owner owns, " +
        "and never on the calling agent itself — an agent cannot lift its own gate.",
      parameters: z.object({
        agent_name: z.string().describe("Name of the agent the skill runs on"),
        skill_name: z.string().describe("Name of the gated skill"),
      }),
      execute: async (
        { agent_name, skill_name }: { agent_name: string; skill_name: string },
        context?: { session?: McpAuthContext }
      ) => {
        const apiClient = getClient(context?.session);
        const result = await apiClient.request<unknown>(
          "DELETE",
          `/api/agents/${encodeURIComponent(agent_name)}/skill-gates/${encodeURIComponent(skill_name)}`
        );
        return JSON.stringify(result, null, 2);
      },
    },

    // ========================================================================
    // run_skill - Execute a library skill on the dedicated skill runner
    // ========================================================================
    runSkill: {
      name: "run_skill",
      description:
        "Execute a library skill on the platform's skill runner and return its result. " +
        "Use list_runnable_skills first to see which skills you are permitted to run. " +
        "The runner is a separate agent with its own workspace — it cannot see your " +
        "files, so this is for self-contained skills (call an API, generate an " +
        "artifact, process the input you pass). Skills that must operate on YOUR " +
        "workspace have to be assigned to you by an operator instead.",
      parameters: z.object({
        skill_name: z.string().describe("Skill to run, exactly as returned by list_runnable_skills"),
        input: z.string().optional().describe("Input / arguments for the skill"),
      }),
      execute: async (
        { skill_name, input }: { skill_name: string; input?: string },
        context?: { session?: McpAuthContext }
      ) => {
        const apiClient = getClient(context?.session);

        // Server-side enforcement is authoritative — the backend re-checks the
        // per-skill allow-list at dispatch. This pre-check exists only to turn a
        // predictable refusal into a helpful message listing what IS available
        // (the run_playbook shape), never to decide access.
        let available: string[] = [];
        try {
          const runnable = await apiClient.getRunnableSkills();
          if (!runnable.enabled) {
            return toolFailed(context, {
              error: "skill_runner_disabled",
              message: "Skill execution is not enabled on this platform.",
            });
          }
          available = runnable.skills.map((s) => s.name);
          if (!available.includes(skill_name)) {
            return toolFailed(context, {
              error: "skill_not_permitted",
              message: `You are not permitted to run "${skill_name}".`,
              available,
            });
          }
        } catch {
          // Availability lookup failed (feature absent in an OSS build, network
          // hiccup). Fall through and let the backend be the single authority —
          // never fail open into "assume permitted" locally, and never block a
          // legitimate run on a flaky pre-check.
        }

        try {
          const result = await apiClient.runSkill(skill_name, input);
          return JSON.stringify(result, null, 2);
        } catch (e) {
          return toolFailed(context, {
            error: "skill_run_failed",
            message: e instanceof Error ? e.message : String(e),
            ...(available.length ? { available } : {}),
          });
        }
      },
    },

    // ========================================================================
    // list_runnable_skills - What THIS agent may execute on the runner
    // ========================================================================
    listRunnableSkills: {
      name: "list_runnable_skills",
      description:
        "List the skills you are permitted to execute via run_skill. This is your " +
        "own permitted set, not the whole library — an operator decides which " +
        "skills each agent may run.",
      parameters: z.object({}),
      execute: async (_params: unknown, context?: { session?: McpAuthContext }) => {
        const apiClient = getClient(context?.session);
        try {
          const runnable = await apiClient.getRunnableSkills();
          return JSON.stringify({
            enabled: runnable.enabled,
            count: runnable.skills.length,
            skills: runnable.skills,
            ...(runnable.enabled
              ? {}
              : { message: "Skill execution is not enabled on this platform." }),
          }, null, 2);
        } catch (e) {
          // Honest, distinct status — an OSS build has no runner at all, which
          // is different from "you have no grants".
          return JSON.stringify({
            enabled: false,
            count: 0,
            skills: [],
            message: "Skill execution is not available on this platform.",
            detail: e instanceof Error ? e.message : String(e),
          }, null, 2);
        }
      },
    },
  };
}
