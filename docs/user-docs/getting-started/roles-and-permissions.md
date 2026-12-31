# Roles and Permissions

Trinity uses a 4-tier role system to control who can create agents, manage existing ones, or work with them in the [Workspace](../sharing-and-access/workspace.md) only.

## Role Hierarchy

| Role | Can Create Agents | Can Manage Agents | Entry Path |
|------|-------------------|-------------------|------------|
| **admin** | Yes | All agents | Password login (username `admin` or the registered admin email) |
| **creator** | Yes | Own agents only | Promoted by an admin, or a whitelist entry added with `default_role: creator` |
| **operator** | No | Assigned agents only | Set by an admin, or a whitelist entry added with role `operator` |
| **user** | No | No — **Workspace only** | The default for whitelist entries and single sign-on accounts; public self-signup |

**`user` means a member who works with agents in the Workspace.** A `user` account signs in at `/login` and lands in `/workspace`: the agents shared with them (plus any they own), their chats, the Inbox (including asks addressed to them), Work, rooms, loops, voice and files. Everything else — the Dashboard, agent pages, Operations, Library, Settings, and the API behind them — starts at **operator**. The refusal is server-side: an operator route answers a `user` with `403 workspace_only` ("This account works in the Workspace. Open /workspace."), whether the call comes from the browser, the API or an MCP key the account owns.

Roles are hierarchical: admin > creator > operator > user. Higher roles inherit all permissions of lower roles.

## How It Works

### The admin account

The `admin` account is created once: from `ADMIN_PASSWORD` at first boot, or through the first-run **Create your admin account** form when no password was set (the one-click marketplace and AWS paths — the first browser visitor claims the instance; on AWS they must also enter the EC2 instance ID). The form only ever provisions the **first** admin — on an install that already has a usable admin account it refuses, whether or not the setup flag says setup is complete. See [Setup](setup.md).

If two-factor authentication applies to the account (requires an entitlement), a correct password does not sign you in on its own: the login page moves to the second-factor step, and no session exists until it is completed. Two-factor can start applying the moment an administrator enables the role policy, before anyone has enrolled.

### Default Role Assignment

When you sign up via email (if whitelisted), you receive the **role recorded on your whitelist entry** — `user` unless the admin picked another role when adding the email (Settings → Access → Email Whitelist has a role picker, default `user`).

Adding a whitelist entry takes an admin's signed-in session, whichever role is picked, `user` included: the entry gives the person a signed-in session at that role on their first sign-in. An API key gets a 403, even an admin's own key.

Being granted access to an agent — sharing, or an approved access request — does **not** create a platform account. The person signs in to the [Workspace](../sharing-and-access/workspace.md) with a code emailed to them. Whitelist rows that sharing wrote before this changed are still there, and the accounts they produce are Workspace-only `user` accounts.

Admins can change a user's role at any time via Settings. To give someone the operator UI, raise them to `operator`.

### Role-Based Restrictions

| Action | Required Role |
|--------|---------------|
| Create agents | creator or above |
| Delete agents | Owner or admin |
| Configure agent settings (autonomy, resources, capacity, timeout, guardrails, read-only mode and similar) | Owner or admin, **a person only** — a browser session or the person's own API key, never an agent's key |
| Open the operator UI (Dashboard, agent pages, Operations, Settings) | operator or above |
| Run tasks and schedules | operator or above (with access) |
| Chat with shared agents | Any authenticated user — in the Workspace for a `user` |
| Use public links | Anyone (no auth required) |
| Install a system from a manifest | creator or above |
| Manage skill sources | Admin, **human only** |
| Approve an oversized retention deletion | Admin, **human only** |
| Turn usage sharing on or off | Admin, **human only** |
| Mint a **Portal delegate** MCP key | Admin, **human only** |
| Mint an **Ops (read-only)** MCP key | Admin, **interactive browser session only** — no key of any scope can mint one |
| Mint an **Ops (operational writes)** MCP key | Admin, **interactive browser session only** — no key of any scope can mint one |
| Create or list MCP keys | operator or above, **signed-in session only** — no key of any scope can create or list them |
| Change your own password (**Settings → General → Password**) | An account that has a password — the admin — **signed-in session only** |
| Edit the instance's terms of use | Admin, **signed-in session only** |
| Change your own sign-in email or personal GitHub token | `operator` and above, **signed-in session only**; a new sign-in email also needs the 6-digit code mailed to it. A Workspace-only `user` asks an admin |

### Who gets an agent in full

An agent works in full (commands, all its own files, the tools its owner added) for its owner and for admins. A platform role below admin does not change that: an `operator` or `creator` the agent is shared with is a shared person on it, held to [a shared person's limits](../sharing-and-access/agent-sharing.md#what-the-agent-does-for-someone-you-share-it-with).

To give more people an agent in full:

- **Seat them on the agent** as primary, approver or collaborator (*requires an entitlement*, part of the Enterprise edition). The agent works in full for them while it is also shared with them and its **Seated people get the agent in full** switch is on. A viewer seat does not give this. Through Trinity the agent still cannot change its settings, credentials or sharing for them. See [People Seated on the Agent](../agents/agent-guardrails.md#people-seated-on-the-agent).
- **Make them an admin.** On the open-source edition this is the only way to do it on an agent somebody else owns. An admin has every agent and the whole instance, so do this only for people you trust with all of it.

The **Channel and public visitors may run commands** switch is not a way to do this: it gives the shell to visitors from channels and public links, never to the people you share the agent with.

### Role is not the same as "human"

An MCP API key resolves to the user who created it and **carries that user's role**. Because an agent's own key is created under its owner, an agent operating on a default admin-owned installation would otherwise satisfy any check that asks only "is this caller an admin?".

Four rules close that gap:

- **An agent-scoped key never satisfies an admin gate.** Every admin-only endpoint rejects agent principals itself, so a new admin endpoint is protected without anyone remembering to add a check. What an agent's key *can* do is act on its own agent (heartbeats, reports, result callbacks) and whatever its owner has shared with it.
- **Admin gates are an allowlist over key scopes.** Only a browser session, a standard (`user`) key, and the system agent's key can pass one. Any other scope — including one that does not exist yet — is refused.
- **Endpoints whose blast radius is operator-scale require a human caller** in addition to the role — an API key of any scope is rejected there. See [Authentication](../api-reference/authentication.md) for the list.
- **Owner-level grants require a person too.** An agent's configuration writes (autonomy, resources, guardrails and the rest) refuse agent-scoped and system keys even when the owner is an admin, so an agent cannot switch on its own unattended schedules or raise its own limits.

For monitoring integrations that must keep working under enforced two-factor, an admin can mint a bounded **Ops (read-only)** key instead of handing out an unbounded personal one. It reaches a fixed set of read endpoints (fleet health, telemetry, roster and capacity, execution history, subscription usage) and nothing else, gets no MCP tools, and every call it makes is attributed to that key in the audit log. It stays bound to the account that minted it: if that admin is demoted or suspended, the key stops working — so mint it under a service account that is not offboarded with a person. Scopes are described in [Authentication → MCP key scopes](../api-reference/authentication.md#mcp-key-scopes).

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
