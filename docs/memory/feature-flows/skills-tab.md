# Feature: Skills Tab — own and shared skills, Run, Requires approval (trinity-enterprise#754)

## Overview

One **Skills** tab on the agent page shows everything the agent can do: its **own skills** (the agent's `.claude/skills/`, live, or the last-known list when it is stopped) and its **shared skills** (platform library assignments and sets). Each skill is one fixed-size card with Run / Edit & Run; the owner or an admin also gets a **Requires approval** toggle and an approver-kind picker (the ent#753 gate map). It replaced the Playbooks tab (PLAYBOOK-001, retired flow [playbooks-tab.md](playbooks-tab.md)) and the library-only Skills tab (§22.2's surface); `PlaybooksPanel.vue` and `SkillsPanel.vue` are deleted.

Requirement: `docs/memory/requirements/skills.md` §22.1 (the Shared section is §22.2). All code is OSS; the `approver` kind appears only on an install with a registered assignments provider (`skill_gate_map_service.approver_kinds()`).

## User Story

As an agent owner, I want to see, run and gate every skill my agent has — its own and the library's — in one place, even while the agent is stopped, so that I never have to guess which tab holds a skill or whether running it needs someone's approval.

## Entry Points

- **UI tab**: `src/frontend/src/utils/agentTabs.js:75` — `{ id: 'skills', label: 'Skills' }` in Playbooks' former slot, for **every** viewer with access (the system agent included). Rendered at `src/frontend/src/views/AgentDetail.vue:270-280` (`<SkillsTab>`).
- **Deep links**: `?tab=skills`; the legacy `?tab=playbooks` resolves here through `TAB_ALIASES` (`agentTabs.js:27`) → `resolveDeepLinkTab` (`AgentDetail.vue:442`), applied by `applyDeepLinkRouting` in both `onMounted` (`:1419`) and `onActivated` (`:1469`). Also reached from the Library page's "Assigned to" chips (`/agents/{name}?tab=skills`) and the Overview tab's "N skills" button (`components/OverviewPanel.vue:532`).
- **API** (no new routes):

| Purpose | Route |
|---|---|
| Own list (live or last-known) | `GET /api/agents/{name}/playbooks?last_known=true` |
| Shared list | `GET /api/skills/library/status`, `GET /api/agents/{name}/skills`, `GET /api/skills/library`, `GET /api/agents/{name}/skill-sets?probe=true`, `GET /api/skills/library/sets` |
| Approval | `GET /api/agents/{name}/skill-gates[?probe=true]`, `PUT` / `DELETE /api/agents/{name}/skill-gates/{skill}` |
| Run | `POST /api/agents/{name}/task` `{message: "/<name>", async_mode: true}` |
| Assignment verbs | `PUT /api/agents/{name}/skills`, `POST /api/agents/{name}/skills/inject`, `POST` / `DELETE /api/agents/{name}/skill-sets/{set}` ([skill-assignment.md](skill-assignment.md)) |
| Self-approved marker | `GET /api/agents/{name}/executions[/{id}]`, `GET /api/enterprise/client-portal/agents/{agent}/history` |

## Frontend Layer

### Components

