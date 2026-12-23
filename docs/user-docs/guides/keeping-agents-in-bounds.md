# How Trinity Keeps Agents in Bounds

Trinity's approach to guardrails, for operators, security reviewers and buyers. The short version: **Trinity bounds agents by what they hold, not what they're told.**

The first half of this page is the approach: the bet, the principles behind it, and what we deliberately don't do. The second half, [Where it stands](#where-it-stands), says what ships in the current release, what is coming in the next one, and what is planned. Read the principles as the direction and the table as the facts.

## The bet

Companies don't hold back real work from agents because the agents lack capability. They hold it back because they can't bound them. The usual answers don't scale:

- a prompt that says "please don't"
- a human approving every step
- a rigid workflow that throws away the agent's judgment

We think delegation becomes routine when it is bounded the way a job is.

## The vision

Give an agent a job the way you'd give a person one: a desk, the keys that job needs, someone who signs off on what matters, and a record of what they did. It earns more as it proves itself.

## Five principles

1. **Keys, not rules.** An agent can do only what its credentials allow. A payment belongs to the one agent that holds the payment key, and every other agent has to ask it. A rule can be talked around. A missing key can't.
2. **Limits live outside the agent.** Inside its own workspace an agent is a power user: it installs packages and runs code. The in-container [guardrail hooks](../agents/agent-guardrails.md) catch accidents. The boundary that holds sits in the platform: the credentials the agent was granted, the platform calls its key may make, and the settings only a person can change. Prompts shape behaviour; they never set bounds.
3. **Sign-off before the work, never during.** You mark an action on an agent as "needs a yes from <role>". The request goes to the person in that role before the agent starts. Nothing pauses halfway and resumes on stale state. The asking agent never approves its own request, and silence is never consent.
4. **Trust is earned per kind of work.** A new agent starts on a short leash. A kind of task graduates from "ask first" to "just do it" on evidence, and drops back after a bad call. Earned trust changes *when* an agent acts, never *what it may touch*. Only a person removes a gate.
5. **Everything leaves a receipt.** Grants, refusals and approvals are recorded in a tamper-evident audit log, along with which key acted. You can always answer who allowed this, who did it, and how to stop it.

## What it feels like

This is where the principles lead. Some of it ships today; the table below says which.

- **An operator** opens one agent and sees what it can touch, what needs a yes, and what it did. One click stops it, revokes its credentials, or switches it to read-only.
- **An approver** gets one card: *"Pay Acme $4,200, requested by the ops agent."* She approves. The finance agent pays, and the ops agent is told.
- **An agent** that reaches for something it wasn't given is told plainly what is missing, and it asks.

## What we deliberately don't do

- Sell prompt-based guardrails as safety.
- Block individual functions inside an agent. It routes around them.
- Turn agents back into scripts to make them safe.
- Put a human on every step. That isn't delegation.

## Where it stands

**Available now** means shipped in the latest release (v1.1.0). **Next release** means built and merged, not yet released. **Planned** means not built. Features marked *requires an entitlement* are part of the Enterprise edition.

