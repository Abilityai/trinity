/**
 * Per-agent MCP connector tools (ent#46, + #848 inline email auth).
 *
 * Three kinds of caller reach these tools, and they resolve BOTH the agent and
 * the backend credential differently:
 *
 *   1. **Connector key** (ent#46) — bound to exactly one agent server-side.
 *      The agent comes from the auth context, never from a tool argument, so
 *      the key can only ever reach its own agent. The backend independently
 *      fences connector keys to that agent and refuses owner operations.
 *
 *   2. **Email-verified anonymous session** (#848) — holds no API key at all.
 *      The agent is chosen from the set shared with the verified email, so
 *      these tools take an OPTIONAL `agent` argument: unambiguous when exactly
 *      one agent is available, required when several are. Backend calls go
 *      over the internal surface carrying the verified email, and the backend
 *      re-gates every one of them on that email's own access — the tool
 *      argument is a selection among already-authorized agents, never a way to
 *      reach an unauthorized one.
 *
 *   3. **A person signed in from an app** (trinity-enterprise#1753), with a token
 *      of that sign-in. They may use several agents, so these tools take the
 *      `agent` argument too; which ones is asked only when a call names none.
 *      Every call goes to the same backend routes as a connector key's, where
 *      the backend decides, and a refusal is answered in one sentence.
 *
 * An anonymous session that has NOT verified an email is advertised these
 * tools — the surface is deliberately static across login (see server.ts) — and
 * refuses to act until it has.
 *
 * Tools:
 *   - list_playbooks: the playbooks (skills) this connector exposes as actions
 *   - run_playbook:    run one exposed playbook with optional input
 *   - ask:             free-form chat fallback with the agent
 *   - get_result:      read the result of a run that outlasted its call
 *
 * ── A run longer than the tool-call window (trinity-enterprise#1412) ───────
 * This server stops waiting for a chat after `MCP_CHAT_TIMEOUT_MS`. The run
 * goes on, so the call answers a RECEIPT (status, agent, run id, one
 * sentence) and `get_result` reads the outcome later. Three rules:
 *
 *   1. Every dispatch carries an idempotency key (Invariant #18), one per
 *      OCCURRENCE of a call: `ConnectorRetryKeys` below remembers it until the
 *      call's answer has been handed over. A repeat while the run is in flight
 *      re-sends the same key and starts nothing; a repeat afterwards is a new
 *      run. Not a key derived from the arguments alone: the backend would
 *      replay the stored answer for 24 h, and the skill gate (which takes the
 *      key as its occurrence id and never deletes a decided request) would
 *      answer "already decided" for that playbook and input for good.
 *   2. The run id is READ from the claim that key holds (`getConnectorReceipt`
 *      / `getInlineConnectorReceipt`), never learnt by sending the call again:
 *      a second send is a dispatch.
 *   3. This module is edition-blind. `get_result` proxies a result read an
 *      edition may serve and reports what the route says; where no route
 *      answers, it says the instance serves none.
 */
import { createHash, randomUUID } from "node:crypto";
import { z } from "zod";
import { ApiError, ChatWaitEnded, NO_ACCESS_CODE, NoRunIdYet, TrinityClient, isGateResult, isRateLimitedRun, noDeliveryHint } from "../client.js";
import type { ConnectorClaim, ConnectorResultRead, GateResult } from "../client.js";
import type { McpAuthContext } from "../types.js";
import { isWellFormedExecutionId } from "./execution_id.js";

/** Thrown when a caller must log in (or pick an agent) before we can act. */
class NeedsLoginError extends Error {
  constructor(
    message: string,
    readonly code: string,
    readonly available?: string[]
  ) {
    super(message);
  }
}

/**
 * One idempotency key per occurrence of a connector call
 * (trinity-enterprise#1412).
 *
 * An occurrence is (caller, agent, message). Its key is random and lives here,
 * in this process, until the call's answer was handed over, its run was read
 * to an end, or `ttlMs` passed (the backend's own claim window). Bounded: at
 * `max` entries the oldest goes, which costs that one call its dedupe and
 * nothing else.
 *
 * Stated limits: the map is one process's memory. A restart forgets it, and a
 * second MCP server replica would not share it, so a retry across either can
 * start a second run. People who share one connector key are one caller.
 */