| File | Role |
|---|---|
| `components/skills/SkillsTab.vue` | The tab: filter, in-agent enforcement line, Own section, Shared section, the three dialogs |
| `components/skills/SkillCard.vue` | One card with fixed-height slots; renders decisions, emits verbs |
| `components/skills/SkillAssignModal.vue` | "Assign skills": the library picker, moved out of the deleted `SkillsPanel.vue`; **Select all** / **Deselect all** on the list's header row and the confirm before a save drops an approval requirement (trinity-enterprise#539) |
| `utils/skillAssignDraft.js` | The dialog's draft rules, pure: `bulkSelection` (what each bulk button would change, and its disabled reason), `withSelectAll` / `withDeselectAll`, `gatedRemovals` (whether Save confirms), `removalConfirm` (its words) |
| `components/skills/SkillDetailsModal.vue` | A Shared card's full story: the #2914 conflict + "Unassign library skill", every delivery warning, the injection error, the superseded text |
| `components/skills/AgentSkillSets.vue` | Shown inside the "Manage sets" `BaseModal`; a deprecated member gets a line with the `deprecated` badge, and the set-assign note names deprecated members and missing binaries (ent#736) |
| `components/skills/ExecutionGateMarker.vue` | "Ran without approval" — `badge` (list row) or `line` (detail, Workspace turn) |
| `utils/skillCards.js` | Every rule, as a pure module (`buildSkillCards`, `modeChip`, `gateKeyFor`, `kindLabel`, …) |
| `components/base/BaseBadge.vue:22-27,60-64` | Gains `size: 'md' \| 'sm'`; `sm` (11px) is the card's mode chip |

#### Layout (`SkillsTab.vue`)

- **Header** (`:18-62`): title, a filter box that narrows both sections by name or description (`matches()`, `:404`, over `utils/skillFilter.js::matchesQuery`, the rule the dialog and the Library share), the stated total (`totalLine`, `:414`: "12 own · 5 shared", plus "· 3 shown" while filtering; each part waits for its read, and a stopped agent with no kept list has no own part), and the in-agent enforcement line (below).
- **One box** (`BoundedRegion`, `:67-295`, trinity#3448): Own and Shared scroll together in one region that fills the window, and the header stays out of it. `AgentDetail.vue::BOUNDED_TABS` makes the page `min-h-dvh flex flex-col`, and every link down to the region is `grow basis-0 flex flex-col`, so the page never follows the skill count; below the region's 20rem floor it scrolls by the shortfall only. Own's heading is sticky at the top. Shared's heading block (`skills-shared-head`: title, count, Assign skills, Manage sets, Sync now and the shared line) is `sticky top-0 sm:bottom-0`: from 640 px up it docks to the bottom edge while the reader is in Own and to the top once they reach Shared, so the assignment verbs stay in view with a long Own list; below 640 px, where the buttons wrap and a dock would take a third of the box, it only sticks at the top. It can travel the whole box because its section is `display: contents`, so the region is its containing block. `scroll-pt-14 sm:scroll-pb-20` keep a card reached by Tab clear of both headings. The box has no bottom padding, because a sticky `bottom-0` stops at the padding edge; the inset is on the Shared body. A filter change and an agent switch call `scrollToTop()`.
- **Own skills** (`:60-124`): count of the cards it lists, kept gates included (`ownCount`, `:381-382`), a meta line (`ownBanner`, `:412-429`), then by `viewState` (`ownView`, `:392-400`): skeleton / `LoadFailed` (retry → `store.loadAgentList()`) / empty text (`ownEmptyText`, `:402-410`) / a grid of own cards plus kept-gate cards.
  - meta line, live: `From .claude/skills` (the agent's `skill_paths`, each folder once: in the agent container `.claude/skills/` and `~/.claude/skills/` are one folder, which an image older than this change lists twice; the store drops the repeat, `stores/skills.js:202-204`);
  - meta line, last-known (warning tone): "The agent is stopped. Start the agent to run. Showing its skills as of <relative time>." or "The agent isn't answering. Showing its skills as of …"; the absolute time is on hover (`Listed <date>`).
- **Shared skills** (`:127-267`):
  - head: count (`store.assigned.length`); for the owner or an admin (not on the system agent), on a configured library: **Assign skills** (opens `SkillAssignModal`), **Manage sets** (opens `AgentSkillSets` in a `BaseModal`), **Sync now** (disabled while stopped; primary-styled while a save did not deliver — `pendingSync`, #2703; `store.inject()`);
  - the Assign skills dialog (`SkillAssignModal.vue`, trinity-enterprise#539, filter and pending marks trinity-enterprise#660, see [skill-assignment.md](skill-assignment.md)): the list's header row carries "N skills in the library" ("N in the library · M shown" while filtering) and two ghost buttons. **Select all** ticks every listed skill except deprecated ones (a held deprecated skill keeps its tick), never a set's locked row and never a name the PUT refuses (`SKILL_NAME_RE`). **Deselect all** unticks every listed skill except a set-only one. Both change only the draft, and only listed rows: an assignment whose skill left the library stays, and its card's Unassign removes it. Each is disabled with its reason as the title (not loaded, no library, empty library, a save in flight, nothing to change), and enabled titles count what the click changes. Deselect all carries `data-destructive`, so the dialog never opens on it. Focus never falls out of the dialog: a `flush: 'post'` watcher over the bulk buttons' disabled states, `dirty`, `saving` and the confirm moves focus off a control that was just disabled or removed (to the bulk button that undoes it, else Close), whatever disabled it: its own click, a manual tick, Reset, Save or the confirm closing. **Save** asks first (a `ConfirmDialog`, opening on Cancel) when it would take a skill with an approval requirement off the agent, because a person's unassign drops it (trinity-enterprise#753). A save that removes anything re-reads the gate map first, so a requirement added since the tab opened counts. With the map unreadable it asks for any removal. A name an assigned set still holds does not ask (unless a held set is unresolved, when the server keeps only set-only rows), and neither does a `conflict` name;
  - set chips: up to 3 (`MAX_SET_CHIPS`) + "+N more"; purple when complete, warning with a dot when partial, unresolved or missing credentials (`setVariant` / `setTitle`), plus "Some sets need credentials" when any set lacks them; a failed sets read shows "Couldn't read this agent's sets" with a Retry (`store.loadSets()`) instead of an absent line; a click opens Manage sets;
  - the shared line (`:194-204`): the last verb's outcome (save / unassign / sync error, plus the #3136 missing-dependency clause and then the ent#672 deprecation note; the line truncates and its `title` carries every clause), else "Last sync <time>" or "Not synced from this screen yet: statuses appear after a sync. Skills are also copied in when the agent starts.";
  - body: skeleton / `LoadFailed` / the named empty states by `store.emptyReason` (`library_unconfigured` with an admin link to `/settings?tab=agents`, `library_empty`, `none_assigned` worded by role) / "No shared skill matches the filter." / the grid.

#### Exactly one section per skill (`utils/skillCards.js::buildSkillCards`, `:141-296`)

```
Shared  = one card per assignment row (store.assigned), joined to its library entry
          and to the live/last-known entry with the same name or dir          (:165-235)
Own     = every listed skill s that Shared does not render                    (:238-269)
            assigned  = a row exists for s.name or skillDir(s)
            own_copy  = s.name/dir is a #2914 conflict, or s.source == "agent"
            assigned and not own_copy → skipped (Shared renders it)
            s.source == "platform" and not assigned → "from library" badge (a leftover)
Kept    = gates matching no card, only once a list is known (live|last_known) (:272-279)
```

- A #2914 **name conflict** renders in both sections, as before: the Own card is the agent's copy, which runs; the Shared card keeps the assignment with a "name conflict" badge, Run disabled, and a note that opens the details dialog.
- An **old agent image** (no `source` / `dir` / `approval`): `skillDir()` (`:65-70`) derives the directory from `path`; an assigned name renders only in Shared, an unassigned one in Own; no leftover badge, no own-skill recommendation.
- An **orphaned assignment** (no longer in the library) is a Shared card with the note "No longer in the library".
- **Gate matching** (`findGate`, `:163-168`) checks the name, then the dir, casefolded. The key a write uses is `gateKeyFor({name, dir})` (`:76-80`): the name if it matches `SKILL_NAME_RE` (`:28`, the backend's `skill_packaging.SKILL_NAME_RE`), else the dir, lower-cased. With neither, the toggle is disabled with the reason (`cantCarry`, `:298`).

#### The card (`SkillCard.vue`)

Every slot has a fixed height, so content never changes a card's size; long text clips with the full text on hover or in the details dialog.

| Slot | Lines | Content |
|---|---|---|
| Name | `:17-24` | `/name` (+ the library version, short SHA) |
| Badge area | `:29-59` | One line on Own, two on Shared. The author's mode chip first (`BaseBadge size="sm"`), then platform facts: `via <set>`, `deprecated`, `name conflict` or the last sync's `synced` / `up to date` / `partial` / `failed`, `from library`, `not user-invocable` |
| Description + hint | `:63-78` | Two lines + the argument hint. While a verb's error stands, an `InlineError` replaces them (dismissible). No description (missing, blank or whitespace) reads, muted italic, "No description yet. Add `description:` to its SKILL.md.", the hover naming the file (`.claude/skills/<dir>/SKILL.md` for an own skill, "this skill's SKILL.md in the skills library" for a shared one); the details dialog shows the same line. One rule, `utils/skillCards.js::descriptionLine` over `utils/skillDescription.js::describeSkill` (trinity-enterprise#584, requirements/skills.md §23) |
| Note line (Shared) | `:81-98` | First match of: conflict → injection error → one delivery warning → "N delivery warnings" → "Superseded by …" → "No longer in the library" → "Not in the agent yet: sync now, or start it again". A note with detail is a button that opens `SkillDetailsModal` |
| Gate line | `:101-113` | Shown to everyone (below) |
| Verbs | `:116-155` | **Run**, **Edit & Run**, **Unassign** (Shared, owner/admin; disabled for a set-only member, with the reason); on a kept-gate card only **Clear gate** |
| Approval row | `:158-189` | Owner/admin, not a ghost, not the system agent: `BaseToggle` "Requires approval" + `BaseSelect size="sm"` approver kind (BaseButton sm's box, 28.8px, so it sits inside the 40px row; disabled while approval is off, still a bordered box at .45); on a kept-gate card, "Gate set <date>" |

**Mode chip** (`MODE_CHIPS` / `modeChip`, `:32-43`) — the author's `automation:` frontmatter, a declaration nothing enforces:

| `automation` | Chip | Variant |
|---|---|---|
| `autonomous` | runs unattended (loop icon) | `autonomous` |
| `gated` | asks mid-run (pause icon) | `info` |
| `manual` | start by hand (person icon) | `neutral` |
| anything else | the raw value | `neutral` |

The raw value is on hover (`automation: <value>`). "Approval" and "gated" belong only to the enforced gate.

#### Run (`SkillsTab.vue::onRun`, `:502-530` → `stores/skills.js::runSkill`, `:234-243`)

```javascript
const response = await api.post(`/api/agents/${agentName.value}/task`, {
  message: `/${skillName}`,
  async_mode: true,   // the shared client times out at 30 s; a run is accepted, not awaited
})
```

| Answer | What the page does |
|---|---|
| 202 `pending_approval` (`utils/skillGate.js::pendingApprovalMessage`) | Info toast with the server's message for 8 s (`PENDING_NOTICE_TOAST`); no navigation — nothing ran (trinity#3274) |
| Named gate refusal (`isGateRefusal`: `X-Trinity-Error-Code` + `detail.status === 'refused'`) | Error toast (`apiErrorMessage`), kept until dismissed (`composables/useNotification.js:39`) |
| Any other error | `InlineError` on the card: `Could not run /<name>` or the server's message |
| Accepted `{status: "accepted", execution_id}` | `emit('run-with-instructions', '__NAVIGATE_TASKS__:<id>')` → `AgentDetail.vue:1568-1588` opens Tasks with `?execution=<id>` |

**On the Tasks tab the run is still going.** The panel's 5 s poll re-reads the list while any loaded row is `queued`, `running` or `pending_retry`, and stops when none is (`TasksPanel.vue::shouldRereadExecutions`, `:762-770`; `IN_FLIGHT_STATUSES`, `:638-645`). It never stacks a read on one still out, and it holds off while a task typed into the panel is awaited, whose local row stands for it (a read meanwhile would list it twice). Only the latest read is applied (`loadExecutions`, `:719-746`), so a slow read for the agent the page left is dropped. The highlighted row is opened and scrolled to once, on the first read that answers, never again on a re-read. A row whose status changes drops the details read while it ran, and the open one re-reads them in place (`settleDetails`, `:748-760`).

**Edit & Run** (`onEditRun`, `:532-534`) emits `/<name> `, which prefills the Tasks input. It needs only `user_invocable`.

Run enablement (`runVerdict`, `skillCards.js:108-118`), checked in order:

| Condition | Run | Hover text |
|---|---|---|
| Agent not running | off | Start the agent to run |
| List not live (last-known) | off | The agent isn't answering right now |
| Shared card whose name the agent's own skill shadows | off | The agent's own skill of this name runs: use it from Own skills |
| Not in the live list | off | Not in the agent yet: sync now, or start it again |
| The listing's `user_invocable` is false (frontmatter `user-invocable: false`) | off | This skill is not user-invocable |
| Gated | on | Asks the approver first: nothing runs until they say yes |

The last-known list never drives Run.

#### Gate line and approval row

Gate line (`gateLineFor`, `skillCards.js:120-134`). It names a **kind**, never a person: the map is readable by every viewer and by agent keys.

| State | Icon | Line |
|---|---|---|
| Gated, `approvers[kind].viewer_fills` | lock | Needs approval: you approve this |
| Gated, the kind reaches nobody (`reachable: false`; with no `approvers` row, the gate's own `approver_reachable`) | warning | Needs approval from <kind>: nobody fills it yet |
| Gated | lock | Needs approval from <kind> (`primary` → "the primary contact", `approver` → "an approver", `role:<id>` → the entry's `label`, else the humanised id — trinity-enterprise#848) |
| Not gated, `approval: recommended`, and the approval row is shown | warning | Author recommends approval: not gated |

`recommended` reads the library entry's `approval` (Shared) or the agent server's `approval` field (both sections).

Approval row (`SkillCard.vue:158-189`, `:219-248`):
- the picker lists `approvers` (fallback: `primary`); a kind nobody fills is listed as `(nobody yet)` and cannot be selected; a gate whose kind the install no longer offers is appended, disabled;
- canon roles (trinity-enterprise#848, `kind: "role:<id>"`) follow the kinds in an `<optgroup label="Roles">`, labelled by `utils/skillCards.kindOptionLabel` (a kind's own name, else the API's `label`, else the humanised id); the same "(nobody yet)" / disabled rule; a stored role no longer listed is appended to the group, disabled; with no roles (OSS) there is no group;
- toggle on → `set-gate` with the shown kind: the gate's own, else the first reachable kind, else `primary` — never a bodiless PUT;
- toggle off → `clear-gate`; changing the kind of a gated skill → `set-gate` with the new kind;
- `SkillsTab.onSetGate` / `onClearGate` (`:536-544`) → `stores/skillGates.js::setGate` / `clearGate`.

**Kept gates** (ent#753: sticky until cleared): a gate whose skill is not in the listed skills renders as a dashed card under Own: "Not in this agent's skills list: gate kept", description "This gate stays until someone clears it.", **Clear gate** for the owner or an admin (it may guard a `.claude/commands/` entry). They render only once a list is known.

#### In-agent enforcement line (`SkillsTab.vue:451-466`)

Shown where the approval row is (owner or admin, not a ghost, not the system agent) and the agent has at least one gate (`enforcementSlot`). The slot is reserved as soon as gates exist, so the background probe swaps text in place.

| `hook` | Line |
|---|---|
| `ok`, `unknown`, `null` | nothing |
| `unsupported_runtime` | This agent's runtime can't enforce gates inside the agent; requests that name a gated skill still wait for approval. (Codex and Gemini; OpenCode runs the gate through its guard bridge, trinity-enterprise#1382.) |
| `predates` | This agent's image predates the in-agent gate check; recreate the agent to enforce gates inside it. |
| `skipped` (trinity-enterprise#1176) | Gates can't be checked inside this agent: Claude Code on this agent is using cached organization settings, so it skips Trinity's guardrails. Its turns run without skills. A shared person's turn is refused until that is fixed, and so is a visitor's while visitors may not run commands. |
| `missing` / `not_root_owned` / `writable` / `not_loaded` | The in-agent gate check isn't intact on this agent (<value>); recreate the agent to restore it. (`not_loaded`: an OpenCode turn's guard did not load; the existing fallback sentence, no new copy.) |

#### A skill the runtime will refuse to run (trinity-enterprise#1382)

The agent server marks a listed skill `run_refusal: "shell_line"` on OpenCode only, when the skill's text holds a shell line, which OpenCode would run before the model starts with no guardrail check, so a run is refused ([opencode-runtime.md](opencode-runtime.md)). `utils/skillCards.js::runRefusalOf` reads it (an unknown code or none is ignored, so an older image or another runtime shows nothing):

- **Card**: a `warning` badge with a dot, *won't run on OpenCode*, first after the mode chip (`testid` `skill-run-refusal-<name>`); the hover carries the reason and the fix (`RUN_REFUSALS.shell_line.title`). On a Shared card it is read from the live copy, and not shown when the agent's own copy of that name is what runs (its Own card says it). Run stays offered: the refusal at run time is the authority.
- **Stated total**: *N skills won't run on OpenCode* in warning tone after the counts (`skills-run-refusal-warning`), counted over every card whatever the filter shows; the hover lists the names and the fix. It sits in the total line's reserved `h-5`, which now truncates, so the warning landing moves nothing.

#### Self-approved marker (`ExecutionGateMarker.vue`)

A run that went through without approval because its requester is the approver (ent#752's `self_approved` record):
- **Tasks row**: `TasksPanel.vue:244-247`, a `locked` badge "ran without approval" after the compacted chip, from `task.gate_self_approved` / `gate_self_approved_by_viewer` (list read `TasksPanel.vue:724`);
- **Execution page**: `views/ExecutionDetail.vue:179,205-210`, a line in the Execution Origin card (the card also shows when the run has no other origin data);
- **Workspace turn**: `components/portal/PortalConversation.vue:472-477`, a line under the agent bubble, from `assistantRow` (`portalUtils.js:2143-2161`). History rows map through it (`PortalConversation.vue:1508-1517`). A just-finished turn gets the flag from the reply poll (`replyFields`, `portalUtils.js:2246-2259` → `PortalConversation.vue:2162-2172`), as does a reattached turn (`PortalConversation.vue:1625-1626`).

Copy: "Ran without approval: you are the approver." for the requester, else "Ran without approval: its approver started it.".

### State Management

**`stores/skills.js`** (agent-scoped, #235) gains the agent's own listing (`:85-98`):
- `agentList`, `agentListPaths`, `agentListAt` (`captured_at`), `agentListReason` (`stopped` | `unreachable`), `agentListError`, `agentListLoaded`;
- `agentListState`: `idle | live | last_known | none | failed`;
- `loadAgentList(name)` (`:188-225`) has a sequence guard plus an agent check. A 404 / 503 / 504 is `none`, a known state (stopped or unreachable with no copy kept). Any other failure is `failed` only before the first success: a failed refresh keeps what is on screen;
- `runSkill(name)` (`:234-243`) returns `{held}` (a 202) or `{executionId}`, and throws on any error, a gate refusal included.

**`stores/skillGates.js`** (new, agent-scoped):
- holds `gates`, `approvers`, `approverKinds`, `hook`, and per-skill `busy` / `errors` keyed by the lower-cased gate key;
- `load(name, {probe})` (`:86-90`) reads the map, then probes in the background, so a slow agent never holds the toggles back;
- `write()` (`:96-114`) re-reads the map for the agent it wrote to, and drops the answer if the page moved to another agent (KeepAlive);
- the PUT's `warnings` (e.g. `approver_unassigned`) need no state of their own: the map is re-read after every write, and its `reachable: false` is what the card's "nobody fills it yet" says.

**Refetch of the own list** (`SkillsTab.vue:609-658`):
- agent switch → full `loadAll()`: one list read and one probe, even when the next agent is in another state or has a tick of its own (one watcher takes the agent and its state together);
- status change on the same agent → `loadAgentList()` plus, for the approval-row viewer, a re-probe;
- the `agent_skills_changed` tick (`store.changedAt[agent]`, #2703) on the same agent;
- the Manage sets dialog closing;
- after save / unassign / sync (`onSaved`, `onUnassign`, `onSync`).

`onUnmounted` (`:660-663`) clears both stores. Switching tab unmounts the tab; leaving the KeepAlive'd page does not.

### API Calls

On load (`loadAll`, `SkillsTab.vue:609-614`):

```javascript
store.load(name)                 // GET /api/skills/library/status + GET /api/agents/{n}/skills;
                                 // configured → GET /api/skills/library,
                                 //   GET /api/agents/{n}/skill-sets?probe=true, GET /api/skills/library/sets
store.loadAgentList(name)        // GET /api/agents/{n}/playbooks  params {last_known: true}
gatesStore.load(name, { probe }) // GET /api/agents/{n}/skill-gates; then ?probe=true when probe (approval-row viewer)
```

Writes: `PUT /api/agents/{n}/skill-gates/{key}` `{approver}`, `DELETE /api/agents/{n}/skill-gates/{key}`, `POST /api/agents/{n}/task`, plus the assignment verbs in [skill-assignment.md](skill-assignment.md).

### Loading, failures and agent switches

- **A section draws once every read it is built from has answered, or failed.** `SkillsTab.vue` computes `gatesKnown` (`skillGates.hasLoaded || error`) and `sharedKnown` (`skills.sharedLoaded || error`). Own needs the agent's list, the assignments and the gate map; Shared needs the assignments and the map. `stores/skills.js::sharedLoaded` is per agent: status, assignments, the library list when configured, then the sets read. `emptyReason` stays null until it is set. `buildSkillCards({assignmentsKnown, gatesKnown})` calls nothing "left from the library" and holds every approval toggle until both are known.
- **Failures are named.** Shared shows `LoadFailed` with Retry, carrying the library read's own error. A failed gate map gets a line for everyone (`skills-gates-error`), with Retry. Own's 404/503/504 is the known "none" state; a running agent offers "Check again" (`skills-own-retry`). A failed refresh keeps the list behind the stale banner, with Retry. A 200 that is not a listing is a failure.
- **Agent switch.** The tab outlives a switch. `resetView()` clears the outcome line, card errors, the pending-sync emphasis, the three dialogs, the Unassign confirm and the filter. Run, Unassign and Sync drop an answer for an agent the page has left. Every read and write in `stores/skills.js` checks its answer against the agent it was asked for, and a load also against a newer load. A write's follow-up read targets that agent. The per-agent busy flags reset with the agent, and `saveAssignments` answers `null` when superseded.
- **Unassign** opens a `ConfirmDialog` that says, before anything happens, that the library skill will be removed from this agent, "along with its approval requirement" when the card is gated; focus lands on Cancel. The details dialog's "Unassign library skill" and Manage sets' "Unassign set" carry `data-destructive`, so neither takes initial focus.
- **Gate writes.** A card's `gateKey` is the matched gate's own key when gated (it may be the directory), else `gateKeyFor` (the name, which is what a request types). `SkillCard`'s default kind is computed from the current map; a pick holds the select only until its write settles. Each switch is named "Requires approval for /<name>" (`BaseToggle` lets `aria-label` name a labelled switch).

### Roles, ghosts, the system agent

`SkillsTab` props come from the agent payload: `can_share` (owner or admin, `routers/agents.py:493`), `is_system`, `ephemeral`.

| Viewer / agent | Tab, Run, Edit & Run, gate line | Approval row, hook probe (`showOwnerRow`, `:352`) | Assign / Manage sets / Sync / Unassign / Clear gate (`showManage`, `:354`) |
|---|---|---|---|
| Owner or admin | yes | yes | yes |
| Shared user, other viewer | yes | no | no |
| System agent (any viewer) | yes | no | no |
| Ephemeral (ghost) agent, owner | yes | no (ent#753 refuses gates on ghosts) | yes |

The server enforces the same lines: gate writes need a person who owns the agent or is an admin (or a `skills.manage` holder, never on itself) — [skill-gate.md](skill-gate.md) §6; `probe` is honoured only for a person who may manage the agent's skills; assignment writes go through the ent#596 fence (`get_skill_managed_agent_by_name`).

### Vocabulary (agent surfaces say "skills"; API names unchanged)

`components/chat/ChatInput.vue:25` (`/` menu heading) and `:248` (placeholder); `views/PublicChat.vue:285`; `components/portal/PortalConversation.vue:1879` ("/ for skills"); `components/portal/PortalTypeahead.vue:104` (heading) and `:110` (screen-reader count); `components/portal/portalUtils.js:1057` (empty line); `components/DashboardPanel.vue:149`; `components/ExposedToolsPanel.vue:14` ("Exposed skills"); `components/ConnectorChannelPanel.vue:6`; `components/SharingPanel.vue:210`. `/playbooks`, `exposed_playbooks`, `run_playbook` and `list_playbooks` keep their names.

## Backend Layer

### 1. One proxy of the agent's list — `services/agent_skills_listing.py` (new)

```
GET /api/agents/{n}/playbooks[?last_known]   routers/agent_files.py:79-102   (AuthorizedAgentByName)
GET /api/public/playbooks/{token}            routers/public.py:408-446       (link token)
connector_service.fetch_live_playbooks       services/connector_service.py:108-129
        │
        ▼
fetch_live(agent)                                                       :94-128
  ├─ docker_service.agent_container_state(agent)   (tri-state, a fresh read)
  │    None (Docker unreadable) → SkillsListUnavailable(unreachable, 503, "Could not read the agent's state")
  │    "missing"           → SkillsListUnavailable(not_found,   404, "Agent not found")
  │    "stopped"           → SkillsListUnavailable(not_running, 503, "Agent is not running. Start the agent to view its skills.")
  ├─ GET http://agent-{n}:8000/api/skills   (agent_httpx_client, 10 s)
  │    timeout             → (unreachable, 504, "Agent is starting up, please try again")
  │    connect error       → (unreachable, 503, "Could not connect to agent")
  │    non-200             → (agent_error, <status>, "Agent returned error: …")
  └─ 200 → remember(agent, body) → body
list_skills(agent, last_known)          (the agent-page route only)     :131-155
  └─ not_running | unreachable, last_known=true, recall() has a copy →
       200 {skills, count, skill_paths, last_known: {captured_at, reason: "stopped" | "unreachable"}}
     anything else → the original error, unchanged
```

- **`remember`** (`:158-182`) keeps only a dict whose `skills` is a list, as `{skills, skill_paths, captured_at}`. A live EMPTY list replaces the copy. A JSON body over `MAX_CACHED_BYTES` (256 KB, `:53`) is not kept AND drops the older copy, which is never served as current. It writes through `redis_breaker_util.get_breaker_redis()` (1 s socket timeouts, `None` when down); a failed write is logged and the live answer still returns.
- **`recall`** (`:185-206`) returns `None` for no key, Redis down, or a malformed value (shape-checked).
- **`forget`** (`:209-217`) never raises.
- **`public_view`** (`:220-232`) keeps each skill to `PUBLIC_SKILL_FIELDS` (`:58-61`), the eight fields the public link carried before #754, and the top level to `PUBLIC_LISTING_FIELDS` (`:63`: `skills`, `count`, `skill_paths`), so `source` / `dir` / `approval`, and any later key or field, never reach an anonymous visitor. An entry that is not a skill is dropped; an answer that is not a skills list is `None`.
- Callers keep their own wording: `/playbooks` maps the exception's status and detail, and any other exception (e.g. a non-JSON body) to 500 `Failed to fetch playbooks (<ExceptionClass> — details in backend logs)`, with the exception and its traceback logged (abilityai/trinity-enterprise#1117). The public route maps `not_found` / `not_running` to 503 "Agent is not running"; for an `agent_error` it keeps the agent's status but answers one fixed sentence, "The agent could not list its skills" (the agent's body is logged, never handed to an anonymous visitor), and a 200 that is not a skills list is 502 with the same sentence. The connector says "Agent is not running." for `not_running`.
- Not routed: the Workspace roster (`client_portal/service.py:1389`, `_read_skills`) reads the agent directly and keeps only title / description / starter, so it neither writes nor serves the copy.
- **Descriptions are cleaned here** (trinity-enterprise#584): `fetch_live` and `recall` pass every skill's `description` through `services/skill_packaging.py::clean_description`, so a blank or whitespace value is `null` on the Skills tab, the chat `/` menu, the public link and the gate cards (which read the kept copy), and a copy kept by an older backend is cleaned when read. The Workspace path is cleaned in `connector_service.resolve_exposed_playbooks`.

**Redis key** `agent:skills_list:{name}` (`KEY_PREFIX`, `:49`), no TTL:
- **written** by every successful live read through `fetch_live`: the Skills tab, the chat `/` menu, the Dashboard's update-dashboard check, the exposed-skills picker, the public link, the connector;
- **cleared** by `clear_agent_runtime_state` (`services/agent_runtime_state.py:212-219`; the keyspace is registered in `CLEARED_KEYSPACES`, `:81`, for `test_1560_agent_redis_key_parity`), which runs on delete (`routers/agents.py:827`), rename, both names (`routers/agent_rename.py:205-206`), failed create (`agent_service/crud.py:3148`), ghost teardown (`agent_service/ephemeral.py:171`), retention purge (`cleanup_service.py:1736`) and orphaned-ghost reclaim (`cleanup_service.py:2116`);
- **cleared again on the create path**, beside `clear_agent_breakers` (`agent_service/crud.py:3379-3380`): a live read in flight during a delete could have written it back;
- **never cleared** on stop or start (`clear_agent_breakers`, which runs on every start, does not touch it).

### 2. The gate map read gains two fields — `routers/skill_gate.py:98-118`

Auth is unchanged (`get_skill_gate_readable_agent_by_name`). Models: `SkillGateApproverStatus` / `SkillGateMapResponse` (`models.py:3877-3902`).

- **`approvers: [{kind, reachable, viewer_fills, label, role_id}]`**, one entry per kind in `approver_kinds()`, then one per canon role on the agent's roster (trinity-enterprise#848; see [skill-gate.md](skill-gate.md) §6) (`skill_gate_map_service.approver_status`, `:156-179`):
  - `reachable`: the kind resolves to at least one person (`skill_gate_service.approver_people`, `skill_gate_service.py:311-319`, which is `_approvers` without the refusal);
  - `viewer_fills`: `requester_from_principal(caller)` (`skill_gate_service.py:658-681`) is a person and its casefolded email is in that list. These are the functions `enforce` uses to decide self-approval, so the card cannot say "you approve this" for a run the gate would hold. An agent key, a connector or the event loopback never fills a kind;
  - booleans only: no name or email.
- **`hook`** with `?probe=true` (`skill_gate_map_service._read_health` + `hook_status`, `:253-280`):
  - honoured only when `is_person_principal(caller)` and `can_manage_agent_skills(caller, agent)` (the #3052 `probe` precedent); anyone else gets `null`;
  - one direct `agent_httpx_client` `GET /health`, capped at 3 s for the whole probe (`asyncio.wait_for`; httpx's own timeout is per phase), no circuit-breaker bookkeeping;
  - the agent's `skill_gate_hook` (`agent_server/routers/info.py:135`) when it is one of `ok | missing | not_root_owned | writable | unsupported_runtime | skipped` (`skipped`: the files are intact but Claude Code is not applying them, trinity-enterprise#1176); `predates` for a 200 without the field; `unknown` for no usable answer (stopped, timeout, non-200, not JSON, an unexpected value).
- MCP `list_skill_gates` (`src/mcp-server/src/tools/skills.ts:541-566`) passes the response through and sends no `probe`, so `hook` is `null` there.

### 3. "Ran without approval" flags — derived, no new column

- **Source**: ent#752's `self_approved` row in `skill_gate_requests`, written by `skill_gate_service.record_self_approval` at the `/task`, `/chat` and backstop seams; its UNIQUE `dispatched_execution_id` is the run the agent received.
- **`db.get_self_approved_runs(agent, ids)`** (`db/skill_gate_requests.py:169-187`, facade `database.py:2321`): one `SELECT dispatched_execution_id, requester_key … WHERE agent_name = ? AND state = 'self_approved' AND dispatched_execution_id IN (…)`.
- **`skill_gate_map_service.self_approved_flags(agent, ids, principal)`** (`:182-204`) → `{id: (True, by_viewer)}`. `by_viewer` is `requester_key == "person:" + casefold(email)` for a person principal, so the email never leaves the server. People only: a machine principal (an agent, connector or system key, or an agent-scoped MCP key) gets `{}`, since beside `source_user_email` the marker names who fills the approver kind (operator ruling; the `set_by` rule, #715). A person's own user-scoped MCP key is that person (`PERSON_SCOPES`, as in `enforce`) and reads the flags. The Workspace twin takes `viewer_is_person` for the same rule. It never raises: a failed read means no flags.
- **Executions**: `routers/schedules.py:891-917` (`get_agent_executions`, one batch read per page) and `:920-938` (`get_execution`) take `current_user` and add `gate_self_approved` / `gate_self_approved_by_viewer` (`ExecutionSummary` `models.py:4121-4122`, `ExecutionResponse` `:4178-4179`). The PERF-001 summary column list is unchanged.
- **Workspace**: `client_portal/router.py:1653-1678` (`portal_history`) → `service.get_history(agent, principal.email, …)` → `annotate_self_approved_turns` (`client_portal/service.py:4629`; `skill_gate_map_service.py:220-238`). Only assistant rows with an `execution_id` (#3166) are looked up, the viewer is the portal session's email, and questions, report rows and pre-#3166 rows read false. `PortalHistoryMessage` gains both fields (`client_portal/models.py:1012-1013`).

### Database Operations

- No new table, column or migration.
- Reads: `skill_gate_requests` (`state = 'self_approved'`, by `dispatched_execution_id`), `agent_skill_gates` (ent#753), `agent_skills` / `agent_skill_sets` (unchanged).
- Writes: only the existing gate and assignment writers ([skill-gate.md](skill-gate.md) §6, [skill-assignment.md](skill-assignment.md)).
- Redis: `agent:skills_list:{name}` (above).

## Agent Layer

`docker/base-image/agent_server/routers/skills.py`, `GET /api/skills` (`:366-416`). `SkillInfo` (`:32-52`) gains three informational fields; the agent can write both the marker and its frontmatter, so none of them decides access or gating.

| Field | Source |
|---|---|
| `source` | `platform` when `.trinity-skill.json` (`PLATFORM_MARKER_FILENAME`, `:25`) is a file in the skill dir, else `agent` (`_source`, `:253-257`) |
| `dir` | The directory name (`:343`); the gate fingerprint resolves a dir first |
| `approval` | `_approval` (`:260-275`): the `trinity:` block first, then the flat key, first non-null wins (the backend `skill_packaging.extract_contract` precedence); kept only if in `APPROVAL_VALUES` (`:29`, `{"recommended"}`); anything else is `null` with the #2850 warn-once skip |

The name-only fallback for an unreadable `SKILL.md` still carries `source` and `dir` (`:359-360`). The two constants are duplicated from `skill_packaging` (`META_FILENAME`, `APPROVAL_VALUES`) because the image cannot import the backend. Existing agents get the fields only after `./scripts/deploy/build-base-image.sh` and a recreate; until then the frontend falls back (`skillDir()` from `path`, no own-skill `approval`).

The scanner (`scan_skills_directory`, `:278-363`) walks one level of `.claude/skills/` and `~/.claude/skills/` (project skills win a duplicate name, sorted by name). The server runs as `developer` with `HOME=/home/developer`, so in the agent container the two are one folder: it is scanned and named once (`:379-384`). **Per-field frontmatter normalization (#2850)**: each field is coerced on its own through `_field` (`:245`), so one bad field drops to `null` and the rest of the record survives; the outer `except` is for an unreadable file only.

| Field | Accepted forms | Result |
|-------|----------------|--------|
| `allowed-tools` | `Read, Bash, Bash(git:*)` (Claude Code's string) or `[Read, Bash]` | The same `List[str]`; the string splits on commas at group depth 0 (`normalize_allowed_tools`, `:188`). A bool, mapping, number or unbalanced group → field skipped. Display metadata only: nothing enforces it |
| `description`, `automation` | String; YAML 1.1 scalars (`2026-01-01`, `42`, `yes`) become their string form | A list or mapping → field skipped |
| `argument-hint` | String; `[file]` / `[a, b]` restored to the bracketed string; `[]` → `null` | A nested collection → field skipped |
| `user-invocable` | Bool, or `"true"` / `"yes"` / `"1"` | Unchanged |
| `approval` | See above | Closed set |

A skipped field is warned once per `(file, field, value)` (`_SKIPPED_FIELD_WARNED`, `:121`), then logged at DEBUG.

## Side Effects

- **Redis**: `SET agent:skills_list:{name}` on each successful live read; `GET` only on the stopped / unreachable path with `last_known`; `DEL` on the lifecycle events above.
- **Agent `/health`**: one probe per tab load (and per status change) by the approval-row viewer.
- **Gate writes**: ent#753's marker ordering and audit rows (`skill_gate_set` / `skill_gate_cleared`, `details.via` from the principal) — [skill-gate.md](skill-gate.md) §6.
- **Run**: an async `/task` execution (Tasks list, execution row). A gated skill raises an approval and nothing runs. A run by the approver is self-approved: the `self_approved` record plus the audit row (ent#752).
- **Assignment verbs**: delivery plus the `agent_skills_changed` thin trigger (#2703) — [skill-injection.md](skill-injection.md).
- **WebSocket**: none added. The tab re-reads its own list on the existing `agent_skills_changed` tick.

## Error Handling

| Case | Answer | What the tab shows |
|---|---|---|
| Agent stopped, copy kept | 200 + `last_known.reason: "stopped"` | Warning banner, Run disabled ("Start the agent to run") |
| Agent stopped, no copy (or Redis down) | 503 "Agent is not running. Start the agent to view its skills." | "Start the agent to see its own skills." — never an empty grid |
| Running but unreachable, copy kept | 504 / 503 → 200 + `reason: "unreachable"` | "The agent isn't answering. Showing its skills as of …", Run disabled |
| Running but unreachable, no copy | 504 / 503 | "The agent isn't answering right now; its own skills show here when it does." |
| No container | 404 "Agent not found" (even with a copy) | Treated as `none` |
| Docker unreadable (a daemon fault) | 503 "Could not read the agent's state" → with a copy, 200 + `reason: "unreachable"` | As unreachable; never "agent gone" (#2196's class) |
| Agent answered non-200 | That status, "Agent returned error: …" — never masked by the copy (the public link: that status, "The agent could not list its skills") | `LoadFailed` with retry on first load; a failed refresh keeps the list |
| Body not JSON | 500 "Failed to fetch playbooks (JSONDecodeError — details in backend logs)" | `LoadFailed` |
| Listing over 256 KB | 200 live; not kept, older copy dropped | Stopped later: no list |
| Gate PUT/DELETE refused | 422 `invalid_skill_name` / `invalid_approver` / `invalid_deadline` / `approver_unavailable` / `unknown_role`; 409 `ephemeral_agent`; 403 `person_required` / `skill_management_not_permitted`; 404 | `InlineError` in that card's description slot |
| Name can't carry a gate | (client-side, `SKILL_NAME_RE`) | Toggle disabled, reason on hover |
| Run held | 202 `pending_approval` | Info toast, 8 s, no navigation |
| Run refused by the gate | Named refusal + `X-Trinity-Error-Code` | Error toast until dismissed |
| Run, other failure | e.g. 429 / 503 | `InlineError` on the card |
| Sync while one runs | 409 | Shared line: "A skill sync is already running for this agent. Try again in a moment." |
| Unassign fails | Server error | `InlineError` on the card |
| Assign dialog: the gate map can't be re-read at Save | `GET /skill-gates` fails | Save asks for any removal: "Which skills need approval couldn't be read, so any approval requirement on them will go too." |
| Assign dialog: the save fails after a bulk verb | PUT error | The error line in the dialog; the draft is kept, Save stays enabled |
| Assign dialog: the library lists a name the PUT refuses | (client-side, `SKILL_NAME_RE`) | Select all skips it and its title says so; a manual tick gets the named 422 `invalid_skill_name` |
| Hook probe, no answer | `hook: "unknown"` | Nothing (not "not ok") |
| Self-approved read fails | Flags false (logged) | No marker |
| `record_self_approval` write failed | No record | No marker. Named gap: the in-container hook refuses the skill inside that run anyway |

## Security Considerations

1. **Last-known list**: served only on `?last_known=true` under the live route's own gate (`AuthorizedAgentByName`). It is display-only and never drives Run. The key is backend-only (agents are not on the platform network, #589), size-capped, and cleared on every lifecycle event that frees the name.
2. **Public link**: `public_view` is an allow-list for the top-level keys and the per-skill fields, so anything new stays off the unauthenticated route by default; an anonymous visitor reads only fixed sentences, never the agent's own error body.
3. **Gate map**: `approvers` carries booleans only; the gate line names a kind. `viewer_fills` reuses the enforce path's functions: false for an agent, connector or system principal; a person's user-scoped MCP key is that person.
4. **Probe**: honoured only for a person who may manage the agent's skills; one `/health` read, no breaker side effects, so it is not a read amplifier.
5. **Self-approved flags**: the viewer comparison happens on the server; no email is added to any payload (pinned by the response-key tests).
6. **Agent-reported `source` / `dir` / `approval`**: agent-controlled and informational; the platform gate map stays the authority.

## Testing

### Prerequisites

- Services running; a skills library with at least one skill.
- A base image built from this branch and the test agent recreated, for `source` / `dir` / `approval` and the `/health → skill_gate_hook` field (`./scripts/deploy/build-base-image.sh`). Save the running image under a second tag first: a build from an older local `dev` downgrades the agents.
- The owner account has an email (`primary` resolves to it; the default admin often has none); a second account with shared access to the agent.

### Test Steps

1. **Action**: As the owner, open a running agent's Skills tab.
   **Expected**: Own lists the agent's `.claude/skills/` skills ("From .claude/skills, …"), Shared lists the assignments, and each name appears once (a #2914 conflict appears in both, its Shared card's Run disabled).
   **Verify**: `GET …/playbooks?last_known=true` → 200 without `last_known`; Redis `EXISTS agent:skills_list:<agent>` → 1.
2. **Action**: Click **Run** on an ungated skill.
   **Expected**: The Tasks tab opens with the run highlighted.
   **Verify**: The POST body is `{message: "/<name>", async_mode: true}`.
3. **Action**: Click **Edit & Run**.
   **Expected**: The Tasks input reads `/<name> `.
4. **Action**: Turn **Requires approval** on.
   **Expected**: `PUT …/skill-gates/<name>` `{approver: "primary"}`; the gate line reads "Needs approval: you approve this". For an owner with no email: "…: nobody fills it yet", and the kind is listed as "(nobody yet)".
5. **Action**: As the shared user, open the same tab and Run the gated skill.
   **Expected**: The gate line reads "Needs approval from the primary contact", with no approval row and no Assign / Manage sets / Sync / Unassign; Run shows an info toast with the server's notice and stays on the tab.
   **Verify**: A card in Needs Response.
6. **Action**: As the owner, Run the gated skill.
   **Expected**: It runs. Its Tasks row shows the "ran without approval" badge ("…you are the approver." on hover), and the execution page says so in the origin card. The shared user sees "…its approver started it."
7. **Action**: As the owner, send `/<gated-skill> …` in the Workspace.
   **Expected**: The marker line sits under the agent's reply, both as it lands and after a reload.
8. **Action**: Stop the agent.
   **Expected**: Own shows the last-known list with the stopped banner; every Run is disabled.
   **Verify**: `…/playbooks?last_known=true` → 200 with `last_known.reason: "stopped"`; without the param → 503.
9. **Action**: Delete the stopped agent.
   **Expected**: A new agent with the same name never shows the predecessor's list.
   **Verify**: `EXISTS agent:skills_list:<agent>` → 0.
10. **Action**: Set a gate on an agent whose image predates ent#752's hook.
    **Expected**: The owner sees "This agent's image predates the in-agent gate check; …"; the shared user sees no line.
11. **Action**: Remove a gated skill's directory from the agent, then reload.
    **Expected**: A dashed "Not in this agent's skills list: gate kept" card with **Clear gate**.
12. **Action**: Open `/agents/<name>?tab=playbooks`.
    **Expected**: The Skills tab.
13. **Action**: Type in the filter box.
    **Expected**: Both sections narrow by name or description.

### Edge Cases

Covered by unit tests:
- a live empty list replaces the copy;
- a non-listing 200 is never kept;
- Redis down on either path;
- an oversized listing drops the older copy;
- no container answers 404 even with a copy;
- an agent error is never masked;
- an old image (dir from `path`);
- a gate keyed on the dir rather than the frontmatter name;
- a name `SKILL_NAME_RE` rejects;
- an agent switch mid-load and mid-write;
- an agent, connector or system key never "fills" a kind and reads no self-approved flag (a person's user-scoped key reads as that person);
- a record for another agent's run does not leak across.

### Test Files

| File | What it covers |
|---|---|
| `tests/unit/test_ent754_skills_list_cache.py` | The real `/playbooks` route with only the container, the agent's answer and Redis faked: live writes, empty replaces, no overwrite on failure or a non-listing, `last_known` stopped / unreachable / no copy / no param, an agent error not masked, 404 with a copy, Redis down on both paths, a malformed copy, the 256 KB cap, the keyspace registered and cleared by `clear_agent_runtime_state` and on create but not on stop, the public link's field strip and 503, the connector read; a container removed mid-read is 404 without Docker's text (public: 503); a connection dropped mid-answer is unreachable; the connector keeps "Agent error: …" and refuses a non-listing; the library listing names `approval` |
| `tests/unit/test_ent754_gate_map_viewer_and_hook.py` | The real `list_agent_skill_gates`: `approvers` per kind (OSS `primary`; both kinds with a provider), casefolded `viewer_fills`, another viewer / non-owner admin / emailless owner / agent key, agreement with `enforce`, no person data; `probe` ignored without manage rights, honoured for owner and admin, one `/health` with a short timeout, each state, `predates`, `unknown`; a system key and an agent key holding `skills.manage` pass the manage check but never get the probe; an unexpected probe failure is `unknown` and logged |
| `tests/unit/test_ent754_execution_self_approved.py` | A record written through the real `record_self_approval`, read through the real list and detail routes: only that run is marked, "you" only for the approver, a machine key reads neither flag, no email in the payload, no cross-agent leak; a run someone else approved is not marked; a large page is read in statements under every bind limit |
| `tests/unit/test_ent754_workspace_self_approved.py` | The real Workspace history read: only the self-approved reply is marked, the reply poll carries it, the route model keeps both fields and adds no email; through the route, a machine viewer (`is_person` false) reads neither flag; the synchronous fallback answers both flags (`test_2580_reply_message_id.py`) |
| `tests/unit/test_ent754_agent_server_skillinfo.py` | The agent server loaded standalone: `source` follows the marker, `dir` reported, the unreadable-file fallback, `approval` closed set with `trinity:` precedence, a bad value keeps the rest, behavioural parity with `skill_packaging.extract_contract`, vendored constants equal; the agent's folder scanned and named once (and two different folders kept) |
| `src/frontend/tests/unit/skillFilter.spec.js` | The shared filter rule: what a query matches, the source and category options (spellings folded), how the three narrow a list (ent#660) |
| `src/frontend/e2e/skills-bounded-lists.spec.js` | `@smoke`, hermetic, Chromium: the page follows the window, not the skill count, on the Library and the tab at four windows, Shared's heading docks with a 0 px gap, and the Assign skills dialog's filter input never moves while the list narrows (1440 and 375). The one tier that can see these: Firefox and jsdom both pass a page that grew to 9,976 px |
| `src/frontend/tests/unit/skillsBoundedChain.mount.spec.js` | The pages' half of the bounded chain: every link from the root to the panel on AgentDetail and Library, and that other tabs keep their page (trinity#3448). Geometry is an eyeball: jsdom cannot measure it |
| `src/frontend/tests/unit/skillCards.spec.js` | The pure rules: exactly one section (conflict in both), Run, gate-line variants, controls by role / ghost / system, Shared badges and the note line, mode chip and labels |
| `src/frontend/tests/unit/skillsStoreAgentSwitch.spec.js` | The skills store across an agent switch: a load (and a failed one), a sync, a save and a set write that answer after the switch are dropped, and a save's follow-up read never re-reads the next agent |
| `src/frontend/tests/unit/skillGatesStore.spec.js` | Load then background probe, no probe unless asked, a failed read, a failed probe is no answer, a stale answer dropped, writes send the kind and re-read, a refused write named on its skill, an agent left mid-write |
| `src/frontend/tests/unit/skillsTab.mount.spec.js` | The tab mounted (only `@/api` mocked): sections and roles, the stopped agent (list and none), Run in async mode and each answer, Edit & Run, the approval toggle and picker, "you approve this", kept gates, the hook warning and no probe for a viewer, the filter; an agent switch carries nothing over; nothing drawn from an unanswered read and every failure named; writes go to the gate the card shows, with a current default; Unassign confirms in the future tense; dialogs open on the safe action; hook states in words; the Own count includes kept gates; the not-synced line; one folder named once; the approver picker is the small field select |
| `src/frontend/tests/unit/tasksPanelRunRefresh.spec.js` | The Tasks panel mounted: a run that opened running settles without a Refresh and the re-reads stop; which statuses are re-read; no stacked reads; the highlighted row opened once; a typed task never listed twice; a slow read for the agent the page left dropped; a settled row shows its result |
| `src/frontend/tests/unit/baseSelectSize.spec.js` | BaseSelect `size="sm"` mounted: the sm field recipe and chevron, `md` the default and unchanged, `ghost` takes no size, the shared field recipe byte-identical |
| `src/frontend/tests/unit/executionGateMarker.mount.spec.js` | The marker itself, and wired into the Tasks row and the execution page's origin card |
| `src/frontend/tests/unit/portalSelfApprovedTurn.spec.js` | `assistantRow` / `replyFields` carry the flags; the conversation marks only the self-approved reply; `turnGateFlags` reads either spelling (streaming row or the synchronous body) |
| `src/frontend/tests/unit/skillGateSenders.spec.js` | Ported: the SkillsTab Run among the UI senders of a 202 / refusal (trinity#3274) |
| `src/frontend/tests/unit/skillSets.spec.js`, `skillDeprecation.spec.js` | Ported to `SkillsTab` / the dialogs: sets, chips and Manage sets; deprecated badge, superseded line, the conflict's way out in the details dialog |
| `src/frontend/tests/unit/skillAssignDraftSurvivesSync.spec.js` | Ported from `skillsPanelDraftSurvivesSync`: the picker draft survives a sync (`SkillAssignModal`) |
| `src/frontend/tests/unit/skillAssignDraft.spec.js` | trinity-enterprise#539, the pure rules: what each bulk button adds or removes over every row type (plain, deprecated, a set's row, a refused name, an unlisted assignment); every disabled reason and its precedence; the counted titles, and the refused-name clause; what a save removes (set-held kept, unless the sets are untrusted); which saves confirm (gated, case-insensitive; never set-held or `conflict`, with the map read or not; any other removal with the map unread); the confirm's words |
| `src/frontend/tests/unit/skillAssignSelectAll.spec.js` | trinity-enterprise#539, mounted through the real Teleport (a stubbed one re-creates the dialog's nodes on every patch, which made focus tests pass for the wrong reason): no write on a bulk click; the PUT body after each verb (the unlisted assignment kept, the set's row never sent); Reset after each verb; each disabled reason on the button; the dialog opens on Select all, never Deselect all; focus re-homed after a bulk click, a manual tick, Reset, Save and Confirm; the confirm names the skill, opens on Cancel and sends nothing until confirmed; the gate map re-read at save time (not for a save that only adds), a failed re-read, an unresolved set, a double click and a dialog closed mid-read; a failed save keeps the draft. 27 mutants, all killed |
| `src/frontend/tests/unit/agentDetailTabSuperset.spec.js` | `playbooks` is an alias to `skills`; `skills` is offered to a non-owner |
| `src/frontend/tests/unit/agentDetailGateNotice.spec.js` | `<SkillsTab>` receives the page's toast host (`:notify`) |
| `tests/unit/test_1560_agent_redis_key_parity.py` | Existing: every `agent:` key literal is registered (`agent:skills_list:` in `CLEARED_KEYSPACES`) |
| `tests/unit/test_2850_skill_allowed_tools_forms.py` | Existing: the scanner's per-field normalization against `tmp_path` fixtures (string vs list `allowed-tools`, one bad field keeps the rest, bracket hints, YAML 1.1 scalars, warn-once) |

```bash
# backend unit tests (repo root, backend venv)
pytest tests/unit/test_ent754_*.py tests/unit/test_1560_agent_redis_key_parity.py tests/unit/test_2850_skill_allowed_tools_forms.py -q
# frontend
cd src/frontend && npx vitest run tests/unit/skillCards.spec.js tests/unit/skillGatesStore.spec.js \
  tests/unit/skillsTab.mount.spec.js tests/unit/executionGateMarker.mount.spec.js tests/unit/portalSelfApprovedTurn.spec.js \
  tests/unit/tasksPanelRunRefresh.spec.js tests/unit/baseSelectSize.spec.js \
  tests/unit/skillAssignDraft.spec.js tests/unit/skillAssignSelectAll.spec.js
```

### Status

Implemented (2026-10-08).

Known limits:
- the Overview tab's "N skills" button counts library assignments only;
- a renamed agent that is stopped shows no own skills until it starts: rename clears the last-known copy under both names rather than moving it (PR review, deferred);
- Shared cards show no file count or size, which the old rows did; both stay in the Assign dialog (PR review, kept);
- in the Assign dialog, the checkboxes stay editable while a save is in flight (only the bulk buttons wait), and a successful save resets the draft, so a tick made meanwhile is lost (trinity-enterprise#539, stated limit);
- Save's confirm says the approval requirement goes with the skill, as the card's Unassign confirm does; on a stopped or busy agent the package removal defers, and a requirement set by hand then stays until someone clears it (security.md §26.13; stated limit, worded as the card's);
- the library lists every directory with a SKILL.md, including names the PUT refuses: Select all skips them, a manual tick still gets the named 422 (stated limit; the listing is shared with the Library page and sets);
- a disabled bulk button's reason is its hover title only, like Sync now's.

## Related Flows

- **Upstream**: [skill-gate.md](skill-gate.md) — the gate map (§6), enforcement, the in-container hook (§5), the self-approved record; [skill-assignment.md](skill-assignment.md) — the assignment writes behind the Shared section; [skill-injection.md](skill-injection.md) — delivery, Sync, `agent_skills_changed`.
- **Downstream**: [tasks-tab.md](tasks-tab.md) — where Run lands, and the marker on the row; [execution-detail-page.md](execution-detail-page.md) — the marker in the origin card.
- **Same proxy**: [playbook-autocomplete.md](playbook-autocomplete.md) (chat `/` menu), [public-agent-links.md](public-agent-links.md) (`GET /api/public/playbooks/{token}`), [mcp-connector.md](mcp-connector.md) (`fetch_live_playbooks`).
- **Retired**: [playbooks-tab.md](playbooks-tab.md) — the Playbooks tab, now this tab's Own section.
- **Elsewhere**: [library-page.md](library-page.md) — the fleet browse that links here; [workspace-composer-typeahead.md](workspace-composer-typeahead.md) — the Workspace `/` menu.

## Revision History

| Date | Changes |
|------|---------|
| 2026-10-08 | Created for trinity-enterprise#754: the Playbooks tab and the library-only Skills tab merged into one Skills tab — the cards, Run (`async_mode`), Requires approval, the last-known list (`services/agent_skills_listing.py`, `?last_known=true`), `approvers` / `?probe=true` on the gate map, the self-approved marker (Tasks, execution page, Workspace), agent-server `source` / `dir` / `approval`, and "skills" in UI copy. Absorbs `playbooks-tab.md`. |
| 2026-10-08 | Review round (ent#754): agent-switch guards in the tab and the skills store; sections wait for the reads they depend on and name each failure; gate writes keyed on the gate the card shows; a live default approver; Unassign confirms; dialogs focus the safe action; hook states in words. Backend: a container removed mid-read is a plain 404 (no Docker text, public link included); transport errors are unreachable; the connector keeps its wording; the self-approved read is chunked; a machine Workspace viewer is never "you"; the synchronous Workspace reply carries both flags; `GET /skills/library` names `approval`. |
| 2026-10-08 | Eyeball round (ent#754): a Run's Tasks row settles without a Refresh (the poll re-reads while a row is in flight; the highlighted row opens once); the Own meta line names each folder once (store, and the agent server scans its folder once); the Unassign confirm speaks in the future tense; the approver picker is `BaseSelect size="sm"`, so it fits the 40px row; the Own count includes kept gates; the not-synced line says statuses appear after a sync. |
| 2026-10-09 | PR review (#3412): an unsaved Assign draft no longer carries to the next agent; the Tasks poll stops while the page is away; the public link answers fixed sentences and keeps to its listing keys; a Docker daemon fault serves the kept copy (tri-state lookup); the probe is capped at 3 s overall; a switch reads the next agent once; the text links take the focus ring; "people only" includes a person's user-scoped key; line citations re-pointed. |
| 2026-10-22 | trinity-enterprise#539: Select all / Deselect all in the Assign dialog (rules in `utils/skillAssignDraft.js`; listed rows only, set rows and unlisted assignments untouched, deprecated skills never ticked in bulk), the confirm before a save drops an approval requirement, and focus kept in the dialog after a bulk verb or Reset. |
| 2026-11-02 | trinity-enterprise#660 + trinity#3448: Own and Shared scroll in one `BoundedRegion` that fills the window, with a stated total in the header. Shared's heading docks to the box from 640 px up. The tab's filter rule moved to `utils/skillFilter.js`, shared with the Assign skills dialog and the Library. |
| 2026-11-04 | trinity-enterprise#736 + #3136: the shared line and the Assign dialog gain a missing-dependency clause (`notice.dependencies`, `dependencyText`) before the deprecation one; Manage sets badges deprecated members and names them, plus missing binaries, on a set assign. |