| | Available now | Next release | Planned |
|---|---|---|---|
| **Hold** — what an agent can reach | Each agent holds only the credentials injected into it ([Credentials](../credentials/credential-management.md)).<br>Agent-to-agent permissions: an agent can call only the agents you allow ([Agent Permissions](../collaboration/agent-permissions.md)).<br>An agent's own API key can never pass an admin check, even when the agent's owner is an admin.<br>Credential vault: an agent fetches a granted secret by name at run time instead of holding it in its `.env`, and grants can be revoked per agent (*requires an entitlement*).<br>Settings only a person can change: an agent's or the system's key is refused on autonomy, capabilities, capacity and the API-key setting, and creating API keys or changing a GitHub token needs a signed-in browser session.<br>An agent's own key reaches only itself, the agents it may call and the agents it spawned — on the backend's own routes too, not only through MCP tools ([What an agent key reaches](../api-reference/authentication.md#what-an-agent-key-reaches)).<br>Credential files open only for the agent's owner or an admin; teammates the agent is shared with keep using the agent but cannot read its secrets ([Agent Files](../agents/agent-files.md#reading-credential-files)). | People can be seated on an agent as primary, approver or collaborator, and it then works in full for them; through Trinity it still cannot change its settings, credentials or sharing for them (*requires an entitlement*; [People Seated on the Agent](../agents/agent-guardrails.md#people-seated-on-the-agent)).<br>On Claude Code agents, where the owner can allow commands, a short list of them runs in every conversation, also for people who otherwise get no commands ([Commands for Everyone](../agents/agent-guardrails.md#commands-for-everyone)).<br>On new agents, channel and public-link visitors get no shell unless the owner turns it on ([Visitors and the Shell](../agents/agent-guardrails.md#visitors-and-the-shell)). | Outbound network allow-lists per agent.<br>Per-agent spend caps. |
| **Sign-off** — a yes before the work | Agents raise approvals, questions and alerts in the [operator queue](../operations/operating-room.md); a person answers in the **Operating Room**, and Workspace users answer the asks addressed to them. Unanswered asks expire.<br>Gated skills: mark a skill on an agent as needing a yes from its primary contact (or an approver role, *requires an entitlement*). A request that names it is held before the agent sees it, runs exactly once on approval, and an agent or person who asked is told how the run ended. On Claude Code and OpenCode agents, a second check inside the agent stops it loading the skill outside an approved run ([Gated-skill approvals](../automation/approvals.md#gated-skill-approvals)).<br>Agents raise asks with the `ask_operator` tool, and an expired ask ends as *not approved*; an expired approval for an action the agent holds is marked *outcome unknown*.<br>Only a person can answer, cancel or dismiss an ask: agent and system keys are refused, so no agent approves its own request.<br>Asks addressed to a role instead of a name: the agent's primary owner or the operators in every edition; the *approver* and *viewer* roles *require an entitlement*.<br>A Workspace **Inbox** that collects the asks waiting on you, in every edition.<br>An ask can carry the exact action it proposes, frozen with the ask.<br>The owner's or an admin's yes to a proposed action runs it once as their own turn, when the turn that asked could not run it. | Where people are seated on agents, an approval addressed to the primary is answered only by the primary, or by the owner while nobody is assigned, and the seated primary's or approver's yes runs the proposed action with the access they have ([What a yes runs](../automation/approvals.md#what-a-yes-runs)). | Approvals bound to the exact effect (amount, payee) and enforced by the platform. |
| **Trust** — more autonomy as it proves itself | A per-agent autonomy switch that a person turns on or off for scheduled work. It is manual, and every change is audited.<br>Admin-granted permissions: an admin grants a named agent the right to change skills, other agents' schedules, instructions or other agents, each a toggle on the agent's Settings tab. Without one the agent is refused by name and told how to ask ([Permissions to Change Itself](../agents/agent-configuration.md#permissions-to-change-itself)).<br>Earned trust per kind of ask: each kind starts as "ask first" and moves to unprompted only on the record of a person's decisions and ratings, dropping back when that evidence goes. An admin's instance-wide level is the ceiling. The agent reads the result and follows it; Trinity does not block it ([What it may do unprompted](../sharing-and-access/workspace.md#what-it-may-do-unprompted)). | — | — |
| **See & stop** — a receipt, and an off switch | An append-only [audit trail](../operations/audit-trail.md) of administrative actions (grants and revocations, key changes, logins, credential changes, autonomy changes, emergency stops), with the MCP key that acted. An optional SHA-256 hash chain proves it hasn't been tampered with; the audit dashboard *requires an entitlement*, the API does not.<br>Per-agent execution history.<br>Stop one agent, or stop the fleet with the emergency stop.<br>Switch an agent to read-only.<br>Several kinds of refusal are recorded in the audit trail too: an action only a person may take, a permission the agent was not granted, a gated skill. | — | One-click credential revocation for an agent's injected credentials.<br>One control page per agent: what it can touch, what needs a yes, and what it did. |

## Coverage by runtime

Trinity runs agents on four [runtimes](../agents/agent-runtimes.md). Everything in the **Hold** and **See & stop** rows sits in the platform, so it applies to all four: an agent can use only the credentials and platform calls it was given, whichever runtime it runs on. The in-container controls differ:

| In-container control | Claude Code | OpenAI Codex | Gemini CLI | OpenCode |
|---|---|---|---|---|
| Guardrail hooks (Bash deny-list, credential-file protection, leak scan) | Yes | No | No | Yes, the same hooks through a Trinity plugin |
| Read-only mode | Yes, through a hook | Yes, through Codex's own read-only sandbox | No | Yes, through OpenCode's own permissions |
| Credential redaction of output | Yes, inside the container | Yes, inside the container | No; only the platform's pattern-based scrub when results are stored | Yes, inside the container |
| Turn limit | Yes | No; the execution timeout bounds the run | No; the execution timeout bounds the run | Tasks only; the execution timeout bounds a chat turn |
| Per-agent disallowed tools | Yes | No | No | Yes, for tool names OpenCode has an equivalent for |
| Send tools removed by a [tool access profile](../agents/agent-guardrails.md#tool-access) (messages, notifications, calls, room posts, file links) | Yes, refused by the platform | Yes, refused by the platform | Yes, refused by the platform | Yes, refused by the platform |
| A shared person's turn held to their file paths, with no shell | Yes, through a hook | Turn refused before it runs | Turn refused before it runs | Turn refused before it runs |
| Gated-skill check inside the agent (a request that names a gated skill is held by the platform on every runtime) | Yes | No | No | Yes, through the same plugin |
| A channel or public-link visitor's turn while visitors may run commands | Runs, with the shell | Runs, with the shell | Runs, with the shell | Turn refused before it runs |

Guardrails are strongest on Claude Code, and OpenCode runs the same hooks. On Codex and Gemini CLI, rely on the platform boundary: what the agent holds, and the timeout.

## Honest limits

- **The in-container hooks catch accidents, not a determined agent.** The agent user has passwordless `sudo` in its own container, so it could rewrite or get around them. That is why they are defence in depth, and why the boundary we rely on is outside the container.
- **A nested coding-agent CLI is stopped on the ordinary path only.** A `claude` session an agent starts for itself is outside the gated-skill check inside the agent, so on an agent with gated skills the Bash guardrail refuses `claude`, `codex`, `gemini` and `opencode` started from the Bash tool. That covers Claude Code agents only. The guardrail matches the command text, so a script file, an interpreter such as `python -c`, `eval` or a wrapper it does not list can still start the CLI. Whether that CLI can sign in depends on how the agent authenticates, so don't rely on it either way. An agent can also act on a `SKILL.md` it read, and passwordless `sudo` stays out of scope. The refusal follows a marker the platform writes into the container, so it can lag a moment behind a recreate. A request that names a gated skill is still held by the platform before dispatch, on every runtime.
- **Agents can reach the open internet today.** There is no outbound allow-list yet.
- **An agent acts for whoever chats with it.** For a person the agent is shared with, Trinity holds the agent to that person's limits: their file paths, no shell, no standing work, and only their own executions ([Agent Sharing](../sharing-and-access/agent-sharing.md#what-the-agent-does-for-someone-you-share-it-with)). Channel and public-link visitors get the shell while the owner's **Channel and public visitors may run commands** switch is on; an OpenCode agent refuses them whatever the switch says (table above). New agents start with it off; agents from before that change kept their setting and their owners got one alert. A visitor's conversation never sets up standing work, but a visitor with the shell can leave work behind that does, so leave the switch off unless you trust those visitors with the agent.
- **A raw credential plus a shell reaches past the skills.** An agent that holds a raw credential and a shell can act outside its skills. That is why "one key, one agent" is the boundary we rely on: give the payment key to the one agent that pays, and have every other agent ask it.

## See Also

- [Agent Guardrails](../agents/agent-guardrails.md) — The in-container hooks: deny-lists, credential-file protection, turn limits
- [Agent Permissions](../collaboration/agent-permissions.md) — Which agents an agent may call
- [Credential Management](../credentials/credential-management.md) — Injecting credentials, and the vault
- [Operating Room](../operations/operating-room.md) — The operator queue: how agents ask a person for a decision
- [Audit Trail](../operations/audit-trail.md) — The record of who did what
- [Agent Runtimes](../agents/agent-runtimes.md) — Claude Code, OpenAI Codex, Gemini CLI
- [Recommended Trinity Prompt](../agents/recommended-fleet-prompt.md) — Fleet rules for behaviour that guardrails can't block
