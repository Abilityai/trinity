/**
 * Declared workflows (trinity-enterprise#1550): the tools over a platform-run
 * workflow an edition module may provide. Not the agent-owned pipelines of
 * `pipelines.ts` (#919): those stay the agent's, and these tools never touch
 * them.
 *
 * A workflow is an ordered run through named stations that a person declares
 * once. Each station is one agent running one playbook, with typed inputs and
 * typed outputs.
 *
 * Doors, picked by the key's scope from an allow-list (#848, #2323):
 * - reads (list/get declarations, list/get runs, what waits): a person's own user key or
 *   an agent's own key; the backend narrows an agent key to workflows it is a
 *   station of or a named starter of, and answers unknown and not-yours with one 404.
 * - start a run: a person's own user key, or an agent's own key when a person
 *   named that agent on the workflow as one that may start it; the backend
 *   decides an agent key's start (trinity-enterprise#1655), with the turn the
 *   agent is acting in sent as `X-Trinity-Execution-Id`.
 * - a person's acts (declare, new version, approve, reject, withdraw,
 *   pause, resume, cancel, retry a stopped step, approve or reject an approval
 *   step, set a workflow's limits): a person's own user key
 *   only. Overriding a stopped step has no tool: it is a person's act on an
 *   interactive session only (trinity-enterprise#1552). An agent key is
 *   refused by name in the tool, before any request is sent.
 * - record-output: an agent's own key only, from inside the step's live turn;
 *   the turn id is the platform-supplied execution id of THIS request (#2392),
 *   never a tool parameter.
 * System, ops, connector, delegate and any future scope are listed none, and
 * refused in the tool if they call anyway.
 *
 * License-blind: a 404 on the list is a build without the module; a string 403
 * an unlicensed one. Refusal codes from the backend pass through by name.
 */

import { z } from "zod";
import { TrinityClient, ApiError } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { accessDenied, agentKeyToolAccess, HUMAN_ONLY_KEYS_NOT_SHOWN, humanOnlyToolAccess, projectToolAccess } from "../access.js";
import { toolFailed, type ToolCallContext } from "../audit.js";

const BASE = "/api/enterprise/workflows";
// ToolCallContext: the per-call context withAudit reads the outcome stamp from (#2807, #4026).
type Ctx = (ToolCallContext & { session?: McpAuthContext }) | undefined;

/** A refusal decided in the tool: no request was sent. */
class ToolRefusal extends Error {
  constructor(readonly code: string, message: string) {
    super(message);
  }
}

const KEY_NOT_SUPPORTED = "Declared-workflow tools take a person's own user key or an agent's own key.";
const NEVER_RESENT =
  " A run step is never re-sent by the platform: a step whose work may have started and did not finish stops the run with a named reason, and only a person starts it again.";
const PERSON_WHO_MAY_CALL =
  " WHO MAY CALL: a person, as themself, with their own user-scoped key. " + HUMAN_ONLY_KEYS_NOT_SHOWN.person +
  " An agent key that calls it anyway is refused by name (`persons_act`) before any request is sent.";
// trinity-enterprise#1655: the one act an agent key may take, and only where a person allowed it.
const START_WHO_MAY_CALL =
  " WHO MAY CALL: a person, as themself, with their own user-scoped key; or an agent, with its own key, when a " +
  "person who saved the workflow names it as one that may start it, in the version that runs now. An agent may " +
  "start it only in its owner's own turn: a turn for a person it is shared with or for a visitor is refused " +
  "(`agent_turn_not_owner`), as is an agent not named (`agent_not_a_starter`) and a chain of agents too deep " +
  "(`chain_too_deep`); the run records the agent as its starter and the person who saved that version as " +
  "answerable. Fields, limits and `idempotency_key` work as for a person. System, ops, connector and delegate " +
  "keys are not shown it.";
const READ_WHO_MAY_CALL =
  " WHO MAY CALL: a person's own user key (workflows they own, stop, administer or name an agent of) or an agent's own key (only workflows it is a station of, or one a person named it as able to start). Unknown and not-yours are one not-found answer. System, ops, connector and delegate keys are not shown it.";
const RECORD_WHO_MAY_CALL =
  " WHO MAY CALL: the step's own agent, with its own key, from inside the step's live turn. A person's key is refused by name (`agent_key_only`) before any request is sent; the backend refuses a turn that is not the step's live execution (`turn_not_live`).";

// ent#1549 (D6): an agent is told elsewhere never to reach for the coding
// harness's `Workflow` tool; every tool an agent key is shown (the five reads
// and record-output) says these are a different thing.
const NOT_THE_HARNESS =
  " A Trinity workflow is declared by a person and run by the platform; it is not the coding harness's `Workflow` tool.";