export class ConnectorRetryKeys {
  private readonly entries = new Map<string, { key: string; at: number; caller: string; runId?: string }>();
  private readonly ttlMs: number;
  private readonly max: number;
  private readonly now: () => number;
  private readonly mint: () => string;

  constructor(opts: { ttlMs?: number; max?: number; now?: () => number; mint?: () => string } = {}) {
    this.ttlMs = opts.ttlMs ?? 24 * 60 * 60 * 1000;
    this.max = opts.max ?? 5000;
    this.now = opts.now ?? Date.now;
    this.mint = opts.mint ?? (() => `mcp:conn:${randomUUID()}`);
  }

  get size(): number {
    return this.entries.size;
  }

  private id(caller: string, agent: string, message: string): string {
    return createHash("sha256").update([caller, agent, message].join("\x00")).digest("hex");
  }

  /** The key of this occurrence, minted when there is none (or it expired). */
  keyFor(caller: string, agent: string, message: string): string {
    const id = this.id(caller, agent, message);
    const now = this.now();
    const live = this.entries.get(id);
    if (live && now - live.at <= this.ttlMs) return live.key;
    this.entries.delete(id);
    while (this.entries.size >= this.max) {
      const oldest = this.entries.keys().next().value;
      if (oldest === undefined) break;
      this.entries.delete(oldest);
    }
    const key = this.mint();
    this.entries.set(id, { key, at: now, caller });
    return key;
  }

  /** Record the run an occurrence started, so reading it to an end can end it. */
  noteRun(caller: string, agent: string, message: string, key: string, runId: string): void {
    const entry = this.entries.get(this.id(caller, agent, message));
    // Only the occurrence that sent `key`: a late answer of an older identical
    // call must not stamp its run on a newer one.
    if (entry && entry.key === key) entry.runId = runId;
  }

  /** The occurrence is over: the next identical call is a new one. */
  drop(caller: string, agent: string, message: string, key: string): void {
    const id = this.id(caller, agent, message);
    // Only the occurrence that sent `key` (see noteRun).
    if (this.entries.get(id)?.key === key) this.entries.delete(id);
  }

  /** End the caller's own occurrence of `runId` (its result was read to an end). */
  dropRun(caller: string, runId: string): void {
    for (const [id, entry] of this.entries) {
      if (entry.caller === caller && entry.runId === runId) this.entries.delete(id);
    }
  }
}

/**
 * The backend's name for "this person sent this agent too many messages"
 * (trinity-enterprise#1752, `X-Trinity-Error-Code`). It refuses before any
 * claim, slot or row, so nothing ran and waiting is the whole remedy.
 */
export const TOO_MANY_MESSAGES = "too_many_messages";

/** What an app is told, for a person signed in from it (approved texts). */
const SAY = {
  noAccess: "You can't use this agent. It may not be shared with you, or its connector may be off.",
  terms: "The terms changed. Reconnect Trinity to accept them.",
  signedOut: "You are signed out of Trinity. Reconnect to continue.",
  unavailable: "Trinity is not answering right now. Try again in a minute.",
  several: 'You can use several agents. Call this tool again with "agent" set to one of them.',
  none:
    "There is no agent you can use yet. Ask the person who shared an agent with you to turn on its connector. " +
    "If the agent is yours, turn it on in the agent's settings.",
  notRunning: "This agent is not running. Its owner can start it.",
  starting: "This agent is starting. Try again in a minute.",
  // An agent that cannot limit a turn takes full access only. On some runtimes no
  // switch of the owner's changes that, so the owner is not named.
  refused:
    "This agent can't run for you. It works only for people with full access to it, and a share alone does not give that. " +
    "Asking again will not help.",
  notFinished: "The run did not finish. It may have done part of the work, so check before you ask again.",
} as const;

/**
 * One sentence for a refusal, from the backend's NAME for it. A status is not
 * enough: 503 is a stopped agent, a check that could not be made, and a run that
 * started and failed. So "try again" is said only where nothing can have run: a
 * check that was not made, or a call that only reads (`starts` false).
 */
