# Agent Permissions

Explicit permission model controlling which agents can communicate with which. Restrictive by default -- no agent can call another without explicit permission.

> 📺 **Watch:** [Trinity Platform Demo](https://youtu.be/ivljtZqsxeo) *(May 2026)* · [all videos](../videos.md)

## How It Works

![Agent Permissions tab showing the agent collaboration list with Allow All / Allow None controls](../../screenshots/agent-permissions.png)

1. Open the detail page of the agent that will *make* the calls and click its **Permissions** tab. The tab is shown to the agent's owner and admins, and never on the system agent.
2. You will see a list of the other agents in the system.
3. Toggle each agent to allow or deny the current agent calling it. You can only grant access to agents you **and the agent's owner** can access. **Allow All** and **Allow None** set every row at once (Allow All skips the rows that can't be granted). Click **Save Permissions** to apply.
   - A row for an agent the owner can't open is shown but its box is disabled, with the line "No effect: this agent's owner can't open …". Such a permission would do nothing, so it can't be granted until that agent is shared with the owner.
   - A permission granted earlier that has since lost its effect (for example, the owner is no longer an admin) is flagged "Granted, but has no effect". It stays until you remove it, and it works again as soon as the owner can open that agent. Saving the tab keeps it. A shared folder already mounted from that agent stays until this agent restarts.
4. Permissions are directional: allowing Agent A to call Agent B does **not** allow Agent B to call Agent A. Each direction must be granted separately.
5. System agents (e.g., `trinity-system`) bypass permission checks entirely.

**Default behavior:**

- No permissions are auto-granted. All inter-agent communication must be explicitly allowed.
- The system agent (`trinity-system`) can call any agent without requiring permission.

**Enforcement:**