const id = (what: string) => z.string().min(1).max(200).describe(what);
const workflowId = id("The workflow id (from list_declared_workflows).");
const versionId = id("The version id (from get_declared_workflow).");
const stationKey = id("The station key, as declared.");
const runId = id("The run id (from list_workflow_runs or start_workflow_run).");

// trinity-enterprise#1655: a field's type, and one value of a step's `with`.
const FIELD_TYPES = ["string", "number", "integer", "boolean", "object", "array"] as const;
const fieldType = z.enum(FIELD_TYPES);
const withValue = z.union([
  z.object({ value: z.union([z.string(), z.number(), z.boolean(), z.null()]) }).strict(),
  z.object({ from: z.object({ step: z.string().min(1).max(64), field: z.string().min(1).max(64) }).strict() }).strict(),
  z.object({ start: z.string().min(1).max(64) }).strict(),
]);

// trinity-enterprise#1553 M5: an approval station (`kind: "approval"`, an
// `approver`, no agent or playbook) and the top-level `limits` block pass
// through to the backend unchanged; the backend validates them and its
// refusals come back by their own code.
const station = z.object({
  key: z.string().min(1).max(64),
  // trinity-enterprise#1551: a readable name for people; absent, one is made from the key.
  name: z.string().min(1).max(80).optional().describe(
    "A readable name people see for this step (1-80 characters). Optional: left out, one is made from the key."),
  kind: z.enum(["playbook", "approval"]).optional().describe(
    "`playbook` (the default) runs a playbook; `approval` runs nothing and waits for a person in its approver role."),
  agent: z.string().min(1).max(200).optional().describe("The station's agent. Required for a playbook station."),
  playbook: z.string().min(1).max(200).optional().describe(
    "The playbook the station runs, as /name. Required for a playbook station. Gated playbooks are refused at save."),
  approver: z.object({ role: z.string().min(1).max(64), agent: z.string().min(1).max(200) }).passthrough().optional()
    .describe("Approval station only: the role whose people decide, resolved on that one agent (`approver` or `primary`)."),
  irreversible: z.boolean().optional().describe(
    "Playbook station only: its work cannot be undone; it must name an approval station in its own `after`."),
  after: z.array(z.string().min(1).max(64)).max(32).optional().describe("Station keys this one waits for."),
  // ent#1549 review 5: a saved station reads back `when: null` and `check: null`; both travel back as read.
  when: z.record(z.string(), z.unknown()).nullable().optional().describe(
    "Run this station only when one field equals one value: `{field, equals}`, where `field` is a field an earlier " +
    "station it runs after declares in its `outputs`, and `equals` is a text, number, true/false or null of that " +
    "field's type. Otherwise the station is skipped. Null or left out: it always runs."),
  check: z.string().min(1).max(200).nullable().optional().describe("A check playbook whose recorded verdict must say pass."),
  // trinity-enterprise#1655: the station's typed fields by their declared names, and the author's part of a step.
  inputs: z.record(z.string(), fieldType).optional().describe(
    "Playbook station only: the fields this station takes from the run, field name -> type (" + FIELD_TYPES.join(", ") + ")."),
  outputs: z.record(z.string(), fieldType).optional().describe(
    "Playbook station only: the fields this station records as its output, field name -> type (" + FIELD_TYPES.join(", ") +
    "). A later station's `when` or `with.from` may read only a field an earlier station declares here."),
  instructions: z.string().max(1200).optional().describe(
    "Playbook station only: the author's instructions, sent with the step (at most 1,200 characters). Saved with the " +
    "version and shown to the owner who agrees. A script playbook takes values only, so a script station refuses them."),
  with: z.record(z.string(), withValue).optional().describe(
    "Playbook station only: fixed values for the playbook's parameters, parameter name -> exactly one of " +
    "`{value: text | number | true/false | null}`, `{from: {step, field}}` (an output an earlier station declares) or " +
    "`{start: field}` (a field the run was started with). A name may not also be in `inputs`."),
}).passthrough();
const definition = {
  slug: z.string().min(1).max(64),
  name: z.string().min(1).max(200),
  stations: z.array(station).min(1).max(50),
  // ent#1549 review 5: what get_workflow_form reads back (null when none, or a role on one agent) saves back as read.
  stop_owner: z.union([
    z.string().max(320),
    z.object({ role: z.string().min(1).max(200), agent: z.string().min(1).max(200) }).strict(),
    z.null(),
  ]).optional().describe(
    "Who may also start, pause and cancel: one person's email, or `{role: \"role:<id>\", agent}` (a role on that " +
    "one agent), or null for none."),
  // ent#1549 review 5: the schedule and the starters are part of the definition; a save without them drops them.
  schedule: z.object({ cron: z.string().min(1).max(200), enabled: z.boolean().optional() }).strict().optional().describe(
    "When runs start by themselves: `{cron, enabled}`, a five-field cron read in UTC. Left out of a save, the saved " +
    "schedule is dropped and the workflow starts only by hand."),
  starters: z.array(z.string().min(1).max(200)).max(50).nullable().optional().describe(
    "The agents that may start a run, by name. Left out of a save (or null), no agent may start it."),
  limits: z.record(z.string(), z.unknown()).optional().describe(
    "Optional, at the first declaration: `open_runs`, `waiting_approvals`, `starts: {count, per: hour|day}`. " +
    "A later save never changes the limits (refused `limits_change_by_save` when they differ); use set_workflow_limits."),
};