export function signInRefusal(err: unknown, starts: boolean): { error: string; message: string } {
  const { status, code } = err instanceof ApiError ? err : { status: undefined, code: undefined };
  if (code === NO_ACCESS_CODE || code === "sign_in_route_not_allowed") return { error: "no_access", message: SAY.noAccess };
  if (code === "terms_required") return { error: "terms_required", message: SAY.terms };
  if (code === "agent_not_running") return { error: code, message: SAY.notRunning };
  if (code === "agent_starting") return { error: code, message: SAY.starting };
  if (code === "turn_refused") return { error: code, message: SAY.refused };
  // The token check's own 401 has no name; one with a name is somebody else's.
  if (status === 401 && code === undefined) return { error: "signed_out", message: SAY.signedOut };
  if (code === "sign_in_unavailable" || !starts) return { error: "trinity_unavailable", message: SAY.unavailable };
  return { error: "run_failed", message: SAY.notFinished };
}

/** Run states after which a result will not change (the route's own words). */
const ENDED_RUN_STATES = new Set(["finished", "failed", "timed_out", "cancelled", "not_run"]);

/**
 * What `run_playbook` and `ask` hand the client for a reply
 * (trinity-enterprise#1681): the reply and the run's identity, built from named
 * fields. Nothing else of what the chat call answered is passed on, so a field
 * that answer gains later stays out until it is named here. The backend answers
 * a connector key the same fields; this holds them when it does not.
 *
 * An answer with no reply (the agent is busy, a refusal) is the client's own
 * small shape and is returned as it is. Receipts and gate answers never reach
 * this function.
 */
export function connectorAnswer(result: unknown, agent: string): unknown {
  if (!result || typeof result !== "object" || Array.isArray(result)) return result;
  const answer = result as Record<string, unknown>;
  if (typeof answer.response !== "string") return result;
  const execution =
    answer.execution && typeof answer.execution === "object"
      ? (answer.execution as Record<string, unknown>)
      : {};
  const runId = [
    answer.run_id, execution.task_execution_id, execution.id,
    answer.task_execution_id, answer.execution_id,
  ].find((value): value is string => typeof value === "string" && value.length > 0);
  const time = (value: unknown): string | undefined =>
    typeof value === "string" && value ? value : undefined;
  const startedAt = time(answer.started_at);
  const completedAt = time(answer.completed_at);
  return {
    ...(runId ? { run_id: runId, execution_id: runId } : {}),
    agent,
    status: "finished",
    response: answer.response,
    ...(startedAt ? { started_at: startedAt } : {}),
    ...(completedAt ? { completed_at: completedAt } : {}),
    message: "Finished.",
    ...(answer.idempotent_replay === true ? { idempotent_replay: true } : {}),
  };
}