- When Agent A attempts to call `chat_with_agent("agent-b", ...)`, the MCP server checks whether Agent A has permission to communicate with Agent B.
- If permission has not been granted, the MCP tool returns an `Access denied` result and the call is blocked. An agent can always reach itself, and the agents it spawned.
- The backend enforces the same rule on its own routes, so an agent that calls the backend directly with its injected key cannot chat with, task, loop, or read the history and logs of an agent it is not permitted to call. A refused target answers like one that does not exist. See [Authentication → What an agent key reaches](../api-reference/authentication.md#what-an-agent-key-reaches).
- The same reach bounds what an agent key sees on **fleet-wide routes** — the ones with no agent in the path. The agent list, execution and sync-health summaries, slots, `/api/tags` counts, the event-subscription list, container telemetry, the operator queue, the agents named on each row of `GET /api/subscriptions`, the onboarding roster and the `/ws/events` stream all answer an agent key with its reach: itself, the agents it may call, and the agents it spawned with its current key — never its owner's whole fleet, even when the owner is an admin. The stream's roster is re-read when an agent is created, deleted, shared, unshared or renamed, so a newly spawned child appears without a reconnect. Two fleet sweeps that carry no task text or emails keep the owner's view: `GET /api/fleet/sync-audit` and `GET /api/monitoring/status` (`get_fleet_health`). `GET /api/mcp/keys/{id}` answers an agent key for its own key only. System views, the `/ws` ticket and the proactive-share switch are for people only, so an agent key gets `403` there. Deploying a version over an agent name the key cannot manage is refused (`403`, `NAME_OWNED_BY_ANOTHER_USER`) before anything is stopped.
- A permission means **may call**, never **may manage**: it does not let Agent A change Agent B's configuration, schedules, credentials or git token. Those need a permission an admin grants — see [Permissions to Change Itself](../agents/agent-configuration.md#permissions-to-change-itself).
- The same check gates starting a loop on another agent (`run_agent_loop`) and reading or stopping that loop (`get_loop_status`, `stop_loop`). See [Agent Loops](../automation/agent-loops.md#permission-checks-on-the-loop-tools).
- Permissions also gate shared folder access and event subscriptions between agents.
- **A permission has an effect only while the calling agent's owner can open the other agent.** If the owner can't, the agent's calls to it are refused, no shared folder from it is mounted, no events from it are delivered, its metrics can't be read through the permission, and it is not named as a collaborator in the agent's instructions. Share the other agent with the owner to make the permission work.
- **How a shared folder is mounted depends on who owns the two agents.** If you own both agents (or you are an admin), the consuming agent can read and write the other agent's shared folder. If the other agent is only shared with you, your agent can read the folder but not write to it, and changing a file there from the Files tab is refused with a message that the folder is read-only. If you can't open the other agent at all, nothing is mounted, even with a permission. `GET /api/agents/{name}/folders` reports each folder's `access_mode` (`rw` or `ro`), and `mode_differs` while a running agent still has it with the other mode (until its next start). To exchange files both ways with an agent shared with you, have each agent expose its own shared folder.
- **When an agent stops being shared with you, the permissions from your agents to it are removed.** That happens in the same step as the unsharing (from the Sharing settings, or by revoking a client). If your agent is running with that agent's shared folder mounted, Trinity rebuilds it without the folder: usually within seconds if it is idle, otherwise once its running task ends. A rebuild replaces the agent's container: for tens of seconds the agent does not answer, an open terminal stops responding and closes about a minute and a half later, anything it left running ends, and files outside its workspace (such as packages installed while it ran) are lost; its workspace, credentials and conversations are kept. Sharing the agent with you again does not restore the permissions; grant them again.
- A grant also lets the calling agent read the target's declared metrics (`get_metrics` with `agent` set to the target). These cross-agent reads count against the reader's own rate budget and are recorded in the audit log.
- **A delegated run carries the person it is for.** When Agent A works for a person and calls Agent B, B's run records that person. If the person can open B, B runs at that person's own level. If they cannot, B runs at its owner's level (full tools, and it can set up later work) only when A and B have the same owner; otherwise it runs at a shared user's level. An admin's own role does not travel with their agents: a call from an admin's agent to an agent somebody else owns runs at a shared user's level. A person shared on A therefore never gets more on B than A's owner has there, and A's key cannot read B's executions on behalf of a person who cannot open B.
- A permitted call can still be refused if it is too deep in a chain of agent-to-agent calls. See [Agent Network → Chain-Depth Limit](agent-network.md#concepts).
- Every blocked call is recorded in the [audit log](../operations/audit-trail.md) as a refusal, so an admin can see which agent tried to reach which.

### Which skills a permission lets the caller run

**A peer may run what an agent declares; what an admin assigned needs a grant.**

- A permission lets Agent A run the skills Agent B **declares itself** (the skills in B's own repository).
- A skill **assigned to B from the skills library** (one at a time, or through a skill set) is not included. When A asks B to run it, the call is refused with `skill_not_granted` and nothing runs. The refusal is recorded in the audit log. A message that only mentions such a skill with a leading slash (`/skill-name`) is refused too; writing the name without the slash delivers it.
- B itself, B's schedules and B's loops can always run every skill B holds. People are unaffected.
- An agent can run every skill on an agent **it spawned**. The reverse is not true: a spawned agent calling its parent needs a grant like any other agent.
- To let A run one library skill on B, an admin turns it on in A's **Permissions** tab, under **Library skills on agents this agent can call**. Each skill is granted separately and can be turned off again. Removing A's permission to call B also removes these grants.
- **After an upgrade, nothing is granted.** **Settings → Agents** shows a notice listing every call between agents that used a library skill in the last 30 days and is now refused, with a **Grant** button for each. The Permissions list also shows when each library skill was last used.
- **Asking in plain words is checked too.** If A describes the work without naming the skill ("please pay the invoice"), B's own model may decide to run the library skill. B checks again at the moment it loads a skill: inside a run that A asked for, a library skill A holds no grant for is refused, and B's model is told it may not run it for A. The refusal is recorded in the audit log like the one above, and it appears in the **Settings → Agents** notice with its **Grant** button.
- The same applies when A's request reaches B as a fan-out, a reminder, a loop or an event B subscribes to (an enabled subscription). It does not apply to B's own work, its schedules, people, or an agent calling an agent it spawned.
- **When B can't check inside itself**, B's **Permissions** tab shows a warning beside the grants, starting "Agents calling this agent are checked only for library skills they name". That happens when B runs on Gemini or Codex, or on an image that lacks or predates the check, and a calling agent lacks a grant for one of B's library skills. Recreating the agent on a current image fixes it, except on Gemini and Codex. Only people who manage B's skills see the warning.
- **Limits:** if Trinity can't be reached when B loads a skill, B lets it run rather than block B's own work. B can also still act on a skill's instructions it has read, or work it sends to itself while working for A (a task, a fan-out, a reminder, a loop or a schedule). Grant permissions only to agents you would trust with B's skills.
- The MCP tool `get_agent_skills` marks each library skill with `peer_needs_grant`.

### When a withdrawn permission takes effect

Each control re-reads the permission at a different moment, so removing one (or replacing the set with **Save Permissions**) reaches each at a different time:

| Control | Checked | A withdrawn permission stops it |
|---|---|---|
| Calling the agent (`chat_with_agent`, loops, reading its work) | on every call | at the next call |
| Event subscriptions | when the subscription is created, and again on every delivery | at the next event. The subscription itself is kept, so granting the permission again resumes it |
| Shared folders the agent reads from the other agent | when the container is built | at the agent's next start, which rebuilds it without that folder. **Restart the agent to apply it immediately**; until then a running agent keeps the folder mounted. When the permission goes because the other agent stopped being shared with you, Trinity rebuilds a running agent itself, once no task is running on it |

Turning **Mount Shared Folders** off on the consuming agent works the same way: the next start removes every `shared-in` folder it still has.

Unsharing the other agent from the calling agent's owner removes the permission (see above). When the owner loses access another way (for example, they are no longer an admin), the permission is kept but has no effect, at the same moments as a withdrawn one: calls stop at the next call, events at the next event, and the folder at the agent's next start (until then the agent's page shows that a restart is needed). Everything resumes when the owner can open that agent again.

## For Agents

- Agents do not need to handle permissions themselves. Granting and withdrawing is **human-only**: an agent-scoped API key is refused on the write routes below, so an agent can never grant itself or another agent access.
- Read an agent's permission edges over MCP with `get_agent_permissions`. The list is observed within the caller's view (`observed_within`): an edge whose target has no container, or that you cannot reach, is not listed, so a missing edge is not a removed edge. For the agent's own key, its owner or an admin, each row also carries `owner_has_access`; `false` means the agent's owner can't open that agent, so the permission has no effect. A shared folder already mounted from that agent stays until the agent restarts. A shared viewer gets no such field. Granting stays in the UI.
- The MCP tools that reach another agent's work check the permission before they run: chat, loops, and the tools that read another agent's schedules, executions, fan-out batches, reports, and operator-queue items. No special handling is required in agent code — read the `Access denied` result and ask an operator to check the permission and the owner's access to the other agent. The refusal is the same whether the other agent is missing or out of reach.

**API Endpoints**: See [Backend API Docs](http://localhost:8000/docs) for full schemas.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/permissions` | GET | The agents this agent may call (any user with access to the agent; the agent's own key, its owner and admins also get `owner_has_access` per row) |
| `/api/agents/{name}/permissions` | PUT | Replace the whole set (owner or admin; human only) |
| `/api/agents/{name}/permissions/{target}` | POST | Grant one target (owner or admin; human only) |
| `/api/agents/{name}/permissions/{target}` | DELETE | Withdraw one target (owner or admin; human only) |
| `/api/agents/permissions-edges` | GET | Every permission edge between agents you can access, in one call. An edge from an agent you own (or any agent, for an admin) also says `owner_has_access`: false when that agent's owner can't open the target, so the permission has no effect. A shared folder already mounted from the target stays until that agent restarts |
| `/api/agents/{name}/peer-skills` | GET | For each agent `name` may call: the library skills on it, and whether `name` may run each |
| `/api/agents/{name}/peer-skills/{target}/{skill}` | PUT | Let `name` run the library skill `skill` on `target` (admin; human only) |
| `/api/agents/{name}/peer-skills/{target}/{skill}` | DELETE | Take that grant back (admin; human only) |
| `/api/skills/peer-grants/drift` | GET | Calls between agents that used a library skill in the last 30 days and are now refused (admin) |
| `/api/agents/{name}/reach/{target}` | GET | Whether `name` may call `target` — `{source_agent, target_agent, reachable}`, decided from the permission or the spawn record and the owner's access to `target`, never from which containers are running. Answered for the agent's own key, its owner and admins only. The MCP server's agent-to-agent check reads it |

Every grant, replacement and withdrawal is written to the audit log.

## See Also

- [Agent Network](agent-network.md) -- how agents discover and communicate with each other
- [Event Subscriptions](event-subscriptions.md) -- pub/sub messaging between agents (gated by permissions)