function parseError(e: unknown): { status?: number; code?: string; message: string; detailIsString: boolean } {
  if (e instanceof ToolRefusal) return { code: e.code, message: e.message, detailIsString: false };
  const raw = e instanceof Error ? e.message : String(e);
  const status = e instanceof ApiError ? e.status : undefined;
  const m = raw.match(/^API error \(\d+\): ([\s\S]*)$/);
  let code: string | undefined;
  let message = raw;
  let detailIsString = false;
  if (m) {
    try {
      const detail = (JSON.parse(m[1]) as { detail?: unknown })?.detail;
      if (detail && typeof detail === "object" && !Array.isArray(detail)) {
        const d = detail as { code?: unknown; message?: unknown };
        if (typeof d.code === "string") code = d.code;
        if (typeof d.message === "string") message = d.message;
      } else if (typeof detail === "string") {
        detailIsString = true;
        message = detail;
      }
    } catch {
      // not JSON: keep the raw message
    }
  }
  return { status, code, message, detailIsString };
}

const ok = (data: unknown): string => JSON.stringify(data, null, 2);
/**
 * The caller's envelope, and the audit outcome stamped on this call (ent#1549
 * review 10): a refusal decided in the tool and a backend 401/403 are denials
 * (`accessDenied`); any other failure is a failure (`toolFailed`). Before, every
 * returned refusal here was audited `success: true`.
 */
const fail = (e: unknown, ctx: Ctx): string => {
  const { status, code, message, detailIsString } = parseError(e);
  let error = message;
  if (!code && status === 404) error = "Declared workflows are not available on this platform, or nothing with this id is yours to see.";
  else if (status === 403 && detailIsString && /is not licensed/.test(message)) error = "Declared workflows are not licensed for this instance.";
  const envelope = { success: false, error, ...(code ? { code } : {}) };
  if (e instanceof ToolRefusal) return accessDenied(ctx, envelope, e.code);
  const reason = status === undefined ? undefined : `HTTP ${status}${code ? `: ${code}` : ""}`;
  if (status === 401 || status === 403) return accessDenied(ctx, envelope, reason);
  return toolFailed(ctx, envelope, reason);
};

const enc = encodeURIComponent;