export function createConnectorTools(
  client: TrinityClient,
  requireApiKey: boolean,
  opts: { retryKeys?: ConnectorRetryKeys } = {}
) {
  const retryKeys = opts.retryKeys ?? new ConnectorRetryKeys();

  const isAnonymous = (auth?: McpAuthContext): boolean => auth?.scope === "anonymous";

  /** The verified email of an upgraded anonymous session, or undefined. */
  const verifiedEmail = (auth?: McpAuthContext): string | undefined =>
    isAnonymous(auth) ? (auth?.verifiedEmail as string | undefined) : undefined;

  const isSignedIn = (auth?: McpAuthContext): boolean => auth?.scope === "oauth";

  const getClient = (authContext?: McpAuthContext): TrinityClient => {
    if (requireApiKey) {
      // #848: an email-verified anonymous session legitimately has no key. It
      // reaches the backend over the internal surface instead (see
      // resolveTarget / the client's inline-auth methods), so callers must go
      // through `act()` below rather than this client.
      if (!authContext?.mcpApiKey) {
        throw new Error("MCP API key authentication required but no API key found in request context");
      }
      const userClient = new TrinityClient(client.getBaseUrl());
      userClient.setToken(authContext.mcpApiKey);
      return userClient;
    }
    return client;
  };

  /**
   * Resolve which agent this call is for, for either caller kind.
   *
   * Connector key → its bound agent; an explicit `agent` argument that
   * disagrees is refused rather than silently ignored, so a client cannot
   * believe it targeted one agent while reaching another.
   *
   * Anonymous session → the requested agent, or the sole available one.
   *
   * Signed-in person → the requested agent as it is (the backend judges it), or
   * the sole one they may use now.
   */
  const resolveAgent = async (auth: McpAuthContext | undefined, requested?: string): Promise<string> => {
    if (isSignedIn(auth)) {
      if (requested) return requested;
      let names: string[];
      try {
        names = await getClient(auth).getSignInAgents();
      } catch (err) {
        const { error, message } = signInRefusal(err, false);
        throw new NeedsLoginError(message, error);
      }
      if (names.length === 1) return names[0];
      if (names.length === 0) throw new NeedsLoginError(SAY.none, "no_agents_available");
      throw new NeedsLoginError(SAY.several, "agent_required", names);
    }

    const email = verifiedEmail(auth);
    if (email) {
      const available = (auth?.agents as string[] | undefined) ?? [];
      if (requested) {
        // No `available.length > 0` guard: an empty list means NOTHING is
        // shared with this address, so every requested agent must be refused.
        // Guarding on non-empty let an attacker-chosen name pass straight
        // through in exactly the state the code models as "you have nothing" —
        // harmless today only because the backend re-gates uniformly, which is
        // the wrong thing to depend on for a client-side check whose entire job
        // is defence in depth.
        if (!available.includes(requested)) {
          throw new NeedsLoginError(
            available.length === 0
              ? "No agents are shared with your address yet — an owner needs to grant access."
              : `"${requested}" is not one of the agents shared with ${email}.`,
            available.length === 0 ? "no_agents_available" : "agent_not_available",
            available
          );
        }
        return requested;
      }
      if (available.length === 1) return available[0];
      if (available.length === 0) {
        throw new NeedsLoginError(
          "No agents are shared with your address yet — an owner needs to grant access.",
          "no_agents_available"
        );
      }
      throw new NeedsLoginError(
        "Several agents are available; pass `agent` to choose one.",
        "agent_required",
        available
      );
    }

    if (isAnonymous(auth)) {
      throw new NeedsLoginError(
        "You are not signed in. Call request_login with your email address, then verify_login with the code.",
        "login_required"
      );
    }

    // Connector key: the bound agent is authoritative.
    const bound = auth?.agentName;
    if (!bound) {
      throw new Error("Connector key is not bound to an agent");
    }
    if (requested && requested !== bound) {
      throw new NeedsLoginError(
        `This connector is bound to "${bound}" and cannot reach "${requested}".`,
        "agent_not_available",
        [bound]
      );
    }
    return bound;
  };

  /** Render a NeedsLoginError as a structured tool result rather than a throw. */
  const asError = (err: unknown): string | null => {
    if (!(err instanceof NeedsLoginError)) return null;
    return JSON.stringify(
      {
        error: err.code,
        message: err.message,
        ...(err.available ? { available_agents: err.available } : {}),
      },
      null,
      2
    );
  };

  /**
   * What a failed call answers. A signed-in person's app gets one sentence;
   * every other caller gets the error it got before.
   */
  const failed = (err: unknown, auth: McpAuthContext | undefined, agent: string | undefined, starts: boolean): string => {
    const structured = asError(err);
    if (structured) return structured;
    // Our own words for a run with no id yet: "call again" there starts nothing.
    if (!isSignedIn(auth) || err instanceof NoRunIdYet) throw err;
    return JSON.stringify({ ...signInRefusal(err, starts), ...(agent ? { agent } : {}) }, null, 2);
  };

  const keyInfo = (authContext?: McpAuthContext) => ({
    keyId: authContext?.keyId,
    keyName: authContext?.keyName,
  });

  /** Fetch exposed playbooks for either caller kind. */
  const fetchPlaybooks = async (auth: McpAuthContext | undefined, agent: string) => {
    const email = verifiedEmail(auth);
    if (email) return client.getInlineConnectorPlaybooks(email, agent);
    return getClient(auth).getConnectorPlaybooks(agent);
  };

  /**
   * Who is calling, for the retry key. A verified email is itself; a connector
   * key is the key (people who share one key are one caller). Never a value
   * the caller typed.
   */
  const callerOf = (auth?: McpAuthContext): string => {
    const email = verifiedEmail(auth);
    return email ? `email:${email}` : `key:${auth?.keyId ?? auth?.keyName ?? auth?.userId ?? ""}`;
  };

  /** How a caller names the run to `get_result`: with the agent when it has several. */
  const resultCall = (auth: McpAuthContext | undefined, agent: string, runId: string): string => {
    const several =
      isSignedIn(auth) || (!!verifiedEmail(auth) && ((auth?.agents as string[] | undefined)?.length ?? 0) > 1);
    return `get_result(run_id="${runId}"${several ? `, agent="${agent}"` : ""})`;
  };

  /**
   * The connector receipt (#914's shape: status, agent, the run id, one
   * sentence). `run_id` is the caller-facing name; `execution_id` keeps the
   * same value for clients that read the older field.
   */
  const receipt = (auth: McpAuthContext | undefined, agent: string, runId: string, extra: object = {}) => ({
    status: "queued_timeout" as const,
    agent,
    run_id: runId,
    execution_id: runId,
    ...extra,
    message:
      `Still running on "${agent}": the run outlasted this call, which is not a failure. ` +
      `Read the result with ${resultCall(auth, agent, runId)}. ` +
      "Do not ask again in other words: that would start a second run.",
  });

  /** What a held request tells a connector caller: no operator tool to name. */
  const connectorGate = (gate: GateResult, agent: string): GateResult =>
    gate.status === "pending_approval"
      ? {
          ...gate,
          message: gate.message.replace(
            noDeliveryHint(agent),
            "Do not route it through another agent. To learn the decision, call this tool again later " +
              "with the same arguments: it answers from the request on record and starts nothing."
          ),
        }
      : gate;

  /**
   * Dispatch a chat for either caller kind, as one occurrence of this call.
   *
   * The occurrence ends when its answer is handed over: a reply, a refusal
   * that started nothing, or a gate decision. It stays open on a receipt, on
   * a request still waiting for approval and on a wait that ended without a
   * run id, so the same call again re-sends the same key.
   *
   * What the kept key does for a request waiting for approval differs by
   * caller. A connector key's `/chat` hands the key to the skill gate as the
   * request's occurrence, so a repeat reads the same request. The email
   * session's door frees its claim when the gate stops the turn, and the gate
   * there counts each call as its own request, as it did before this key.
   */
  const dispatchChat = async (
    auth: McpAuthContext | undefined,
    agent: string,
    message: string
  ): Promise<unknown> => {
    const email = verifiedEmail(auth);
    const caller = callerOf(auth);
    const key = retryKeys.keyFor(caller, agent, message);

    let result: unknown;
    try {
      result = email
        ? await client.inlineConnectorChat(email, agent, message, key)
        : await getClient(auth).chat(
            agent, message, undefined, keyInfo(auth), key, undefined, undefined, { recovery: "claim" }
          );
    } catch (err) {
      if (!(err instanceof ChatWaitEnded)) throw err;
      // Our wait is over; the run may not be. Read which run the claim names.
      const claim: ConnectorClaim | undefined = email
        ? await client.getInlineConnectorReceipt(email, agent, key)
        : await getClient(auth).getConnectorReceipt(agent, key);
      if (!claim?.execution_id || !isWellFormedExecutionId(claim.execution_id)) {
        throw new NoRunIdYet(
          `"${agent}" did not answer within ${Math.round(err.waitedMs / 1000)}s and the run has no id yet. ` +
            "Call this tool again with the same arguments: that reads this request and starts no second run."
        );
      }
      retryKeys.noteRun(caller, agent, message, key, claim.execution_id);
      return receipt(auth, agent, claim.execution_id);
    }

    if (isGateResult(result)) {
      if (result.status !== "pending_approval") retryKeys.drop(caller, agent, message, key);
      return connectorGate(result, agent);
    }
    if (isRateLimitedRun(result) && result.code === TOO_MANY_MESSAGES) {
      // The person's own chat limit. The client's answer to a 429 it cannot
      // place is "the run may have started" and names operator tools; this one
      // is named, so the app is told the backend's own sentence and no more.
      retryKeys.drop(caller, agent, message, key);
      return {
        error: TOO_MANY_MESSAGES,
        agent,
        message: result.error ?? "Too many messages to this agent. Try again later.",
      };
    }
    if (isRateLimitedRun(result) && isSignedIn(auth)) {
      // Any other limit: its words send an operator to tools this app has not.
      retryKeys.drop(caller, agent, message, key);
      return { error: "run_failed", agent, message: SAY.notFinished };
    }
    const answer = result as { status?: unknown; execution_id?: unknown; idempotent_replay?: unknown } | null;
    if (
      answer?.status === "queued_timeout" &&
      typeof answer.execution_id === "string" &&
      isWellFormedExecutionId(answer.execution_id)
    ) {
      // A receipt from the backend itself (a run in flight answering 409, a
      // pulled turn's own receipt): same words as ours, never an operator read.
      // On the key path a 200 body can be the agent's own JSON, so the id must
      // be a run id in form before it is placed inside our sentence; anything
      // else is handed over below as the reply it is.
      retryKeys.noteRun(caller, agent, message, key, answer.execution_id);
      return receipt(
        auth, agent, answer.execution_id,
        answer.idempotent_replay === true ? { idempotent_replay: true } : {}
      );
    }
    retryKeys.drop(caller, agent, message, key);
    return connectorAnswer(result, agent);
  };

  /** Read a run's result for either caller kind. */
  const readResult = async (
    auth: McpAuthContext | undefined,
    agent: string,
    runId: string
  ): Promise<ConnectorResultRead> => {
    const email = verifiedEmail(auth);
    if (email) return client.getInlineConnectorResult(email, agent, runId);
    return getClient(auth).getConnectorResult(agent, runId);
  };

  return {
    listPlaybooks: {
      name: "list_playbooks",
      description:
        "List the playbooks this agent exposes as actions you can run. " +
        "Each playbook is a named capability with an optional argument hint. " +
        "`script: true` marks a playbook that runs a script with no model " +
        "(its output is the result). Use run_playbook to execute one.",
      parameters: z.object({
        agent: z
          .string()
          .optional()
          .describe(
            "Which agent, when several are available to you. Ignored for a " +
              "connector bound to a single agent."
          ),
      }),
      execute: async (
        { agent: requested }: { agent?: string },
        context?: { session?: McpAuthContext }
      ) => {
        let agent: string | undefined;
        try {
          agent = await resolveAgent(context?.session, requested);
          const playbooks = await fetchPlaybooks(context?.session, agent);
          return JSON.stringify({ agent, playbooks }, null, 2);
        } catch (err) {
          return failed(err, context?.session, agent, false);
        }
      },
    },

    runPlaybook: {
      name: "run_playbook",
      description:
        "Run one of this agent's exposed playbooks. Pass the playbook `name` " +
        "(from list_playbooks) and optional `input` describing what you want. " +
        "Returns the agent's reply with the run's id and status. A run that " +
        "outlasts this call returns a receipt with a `run_id` (status " +
        "`queued_timeout`): read the result with get_result, and do not ask " +
        "again in other words.",
      parameters: z.object({
        name: z.string().describe("Playbook name, exactly as returned by list_playbooks"),
        input: z.string().optional().describe("Optional input / arguments for the playbook"),
        agent: z
          .string()
          .optional()
          .describe("Which agent, when several are available to you."),
      }),
      execute: async (
        { name, input, agent: requested }: { name: string; input?: string; agent?: string },
        context?: { session?: McpAuthContext }
      ) => {
        let agent: string | undefined;
        let started = false;
        try {
          agent = await resolveAgent(context?.session, requested);

          // Server-side enforcement: only run a playbook the connector actually
          // exposes (allow-list ∩ user_invocable). Never trust the client to
          // stay within the advertised set. This holds for both caller kinds —
          // the inline path resolves the same allow-list backend-side.
          const allowed = await fetchPlaybooks(context?.session, agent);
          if (!allowed.some((p) => p.name === name)) {
            return JSON.stringify({
              error: "playbook_not_exposed",
              message: `Playbook "${name}" is not exposed by this connector.`,
              available: allowed.map((p) => p.name),
            });
          }

          // trinity-enterprise#751: invoke the playbook by its name, the way
          // the Playbooks tab does, so a gated one is recognised by the skill
          // gate (a prose request would pass it unread).
          const message = input ? `/${name} ${input}` : `/${name}`;
          started = true;
          const result = await dispatchChat(context?.session, agent, message);
          return JSON.stringify(result, null, 2);
        } catch (err) {
          return failed(err, context?.session, agent, started);
        }
      },
    },

    ask: {
      name: "ask",
      description:
        "Ask this agent anything in free-form natural language (chat fallback " +
        "for when no specific playbook fits). Returns the agent's reply with the " +
        "run's id and status. A run that outlasts this call returns a receipt " +
        "with a `run_id` (status `queued_timeout`): read the result with get_result.",
      parameters: z.object({
        message: z.string().describe("Your message to the agent"),
        agent: z
          .string()
          .optional()
          .describe("Which agent, when several are available to you."),
      }),
      execute: async (
        { message, agent: requested }: { message: string; agent?: string },
        context?: { session?: McpAuthContext }
      ) => {
        let agent: string | undefined;
        try {
          agent = await resolveAgent(context?.session, requested);
          const result = await dispatchChat(context?.session, agent, message);
          return JSON.stringify(result, null, 2);
        } catch (err) {
          return failed(err, context?.session, agent, true);
        }
      },
    },

    getResult: {
      name: "get_result",
      description:
        "Read the result of a run that outlasted the call that started it. Pass the " +
        "`run_id` from the receipt run_playbook or ask returned. Answers `running` " +
        "(wait at least 30 seconds before asking again), `finished` with the agent's response, or `failed`, " +
        "`timed_out`, `cancelled` or `not_run`. Only the caller that started a run " +
        "can read it: people who share one connector key are one caller, and a person " +
        "signed in from an app reads the runs they started, also after reconnecting. A result " +
        "stays readable for as long as the instance keeps its run history.",
      parameters: z.object({
        run_id: z.string().describe("The run id from a run_playbook or ask receipt"),
        agent: z
          .string()
          .optional()
          .describe("Which agent, when several are available to you."),
      }),
      execute: async (
        { run_id: runId, agent: requested }: { run_id: string; agent?: string },
        context?: { session?: McpAuthContext }
      ) => {
        let agent: string | undefined;
        try {
          agent = await resolveAgent(context?.session, requested);
          const notFound = JSON.stringify(
            {
              error: "run_not_found",
              agent,
              run_id: runId,
              message: `No run "${runId}" that you started on "${agent}" can be read.`,
            },
            null,
            2
          );
          // The id is an opaque handle: one that cannot be a run id is answered
          // like one that names nobody's run, without a backend call.
          if (!isWellFormedExecutionId(runId)) return notFound;

          const read = await readResult(context?.session, agent, runId);
          if (read.kind === "gate") return JSON.stringify(connectorGate(read.gate, agent), null, 2);
          if (read.kind === "not_found") return notFound;
          if (read.kind === "unavailable") {
            return JSON.stringify(
              {
                error: "result_read_unavailable",
                agent,
                run_id: runId,
                message: "Reading a run's result later is not available on this Trinity instance.",
              },
              null,
              2
            );
          }
          const status = read.body.status;
          if (typeof status === "string" && ENDED_RUN_STATES.has(status)) {
            retryKeys.dropRun(callerOf(context?.session), runId);
          }
          return JSON.stringify({ ...read.body, agent, run_id: runId, execution_id: runId }, null, 2);
        } catch (err) {
          return failed(err, context?.session, agent, false);
        }
      },
    },
  };
}
