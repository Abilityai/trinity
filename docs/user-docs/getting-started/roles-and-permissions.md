# Roles and Permissions

Three separate layers decide what a person can do in Trinity:

| Layer | Question | Who sets it | Applies to |
|-------|----------|-------------|------------|
| **Platform role** | What can this account do on the platform? | An admin | The account, everywhere |
| **[Access to an agent](../sharing-and-access/agent-sharing.md#who-can-do-what-on-an-agent)** | Can this person open and control this agent? | The agent's owner or an admin | One agent |
| **[Relationship to an agent](#relationship-to-an-agent)** | Who is this person to the agent? | The agent's owner or an admin | One agent |

The layers do not depend on each other: a Workspace-only `user` can be an agent's primary person. What an API key can reach is a separate table: [MCP key scopes](../api-reference/authentication.md#mcp-key-scopes).

## Role Hierarchy

| Role | In short | Entry Path |
|------|----------|------------|
| **admin** | Runs the platform and controls every agent | Password login (username `admin` or the registered admin email), or promoted by an admin |
| **creator** | Creates agents and controls their own | Promoted by an admin, or a whitelist entry added with `default_role: creator` |
| **operator** | Works with the agents shared with them in the operator UI | Set by an admin, or a whitelist entry added with role `operator` |
| **user** | Works in the [Workspace](../sharing-and-access/workspace.md) only | The default for whitelist entries and single sign-on accounts; public self-signup |

**`user` means a member who works with agents in the Workspace.** A `user` account signs in at `/login` and lands in `/workspace`: the agents shared with them (plus any they own), their chats, the Inbox (including asks addressed to them), Work, rooms, loops, voice and files. Everything else — the Dashboard, agent pages, Operations, Library, Settings, and the API behind them — starts at **operator**. The refusal is server-side: an operator route answers a `user` with `403 workspace_only` ("This account works in the Workspace. Open /workspace."), whether the call comes from the browser, the API or an MCP key the account owns.

Roles are hierarchical: admin > creator > operator > user. Higher roles inherit all permissions of lower roles.

## Who Can Do What on the Platform

Your role decides what you can do on the platform; on a given agent you also need to own it or have it shared with you, unless you are an admin. The same checks apply in the UI, the REST API and MCP.

| Action | External client | user | operator | creator | admin |
|--------|:---:|:---:|:---:|:---:|:---:|
| **Working with agents** | | | | | |
| Chat with an agent | ◐ verified email | ✓ own + shared | ✓ own + shared | ✓ own + shared | ✓ all |
| Answer an ask addressed to you in the Workspace | ✓ | ✓ | ✓ | ✓ | ✓ |
| Start a [loop](../automation/agent-loops.md) on an agent | – | ✓ own + shared | ✓ own + shared | ✓ own + shared | ✓ all |
| Open the operator UI (Dashboard, agent pages, Operations, Settings) | – | – | ✓ | ✓ | ✓ |
| Run tasks, start and stop an agent, create schedules | – | – | ✓ own + shared | ✓ own + shared | ✓ all |
| Read everyone's saved chats with an agent | – | – | – | – | ✓ |
| **Building agents** | | | | | |
| Create an agent, or install a system from a manifest | – | – | – | ✓ | ✓ |
| Configure, share or delete an agent | – | – | ✓ own | ✓ own | ✓ all |
| Recover a deleted agent | – | – | – | – | ✓ |
| Let an agent change itself or other agents | – | – | – | – | ◐ no API key |
| **Through the API and MCP** | | | | | |
| Call the operator API and MCP tools (a `user` gets 403 `workspace_only`) | – | – | ✓ | ✓ | ✓ |
| Create or list API keys | – | – | ◐ no API key | ◐ no API key | ◐ no API key |
| Revoke or delete API keys | – | – | ✓ own | ✓ own | ✓ all |
| Create an **Ops** or **Portal delegate** key | – | – | – | – | ◐ no API key |
| Call admin-only endpoints with a personal key | – | – | – | – | ✓ |
| **Running the platform** | | | | | |
| Change your own sign-in email or personal GitHub token | – | – | ◐ no API key | ◐ no API key | ◐ no API key |
| Change your own password (only an account that has one) | – | – | ◐ no API key | ◐ no API key | ◐ no API key |
| Change a person's role, or add an email to the login whitelist | – | – | – | – | ◐ no API key |
| Change platform settings and read the audit log | – | – | – | – | ✓ |
| Manage skill sources | – | – | – | – | ✓ |
| Approve an oversized retention deletion, or turn usage sharing on or off | – | – | – | – | ✓ |
| Restart or reinitialize the system agent | – | – | – | – | ✓ |
| Edit the instance's terms of use | – | – | – | – | ◐ no API key |

✓ yes · ◐ yes, with the condition shown · – no

- **No API key** means a signed-in session only: every key is refused, your own included. Where a row shows a plain ✓ for admin, an agent's key is still refused (see [Role is not the same as "human"](#role-is-not-the-same-as-human)).
- **External client** is a person with no platform account and no role. They sign in with a code sent to their email, in the Workspace, on a channel or on a public link, and that verified email is their identity. On a Restricted agent the owner approves the email once, which shares the agent with it everywhere. No account is created. See [Access Control](../sharing-and-access/access-control.md).
- **An operator** usually owns no agents, because creating one takes `creator`.
- A `user` who needs a different sign-in email asks an admin.

## How It Works

### The admin account

The `admin` account is created once: from `ADMIN_PASSWORD` at first boot, or through the first-run **Create your admin account** form when no password was set (the one-click marketplace and AWS paths — the first browser visitor claims the instance; on AWS they must also enter the EC2 instance ID). The form only ever provisions the **first** admin — on an install that already has a usable admin account it refuses, whether or not the setup flag says setup is complete. See [Setup](setup.md).

If two-factor authentication applies to the account (requires an entitlement), a correct password does not sign you in on its own: the login page moves to the second-factor step, and no session exists until it is completed. Two-factor can start applying the moment an administrator enables the role policy, before anyone has enrolled.

### Default Role Assignment

When you sign up via email (if whitelisted), you receive the **role recorded on your whitelist entry** — `user` unless the admin picked another role when adding the email (Settings → Access → Email Whitelist has a role picker, default `user`).

Adding a whitelist entry takes an admin's signed-in session, whichever role is picked, `user` included: the entry gives the person a signed-in session at that role on their first sign-in. An API key gets a 403, even an admin's own key.

Being granted access to an agent — sharing, or an approved access request — does **not** create a platform account. The person signs in to the [Workspace](../sharing-and-access/workspace.md) with a code emailed to them. Whitelist rows that sharing wrote before this changed are still there, and the accounts they produce are Workspace-only `user` accounts.

Admins can change a user's role at any time via Settings. To give someone the operator UI, raise them to `operator`.

### Role is not the same as "human"

An MCP API key resolves to the user who created it and **carries that user's role**. Because an agent's own key is created under its owner, an agent operating on a default admin-owned installation would otherwise satisfy any check that asks only "is this caller an admin?".

Four rules close that gap:

- **An agent-scoped key never satisfies an admin gate.** Every admin-only endpoint rejects agent principals itself, so a new admin endpoint is protected without anyone remembering to add a check. What an agent's key *can* do is act on its own agent (heartbeats, reports, result callbacks) and work with the agents it may call or created.
- **Admin gates are an allowlist over key scopes.** Only a browser session, a standard (`user`) key, and the system agent's key can pass one. Any other scope — including one that does not exist yet — is refused.
- **Some routes take a signed-in session only** and refuse every API key, an admin's own included. See [Authentication](../api-reference/authentication.md#what-a-key-is-not) for the list.
- **Owner-level grants require a person too.** An agent's configuration writes (autonomy, resources, guardrails and the rest) refuse an agent's own key even when the owner is an admin, so an agent cannot switch on its own unattended schedules or raise its own limits.

For monitoring integrations that must keep working under enforced two-factor, an admin can mint a bounded **Ops (read-only)** key instead of handing out an unbounded personal one. It reaches a fixed set of read endpoints (fleet health, telemetry, roster and capacity, execution history, subscription usage) and nothing else, gets no MCP tools, and every call it makes is attributed to that key in the audit log. It stays bound to the account that minted it: if that admin is demoted or suspended, the key stops working — so mint it under a service account that is not offboarded with a person. Scopes are described in [Authentication → MCP key scopes](../api-reference/authentication.md#mcp-key-scopes).

## Relationship to an Agent

Recording who a person is to an agent requires an entitlement. There are four relationships:

- **Primary** — the one person the agent serves.
- **Approver** — can be asked to approve what the agent wants to do.
- **Collaborator** — works with the agent.
- **Viewer** — is kept informed.

An agent can address an ask `to: primary`, `to: approver` or `to: viewer`. When nobody is the primary, the agent's owner stands in; `approver` and `viewer` are refused until someone fills them. A gated skill is approved by the primary unless the gate names someone else.

Being named gives no access by itself: the agent must also be shared with the person. For someone it is shared with, being a primary, approver or collaborator lets the agent work in full for them; see [Agent Sharing](../sharing-and-access/agent-sharing.md#what-the-agent-does-for-someone-you-share-it-with).

## Managing User Roles

**Admin only.** A role applies on every agent. Change it in **Settings → Access → User Management**: find the user in the table (when some accounts are Workspace-only, the section says how many; **Show only these** filters the table to them) and pick a new role from the dropdown (`user` reads "user — Workspace only").

An agent's **Settings › People** pane can also show a role select on each person's row; the role it sets applies on every agent. Every change there asks you to confirm it first; lowering someone to `user` reminds you they lose the operator UI on every agent. Where a person has no account yet, the row can offer **Give a platform account**, which creates their account right away (as `user`, unless an earlier allow-list entry set another role) so you can assign them to the agent; they then sign in at `/login`.

The change takes effect on their next request, and the person's open live connections (the dashboard's event stream, an event-stream key they own, and any open terminal) close at once and reconnect at the new role; a terminal says *Your access changed. Open the terminal again to continue.* The same happens when an account is suspended, its sign-in email or password changes, or an MCP key is revoked or deleted (only that key's event streams close). You cannot change your own role, and the role can only be changed from a signed-in session (an API key is refused); every change is recorded in the audit log. Lowering a role also lowers the person's email-whitelist entry to match, so a later sign-in with that address cannot bring the old role back. Raising a role leaves that entry as it was.

**Inviting a person.** Where invitations are available, **Settings → Access → User Management** has an **Invite a person** form (name, work email, role, which defaults to `user`, and an expiry, which defaults to 14 days) and a list of every invitation: its status (pending, accepted, expired or revoked), who sent it, when it was sent and accepted, and which terms version the person accepted. Pending invitations can be resent or revoked. Revoking an invitation, or letting it expire, stops that email signing in; an account that never accepted the terms is suspended. Like every person, an invited `user` sees the instance's [terms of use](setup.md#terms-of-use) on their first sign-in and must accept them (or sign out) before the Workspace opens; publishing a new terms version asks everyone to accept again. While acceptance is required, inviting is refused until a terms version is published.

## For Agents

User roles are stored in the `users` table. The role is checked on each API request via the `require_role()` dependency.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/users` | GET | List all users (admin-only) |
| `/api/users/{username}/role` | PUT | Change a user's role (admin, signed-in session only — API keys are refused; audited as `role_change`) |

**Request body:**
```json
{"role": "operator"}
```

**Valid roles:** `admin`, `creator`, `operator`, `user`

## Limitations

- Role changes apply immediately but don't invalidate existing JWT tokens; open live connections are closed and reconnect at the new role. Every worker also re-checks its open connections about every 15 seconds, so a change made elsewhere reaches them within that time.
- Public link users have no database entry and need no role.
- An agent owned by a `user` account (possible only after a demotion) keeps its own heartbeat, reports, notifications and asks; everything else it did through the platform is refused until an admin raises the owner's role (agent ownership cannot be transferred).
- Admins cannot demote themselves.

## See Also

- [Setup](setup.md) — First-time admin configuration
- [Authentication](../api-reference/authentication.md) — Tokens, MCP key scopes, and the human-only gates
- [Agent Sharing](../sharing-and-access/agent-sharing.md) — Sharing agents with users
- [Agent Quotas](../operations/agent-quotas.md) — Per-role agent creation limits