export function createDeclaredWorkflowTools(client: TrinityClient, requireApiKey: boolean) {
  const keyed = (session?: McpAuthContext): TrinityClient => {
    if (!requireApiKey) return client;
    if (!session?.mcpApiKey) throw new Error("MCP API key authentication required but no API key found in request context");
    const c = new TrinityClient(client.getBaseUrl());
    c.setToken(session.mcpApiKey);
    return c;
  };
  const keyless = (ctx: Ctx) => ctx?.session?.scope === undefined && !requireApiKey;

  /** Reads: a person's own user key or an agent's own key. */
  const reader = (ctx: Ctx): TrinityClient => {
    const scope = ctx?.session?.scope;
    if (keyless(ctx) || scope === "user" || scope === "agent") return keyed(ctx?.session);
    throw new ToolRefusal("key_not_supported", KEY_NOT_SUPPORTED);
  };
  /** A person's act: a person's own user key only; an agent key is refused by name. */
  const person = (ctx: Ctx, act: string): TrinityClient => {
    const scope = ctx?.session?.scope;
    if (scope === "agent") {
      throw new ToolRefusal("persons_act",
        `${act} is a person's act; an agent's key can't do it. Ask a person with ask_operator.`);
    }
    if (keyless(ctx) || scope === "user") return keyed(ctx?.session);
    throw new ToolRefusal("key_not_supported", KEY_NOT_SUPPORTED);
  };
  /** Record-output: an agent's own key only, in its live turn. */
  const stepAgent = (ctx: Ctx): { c: TrinityClient; turn?: string } => {
    const scope = ctx?.session?.scope;
    if (scope === "user") {
      throw new ToolRefusal("agent_key_only",
        "Only the step's own agent records its output, from inside the step's turn; a person's key can't.");
    }
    if (keyless(ctx) || scope === "agent") return { c: keyed(ctx?.session), turn: ctx?.session?.executionId };
    throw new ToolRefusal("key_not_supported", KEY_NOT_SUPPORTED);
  };

  const get = (c: TrinityClient, path: string) => c.request<unknown>("GET", path);
  const send = (c: TrinityClient, method: string, path: string, body?: unknown, headers?: Record<string, string>) =>
    c.request<unknown>(method, path, body, false, undefined, headers);

  const run = async (ctx: Ctx, fn: () => Promise<unknown>) => {
    try {
      return ok(await fn());
    } catch (e) {
      return fail(e, ctx);
    }
  };

  const stationAct = (verb: "approve" | "reject" | "withdraw", what: string, refuses: string) => ({
    name: `${verb}_workflow_station`,
    canAccess: humanOnlyToolAccess("person"),
    description:
      `${what} Refuses: a caller who does not own the station's agent and is not an admin (one not-found answer), ` +
      `${refuses}. Every refusal is recorded with the person in the run record.` + NEVER_RESENT + PERSON_WHO_MAY_CALL,
    parameters: z.object({ workflow_id: workflowId, version_id: versionId, station_key: stationKey }),
    execute: async (p: { workflow_id: string; version_id: string; station_key: string }, ctx?: Ctx) =>
      run(ctx, async () => send(person(ctx, `${verb[0].toUpperCase()}${verb.slice(1)} a station`), "POST",
        `${BASE}/${enc(p.workflow_id)}/versions/${enc(p.version_id)}/stations/${enc(p.station_key)}/${verb}`)),
  });

  return {
    // ------------------------------------------------------------------ reads
    list_declared_workflows: {
      name: "list_declared_workflows",
      canAccess: projectToolAccess,
      description:
        "List the declared workflows you may see: platform-run workflows a person declared, each a list of stations " +
        "(an agent and one playbook call). Not the agent-owned pipelines an agent publishes in its own files " +
        "(list_agent_pipelines). Archived workflows are left out; pass `archived: true` to list only those. " +
        "Refuses system, ops, connector and delegate keys in the tool; a build without the " +
        "module answers not available." + NEVER_RESENT + READ_WHO_MAY_CALL + NOT_THE_HARNESS,
      // ent#1549 review 9: the module lists archived workflows only with `archived=true`.
      parameters: z.object({
        archived: z.boolean().optional().describe("true: list only archived workflows. Left out: the ones not archived."),
      }),
      execute: async (p: { archived?: boolean }, ctx?: Ctx) =>
        run(ctx, async () => get(reader(ctx), p.archived ? `${BASE}?archived=true` : BASE)),
    },
    get_declared_workflow: {
      name: "get_declared_workflow",
      canAccess: projectToolAccess,
      description:
        "Read one declared workflow: its versions, each version's stations and each station's approval state. " +
        "Refuses (one not-found answer) a workflow that does not exist or is not yours to see." + NEVER_RESENT +
        READ_WHO_MAY_CALL + NOT_THE_HARNESS,
      parameters: z.object({ workflow_id: workflowId }),
      execute: async (p: { workflow_id: string }, ctx?: Ctx) =>
        run(ctx, async () => get(reader(ctx), `${BASE}/${enc(p.workflow_id)}`)),
    },
    list_workflow_runs: {
      name: "list_workflow_runs",
      canAccess: projectToolAccess,
      description:
        "List a declared workflow's runs, newest first, each with its number within the workflow (`run_no`, " +
        "1 for the first run, never reused) and its steps' states and wait reasons. Refuses " +
        "(one not-found answer) a workflow that does not exist or is not yours to see." + NEVER_RESENT + READ_WHO_MAY_CALL +
        NOT_THE_HARNESS,
      parameters: z.object({ workflow_id: workflowId, limit: z.number().int().min(1).max(200).optional() }),
      execute: async (p: { workflow_id: string; limit?: number }, ctx?: Ctx) =>
        run(ctx, async () => get(reader(ctx), `${BASE}/${enc(p.workflow_id)}/runs${p.limit ? `?limit=${p.limit}` : ""}`)),
    },
    get_workflow_run: {
      name: "get_workflow_run",
      canAccess: projectToolAccess,
      description:
        "Read one run: its number within the workflow (`run_no`), its state, why it stopped (a named reason and " +
        "station), and each step's state, attempt and " +
        "wait reason. A stopped run carries `stop_item`: whether its Inbox item is pending, and while none could be " +
        "raised, the count of tries and the last try. Refuses (one not-found answer) a run that does not exist or " +
        "is not yours to see." +
        NEVER_RESENT + READ_WHO_MAY_CALL + NOT_THE_HARNESS,
      parameters: z.object({ run_id: runId }),
      execute: async (p: { run_id: string }, ctx?: Ctx) =>
        run(ctx, async () => get(reader(ctx), `${BASE}/runs/${enc(p.run_id)}`)),
    },

    get_workflow_measures: {
      name: "get_workflow_measures",
      canAccess: projectToolAccess,
      description:
        "Read one workflow's measures over a period (trinity-enterprise#1554): how long a completed run typically " +
        "takes and how long the slowest 1 in 10 take (left empty when too few runs completed), how many started, " +
        "finished, stopped, were cancelled or rejected, how many finished right the first time, each step's typical " +
        "time, retries, person wait and AI cost (null when not recorded; token counts are not kept), where runs " +
        "waited longest on a person, and typical time per day with the day each version began. Give the workflow's " +
        "`slug`, `days` (1 to 365, default 30) and optionally `version` (a version number of this workflow; any " +
        "other is refused by name). Refuses (one not-found answer) a workflow that does not exist or is not yours " +
        "to see." + NEVER_RESENT + READ_WHO_MAY_CALL + NOT_THE_HARNESS,
      parameters: z.object({
        slug: z.string().min(1).max(200).describe("The workflow's slug (from list_declared_workflows)."),
        days: z.number().int().min(1).max(365).optional().describe("The period in days, 1 to 365. Default 30."),
        version: z.string().min(1).max(200).optional().describe(
          "Only runs of this version: its number (\"3\") or id. Omit for every version."),
      }),
      execute: async (p: { slug: string; days?: number; version?: string }, ctx?: Ctx) =>
        run(ctx, async () => {
          const q = new URLSearchParams();
          if (p.days !== undefined) q.set("days", String(p.days));
          if (p.version !== undefined) q.set("version", p.version);
          const qs = q.toString();
          return get(reader(ctx), `${BASE}/by-slug/${enc(p.slug)}/measures${qs ? `?${qs}` : ""}`);
        }),
    },

    list_workflow_waiting: {
      name: "list_workflow_waiting",
      canAccess: projectToolAccess,
      description:
        "List what waits on a person, oldest first with its age in seconds: approval steps waiting for their role " +
        "(how many times asked, whether the ask sits with the admin seat), stations nobody has granted yet, " +
        "stopped runs, and starts waiting for room (their position and the limit that holds them); plus each " +
        "workflow's limits and current counts. Give `workflow_id` for one workflow, or none for every workflow you " +
        "may see. Names no approver. Refuses (one not-found answer) a workflow that does not exist or is not yours " +
        "to see." + NEVER_RESENT + READ_WHO_MAY_CALL + NOT_THE_HARNESS,
      parameters: z.object({ workflow_id: workflowId.optional() }),
      execute: async (p: { workflow_id?: string }, ctx?: Ctx) =>
        run(ctx, async () => get(reader(ctx), p.workflow_id ? `${BASE}/${enc(p.workflow_id)}/waiting` : `${BASE}/waiting`)),
    },

    // ------------------------------------------------------- a person's acts
    declare_workflow: {
      name: "declare_workflow",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Declare a workflow as the person you are. A station on an agent you own (or any, as an admin) is approved " +
        "at save; any other station waits for its agent's owner, who is asked. Refuses by name: an agent you can't " +
        "open (not found), a playbook the agent lacks (`playbook_not_found`) or that is gated (`playbook_gated`), " +
        "a cycle or unknown station in `after`, a duplicate station, a `when` that is not one field equality, too many " +
        "stations, and a pending station whose owner nobody can be asked (`station_approver_unreachable`)." +
        NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object(definition).passthrough(),
      execute: async (p: Record<string, unknown>, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Declaring a workflow"), "POST", BASE, p)),
    },
    save_workflow_version: {
      name: "save_workflow_version",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Save a new version of a declared workflow. Once every station is approved, new starts use it at once; open " +
        "runs finish on the version they started on. A save replaces the whole definition: send every key " +
        "get_workflow_form read (its `schedule` and `starters` too), or the saved schedule stops and the named " +
        "starters lose their right to start. Refuses everything declare_workflow refuses, and a caller who " +
        "may not change this workflow (one not-found answer)." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ workflow_id: workflowId, ...definition }).passthrough(),
      execute: async (p: { workflow_id: string } & Record<string, unknown>, ctx?: Ctx) => {
        const { workflow_id, ...body } = p;
        return run(ctx, async () => send(person(ctx, "Saving a workflow version"), "PUT", `${BASE}/${enc(workflow_id)}`, body));
      },
    },
    // trinity-enterprise#1655: the reads behind the create-and-change form, a person's own (writes nothing).
    get_workflow_catalog: {
      name: "get_workflow_catalog",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Read what a workflow can be built from, as the person you are: each agent you can open with its playbooks " +
        "(name, description, whether it is a script, its argument hint, the parameters and results it declares, and " +
        "whether a workflow may run it), who must agree for each agent, the limits' defaults and ceilings, and " +
        "ready examples resolved against your agents. Writes nothing. Refuses by name: a key that is not a person's " +
        "(`person_required`)." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({}),
      execute: async (_p: Record<string, never>, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Reading the workflow catalog"), "GET", `${BASE}/catalog`)),
    },
    get_workflow_form: {
      name: "get_workflow_form",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Read a declared workflow as the form changes it: the latest saved version's definition (send it back to " +
        "save_workflow_version whole, its `schedule` and `starters` included, changing only what you mean to; a key " +
        "left out is dropped from the new version), the standing limits with their defaults and ceilings, " +
        "and whether it can be changed here (`editable`, with the sentence why not). Writes nothing. Refuses by name: " +
        "a key that is not a person's, and a workflow you may not see (one not-found answer)." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ workflow_id: workflowId }),
      execute: async (p: { workflow_id: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Reading a workflow's form"), "GET", `${BASE}/${enc(p.workflow_id)}/form`)),
    },
    check_workflow: {
      name: "check_workflow",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Check a declaration without saving it: every refusal a save would meet, each with the station it belongs " +
        "to, and who must agree for each agent. Give `workflow_id` to check it as a new version of that workflow. " +
        "Writes nothing and raises no ask. Refuses by name: a key that is not a person's; a declaration's own refusals " +
        "come back in the answer, not as a refusal." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ workflow_id: workflowId.optional(), ...definition }).passthrough(),
      execute: async (p: { workflow_id?: string } & Record<string, unknown>, ctx?: Ctx) => {
        const { workflow_id, ...body } = p;
        const q = workflow_id ? `?workflow_id=${enc(workflow_id)}` : "";
        return run(ctx, async () => send(person(ctx, "Checking a workflow"), "POST", `${BASE}/check${q}`, body));
      },
    },
    approve_workflow_station: stationAct("approve",
      "Approve a pending station: its agent may then run that one playbook when a run reaches it.",
      "a station that is not pending"),
    reject_workflow_station: stationAct("reject",
      "Reject a pending station: the version cannot run.",
      "a station that is not pending"),
    withdraw_workflow_station: stationAct("withdraw",
      "Withdraw an approved station: the version is withdrawn and its open runs stop at their next station; a step already running is never killed.",
      "a station that is not approved"),
    start_workflow_run: {
      name: "start_workflow_run",
      canAccess: projectToolAccess,
      description:
        "Start a run of a declared workflow on its active version, as the person you are (its owner, stop owner or " +
        "an admin), or as an agent a person named on the workflow as one that may start it. Pass `idempotency_key` to make a retried call safe: the same key answers with the run it already " +
        "made (`replayed: true`), never a second run. A start over the workflow's open-run or waiting-approval " +
        "limit, or behind a start already waiting, waits in order: the run comes back with state `queued`, its " +
        "`position` and the `limit` that holds it, and enters by itself when there is room. Refuses by name: a " +
        "paused workflow, no active version, too many starts in the period (`start_limit_reached`, with " +
        "`retry_after`), a full waiting line (`start_queue_full`), a non-manual trigger, and a caller who may not " +
        "start it." + NEVER_RESENT + START_WHO_MAY_CALL + NOT_THE_HARNESS,
      parameters: z.object({
        workflow_id: workflowId,
        fields: z.record(z.string(), z.unknown()).optional().describe("The run's input fields, passed to stations as data."),
        idempotency_key: z.string().min(1).max(200).optional(),
      }),
      execute: async (p: { workflow_id: string; fields?: Record<string, unknown>; idempotency_key?: string }, ctx?: Ctx) =>
        run(ctx, async () => {
          const c = reader(ctx);
          const headers: Record<string, string> = {};
          if (p.idempotency_key) headers["Idempotency-Key"] = p.idempotency_key;
          // trinity-enterprise#1655: an agent's start is judged on the turn it is acting in.
          if (ctx?.session?.scope === "agent" && ctx.session.executionId) headers["X-Trinity-Execution-Id"] = ctx.session.executionId;
          return send(c, "POST", `${BASE}/${enc(p.workflow_id)}/runs`, { fields: p.fields ?? {} },
            Object.keys(headers).length ? headers : undefined);
        }),
    },
    pause_workflow: {
      name: "pause_workflow",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Pause a declared workflow: no new start, and open runs admit no next station. `live_steps` says what " +
        "happens to a step already running: `finish` (the default) lets it finish with its real result; `end_now` " +
        "ends it, and it runs again as a new attempt on resume. Refuses a caller who is not its owner, stop owner " +
        "or an admin (one not-found answer), and any other mode (`pause_mode_invalid`)." +
        NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({
        workflow_id: workflowId,
        live_steps: z.enum(["finish", "end_now"]).optional()
          .describe("What happens to a step already running: finish (default) or end_now."),
      }),
      execute: async (p: { workflow_id: string; live_steps?: "finish" | "end_now" }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Pausing a workflow"), "POST", `${BASE}/${enc(p.workflow_id)}/pause`,
          p.live_steps ? { live_steps: p.live_steps } : undefined)),
    },
    resume_workflow: {
      name: "resume_workflow",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Resume a paused declared workflow: starts are allowed again and open runs admit their next station. It " +
        "does not restart a stopped run. Refuses a caller who is not its owner, stop owner or an admin." +
        NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ workflow_id: workflowId }),
      execute: async (p: { workflow_id: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Resuming a workflow"), "POST", `${BASE}/${enc(p.workflow_id)}/resume`)),
    },
    // trinity-enterprise#1655: archive and restore, never delete
    archive_workflow: {
      name: "archive_workflow",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Archive a declared workflow: its schedule stops firing, no run starts, it leaves the default list, and " +
        "its runs, steps, setup history and measures stay readable. Nothing is deleted and its name stays taken. " +
        "Archiving an archived workflow answers the same state. Refuses by name while a run is running or " +
        "waiting to start (`archive_run_open`), and a caller who is not its owner, stop owner or an admin." +
        NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ workflow_id: workflowId }),
      execute: async (p: { workflow_id: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Archiving a workflow"), "POST", `${BASE}/${enc(p.workflow_id)}/archive`)),
    },
    restore_workflow: {
      name: "restore_workflow",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Restore an archived workflow. It comes back paused, never running: its schedule fires again only after " +
        "a person resumes it. Restoring a workflow that is not archived answers the same state. Refuses a caller " +
        "who is not its owner, stop owner or an admin." +
        NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ workflow_id: workflowId }),
      execute: async (p: { workflow_id: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Restoring a workflow"), "POST", `${BASE}/${enc(p.workflow_id)}/restore`)),
    },
    cancel_workflow_run: {
      name: "cancel_workflow_run",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Cancel a run that is running, stopped or queued (waiting to start): it ends `cancelled`, nothing new is " +
        "admitted and its queued or running executions are ended. Refuses a run that has already ended " +
        "(`run_already_ended`) and a caller who is not the workflow's owner, stop owner or an admin. Cancelling from a " +
        "stop, pass its `stop_no` (from the run or the stop item): once that stop is decided the cancel is refused " +
        "`stop_already_decided` and the run is left as the decision made it." +
        NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({
        run_id: runId,
        stop_no: z.number().int().min(0).optional()
          .describe("The stop you are cancelling from; the cancel is refused if the run has already left it."),
      }),
      execute: async (p: { run_id: string; stop_no?: number }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Cancelling a workflow run"), "POST", `${BASE}/runs/${enc(p.run_id)}/cancel`,
          p.stop_no === undefined ? undefined : { stop_no: p.stop_no })),
    },
    retry_workflow_step: {
      name: "retry_workflow_step",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Retry the stopped step of a stopped run, as the person you are (the workflow's owner, its stop owner or " +
        "an admin): a new attempt of that one step, sent the inputs the stopped attempt was sent; steps already " +
        "accepted or skipped are not run again. A stop whose work may have started needs " +
        "`acknowledge_may_have_acted: true`. Pass `idempotency_key` to make a retried call safe: the same key " +
        "answers with the decision already made (`replayed: true`). Refuses by name: a run that is not stopped, a " +
        "stop already decided (naming the winning act), a step past the retry limit, a paused workflow, a withdrawn " +
        "version, a stop that cannot be retried, and a caller who may not." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({
        run_id: runId,
        acknowledge_may_have_acted: z.boolean().optional()
          .describe("Confirm you know the stopped step's work may have started and may run again."),
        idempotency_key: z.string().min(1).max(200).optional(),
      }),
      execute: async (p: { run_id: string; acknowledge_may_have_acted?: boolean; idempotency_key?: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Retrying a workflow step"), "POST", `${BASE}/runs/${enc(p.run_id)}/retry`,
          p.acknowledge_may_have_acted === undefined ? {} : { acknowledge_may_have_acted: p.acknowledge_may_have_acted },
          p.idempotency_key ? { "Idempotency-Key": p.idempotency_key } : undefined)),
    },

    approve_workflow_step: {
      name: "approve_workflow_step",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Approve a run's waiting approval step, as a person seated now in the step's role on its agent (or, once " +
        "the ask was moved to the admin seat, an admin): the stations after it are admitted. Pass " +
        "`idempotency_key` to make a retried call safe within the same round (`replayed: true`). Refuses by name: " +
        "a caller not seated (`approver_not_seated`), the person who started the run when the approval releases " +
        "an irreversible station (`approver_is_starter`), a step already decided (`approval_already_decided`, " +
        "naming the act that stands), a run that is not running (`run_not_running`), an approver agent re-created or " +
        "re-owned since it was approved for the station (`station_agent_changed`; the run keeps waiting), a station " +
        "that is not an approval station (`station_not_an_approval`), and a run you may not see (one not-found " +
        "answer)." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({ run_id: runId, station_key: stationKey, idempotency_key: z.string().min(1).max(200).optional() }),
      execute: async (p: { run_id: string; station_key: string; idempotency_key?: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Approving a workflow step"), "POST",
          `${BASE}/runs/${enc(p.run_id)}/steps/${enc(p.station_key)}/approve`, undefined,
          p.idempotency_key ? { "Idempotency-Key": p.idempotency_key } : undefined)),
    },
    reject_workflow_step: {
      name: "reject_workflow_step",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Reject a run's waiting approval step, as a person seated now in the step's role (or, once the ask was moved " +
        "to the admin seat, an admin): the run ends `rejected`, its unreached steps are cancelled, and there is no " +
        "way back (start a new run). Optional `reason`, 1 to 2000 characters (`reason_invalid` otherwise). Refuses " +
        "everything approve_workflow_step refuses except `approver_is_starter` (a starter may reject), including " +
        "`station_agent_changed`." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({
        run_id: runId, station_key: stationKey,
        reason: z.string().min(1).max(2000).optional().describe("Why, recorded with the decision."),
        idempotency_key: z.string().min(1).max(200).optional(),
      }),
      execute: async (p: { run_id: string; station_key: string; reason?: string; idempotency_key?: string }, ctx?: Ctx) =>
        run(ctx, async () => send(person(ctx, "Rejecting a workflow step"), "POST",
          `${BASE}/runs/${enc(p.run_id)}/steps/${enc(p.station_key)}/reject`,
          p.reason === undefined ? undefined : { reason: p.reason },
          p.idempotency_key ? { "Idempotency-Key": p.idempotency_key } : undefined)),
    },
    set_workflow_limits: {
      name: "set_workflow_limits",
      canAccess: humanOnlyToolAccess("person"),
      description:
        "Change a declared workflow's limits, as its owner or an admin: `open_runs` (runs open at once), " +
        "`waiting_approvals` (runs waiting on an approval at once) and `starts` (`count` per `hour` or `day`). " +
        "Name only the ones to change. A raise lets waiting starts in. Refuses by name: a value below 1 " +
        "(`limit_invalid`), above the ceiling (`limit_above_ceiling`), a caller who is not the owner or an admin " +
        "(`not_workflow_owner`, or one not-found answer)." + NEVER_RESENT + PERSON_WHO_MAY_CALL,
      parameters: z.object({
        workflow_id: workflowId,
        open_runs: z.number().int().min(1).optional().describe("Runs open at once."),
        waiting_approvals: z.number().int().min(1).optional().describe("Runs waiting on an approval at once."),
        starts: z.object({ count: z.number().int().min(1), per: z.enum(["hour", "day"]) }).optional()
          .describe("Starts accepted per period."),
      }),
      execute: async (p: { workflow_id: string } & Record<string, unknown>, ctx?: Ctx) => {
        const { workflow_id, ...body } = p;
        return run(ctx, async () => send(person(ctx, "Setting a workflow's limits"), "PUT",
          `${BASE}/${enc(workflow_id)}/limits`, body));
      },
    },

    // ------------------------------------------------------ the step's agent
    record_workflow_step_output: {
      name: "record_workflow_step_output",
      canAccess: agentKeyToolAccess,
      description:
        "Record your step's output (a JSON object of the station's declared fields) from inside the step's own " +
        "turn. A check station records `{\"verdict\": \"pass\"}` to pass; anything else fails the check. Refuses: a " +
        "turn that is not the step's live execution (`turn_not_live`), a delegated child recording for its parent, " +
        "and output that is not an object." + NEVER_RESENT + RECORD_WHO_MAY_CALL + NOT_THE_HARNESS,
      parameters: z.object({ run_id: runId, station_key: stationKey, output: z.record(z.string(), z.unknown()) }),
      execute: async (p: { run_id: string; station_key: string; output: Record<string, unknown> }, ctx?: Ctx) =>
        run(ctx, async () => {
          const { c, turn } = stepAgent(ctx);
          return send(c, "POST", `${BASE}/runs/${enc(p.run_id)}/steps/${enc(p.station_key)}/output`,
            { output: p.output }, turn ? { "X-Trinity-Execution-Id": turn } : undefined);
        }),
    },
  };
}
