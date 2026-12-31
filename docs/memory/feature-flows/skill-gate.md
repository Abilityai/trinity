# Feature: Skill Gate — approval before the executor sees the request (trinity-enterprise#751)

## Overview

A person marks a skill on an agent "requires approval by role X". When a request dispatched to that agent invokes the skill, the platform raises the approval **before** the agent sees the request. **Approve** runs it once, exactly as written; reject, expiry or cancel runs nothing. The requester is answered at once and told the outcome later.

The per-agent gate map is trinity-enterprise#753 (§6 below): one row per agent and skill, set over REST or MCP — by a person, or by an orchestrator agent holding `skills.manage` — or by the library's `approval: recommended` default on assignment. `skill_gate_service.list_skill_gates` reads it.

The dispatch-time check reads what a requester typed. A request that names a skill only in prose ("please pay the invoice") reaches the executor, and the agent's own `Skill` call would load the skill. On Claude Code agents, an **in-container hook** (trinity-enterprise#752, §5 below) asks the platform before the skill loads into a run: it is refused unless that run was approved for it, or self-approved by its approver.

Requirement: `requirements/security.md` §26.13 (OPS-001-GATE).

## User Story

As the owner of a finance agent, I want "pay an invoice" to run only after the person responsible approves that exact request, whoever asked (another agent, a schedule, a channel user), so that a business action never runs on an agent's judgment alone.

## Entry Points

- **`/chat`**: `routers/chat.py::chat_with_agent` → `dispatch_admission_service.admit_chat_request` (`src/backend/services/dispatch_admission_service.py:319`). Reached from the UI chat, MCP `chat_with_agent`, and connector `run_playbook` / `ask`.
- **`/task`**: `routers/chat.py::execute_parallel_task` → `chat_execution_service.dispatch_parallel_task` (`src/backend/services/chat_execution_service.py:2125`). Covers parallel tasks, self-tasks and pull-routed tasks.
- **The Workspace (the agent page's main chat)**: `client_portal/router.py::portal_chat` and `portal_chat_stream` → `client_portal/service.py::portal_chat`. The route passes `PortalPrincipal.self_approves` through as `gate_is_person` (and `PortalPrincipal.credential` as `gate_credential`, #3404).
- **Every other producer**: the backstop at step 1b of `TaskExecutionService.execute_task` (`src/backend/services/task_execution_service.py:1887`). This covers the scheduler, loops, fan-out, channels, rooms, sessions, A2A, public links, paid calls, operator resumes, validation and voice post-processing.
- **Voice tool**: `gemini_voice._execute_tool` runs the gate itself and refuses a gated skill instead of raising an approval (a voice session has nowhere to wait for one). It then dispatches through the task service with `gate_checked=True`, so the backstop does not run the gate a second time (trinity-enterprise#1392).
- **Setting the map (trinity-enterprise#753)**: `GET/PUT/DELETE /api/agents/{agent_name}/skill-gates[/{skill_name}]` (`src/backend/routers/skill_gate.py` `agent_router`) → `services/skill_gate_map_service.py`; MCP `list_skill_gates` / `set_skill_gate` / `clear_skill_gate` (`src/mcp-server/src/tools/skills.ts`). The UI lane is the agent's Skills tab (trinity-enterprise#754): the Requires approval toggle and approver-kind picker on each card, for the owner or an admin — [skills-tab.md](skills-tab.md).
- **Inside the agent (trinity-enterprise#752)**: Claude Code's PreToolUse hook `docker/base-image/hooks/skill-gate.py` → `POST /api/skill-gate/check` (`src/backend/routers/skill_gate.py`) → `skill_gate_service.check_invocation`, on every `Skill` call and every `Agent`/`Task` call whose subagent preloads skills.

## Frontend Layer

### Components

- **Operations → Needs Response** (`components/operator/QueueCard.vue`) and the **Workspace Inbox** render the approval as an ordinary ask. The question names who asked and previews the request, and the request itself is drawn by the approval card (§7, trinity-enterprise#755). Who asked is `Requester.display()`: a person by email, or — an account with none, such as the built-in admin — by username (trinity#3527), never "A caller". A **person's** request that carries the Chat tab's or `/m`'s history leads with the message typed that turn (`requested_message` → `split_chat_history`; the FIRST marker splits, so an ambiguous split shows more as the request, never less). Only a person's request is split: the platform's chat surfaces build that prefix, and any other requester — agent, connector, channel, public — could type it to choose what the card leads with, so theirs is shown whole (PR #3648 review). With the split, the question says it was sent with earlier messages as context, and the card shows that message as **Request** (`card_view.request`) above the **Full input**, which is what Approve runs and which is never folded while a Request row is shown. In the Workspace a gate's Approve / Reject sends in one click, with any note typed first (`decidedByOptions` → `oneClick` in `PortalAsks.vue`); every other approval keeps pick → note → Send (#2375). Answered, the card reads "You approved" / "You rejected" plus the note, and the Inbox row "Approved · you" / "Rejected · you" ([workspace-inbox.md](workspace-inbox.md), trinity#3524).
- **A refused decision:** a 403 `not_addressee` (the approval was addressed to someone else) is shown on that card as an `InlineError` beside the controls (`components/operator/QueueCard.vue:134`, `data-testid="queue-not-addressee-notice"`) and stays until dismissed. `/m` does the same (`views/MobileAdmin.vue:1294`).
- **The Workspace thread:** a held turn is answered with the notice as a normal assistant reply, never a Failed turn. An approved run's result arrives later in the same thread ("**Finished**" plus the result).
- **The other run senders (trinity#3274)** read the 202 through `utils/skillGate.js` (`pendingApprovalMessage`, `isGateRefusal`), show the server's own `message`, and poll nothing:
  - **Chat tab** (`ChatPanel.vue`) and **`/m` chat** (`MobileAdmin.vue`): the notice is a platform line (`chat/ChatSystemLine.vue`, the Workspace's centred muted line; `/m` reuses its `.empty-state` tone). The held message and its notice stay on screen but are flagged `held` and left out of the history the next turn sends, which would otherwise ask for the approval again on every later turn. Both are saved to the chat session (trinity#3526, `chat_persistence_service.persist_held_request`: `chat_messages.source = gate:<request_id>`, role `user` and `system`, written once per request, for a person principal only — an agent key resolves to its owner's id), and the 202 names that session as `chat_session_id`, which the sender adopts. Loading a session maps those rows back to `held` (`utils/skillGate.js::storedChatMessage`); the session read returns each with `gate: {request_id, state, text}` (`session_messages_view` → `skill_gate_service.request_status`), and the notice line shows `text` once the request is decided. For a run that ended (`succeeded | failed`) `text` is the Inbox completion notice word for word: `request_status` and `report_completion_on_terminal` both build it through `_completion_parts`, with the status from `state_detail` and the run's reply or error quoted from the execution row (trinity#3654); a row that is gone, or no longer shows that status, gives the status line with no quote. The decision is read when the conversation is loaded; nothing is pushed to an open tab. `routers/voice.py::_build_context_summary` and the pull-pilot `GET /chat/history` leave `gate:` rows out; the public link's past-session view (`routers/public.py`, `ChatHistoryDropdown.vue`) reads them the same way as the Chat tab;
  - **Public link** (`PublicChat.vue`): its async turn is held in the background, so it never sees a 202. The poll now stops at a `skipped` row. The status route returns that row's text and `gate` (`routers/public.py::_gate_state`, only for a row the link's own chat started): `held` (a gate record names the row) shows as the grey line, and `refused` shows in the red error box;
  - **Tasks tab** (`TasksPanel.vue`): the local row stays, as `pending_approval` with the notice expanded; a refused request stays as `failed` with its reason. Neither creates a server row;
  - **Skills tab** Run (trinity-enterprise#754 merged the Playbooks tab into it; Run sends `async_mode: true`) and **Dashboard** Update: an `info` toast on the agent page (`AgentDetail.vue` passes `notify`; the toast gained a `status-info` arm, so an info toast no longer renders red, and it carries `role="status"`, or `"alert"` for an error). A gate refusal there is an error toast, which stays until dismissed. Run no longer navigates to a run that does not exist;
  - a refusal everywhere reads its named message (`apiErrorMessage`), never the `detail` object.

### State Management

`stores/operatorQueue.js:68`: `notAddresseeItemId` names the card whose answer was refused. It is kept out of `error`, because every poll clears `error`.

### API Calls

- `POST /api/operator-queue/{id}/respond`: the decision, which may be refused with 403 `not_addressee`.
- Chat and task callers receive `202 {status: "pending_approval", …, outcome_delivery, message}`; the UI senders render the `message` (above).
- `GET /api/public/executions/{token}/{id}/status` returns `error` and `gate` (`held` / `refused`) for a `skipped` row the public link started.

## Backend Layer

### 1. The check — `enforce` (`src/backend/services/skill_gate_service.py:150`)

```
request → entry point
  ├─ triggered_by == "skill_gate"? ── yes → ungated (the gate's own notice)
  ├─ list_skill_gates(agent)       ── error → 503 gate_unavailable          (read_gates :281)
  ├─ find_gated_invocations(request_text, gates)      (utils/skill_invocation.py)
  │  + find_gated_invocations(context_text, gates)   scanned apart, never joined (#3274)
  │      none → ungated → dispatch as today
  ├─ approvers = role_addressing.resolve(agent, role)   none → 422 role_unassigned
  │      role:<id> (trinity-enterprise#848) → resolve_role_id: the assignments provider only,
  │      no owner fallback; no provider / nobody → 422 role_unassigned naming the role's label
  │      (the sentence depends on who asks: `_unassigned_message`, see the refusals table)
  │      kept only if they can open the agent (`_can_open`, trinity-enterprise#881): a platform
  │      account → can_user_access_agent (owner, shared, admin); an email with no account → shared
  │      with it. A deactivated account opens nothing; the client block stops an email with no
  │      account and a Workspace-only account, never an operator or admin (#4599).
  │      Named people but none can open it → 422 approver_cannot_open_agent (names the
  │      role, says what to check); nobody reachable because the platform could not check
  │      → 503 gate_unavailable (#4599: clears by itself, so it is not a standing refusal);
  │      some can → the ask goes to those only.
  │      `primary` with nobody seated (trinity-enterprise#1630): the owner, else the seated
  │      approvers, stand in — never for their own request (`Requester.asker`) — and the ask
  │      is stamped `owner` / `approver`; seats that cannot be read → 503 gate_unavailable
  ├─ proven person ∈ approvers?  ── yes → self-approved → dispatch (+ audit, :641)
  ├─ refuse_only (voice)?         ── yes → 403 approval_not_available_here
  ├─ sanitised text > 6000 JSON bytes?  ── yes → 422 request_too_long
  ├─ request_id = gate- + sha256(agent, requester, occurrence)
  │      existing record → still waiting: replay (202) · decided: 409 request_<state>
  ├─ no occurrence key + proven person: a pending record with the same requester,
  │      card text, skills and frozen dispatch → replay it (202), ahead of the caps (trinity#3526)
  ├─ caps (:313): rate 10/min/requester, 10 pending/requester/agent, 50/agent → 429
  ├─ fingerprints (:521; docker exec as root, python3 -I -S) → 409 unreadable/missing/ambiguous
  ├─ create skill_gate_requests row (pending)  ← BEFORE the ask   (db/skill_gate_requests.py:85)
  ├─ ask_service.raise_ask(raised_by="gate", approval, Approve/Reject, to=role)   (_ask_body :362)
  │      gate-only addressees=approvers + to_role_override=role (ent#848, kinds too): the ask
  │      goes to the list self-approval was decided with — the provider is read once, not twice
  │      the card carries the WHOLE request (what Approve runs) + a 500-char preview
  │      raise failed → record refused, 503 approval_unavailable (no pending record left)
  └─ raise SkillApprovalRequired → 202 {status: pending_approval, request_id, approver_label, …}
```

The 202's notice sentence stays role-free (#3274: the requester is told it waits, not who decides); `approver_label` ("Finance", or the kind) rides the body beside it. An agent still cannot address `role:<id>` in its own `ask_operator` (`invalid_to`): `addressees` / `to_role_override` raise `ValueError` for any raise that is not the gate's.

**What is read.** The gate reads everything a requester put in front of the executor, and nothing the platform composed around it. Producers that compose a message pass `request_text` explicitly:

| Producer | What the gate reads |
|---|---|
| Channels | the sender's text, after the quote line in a Telegram group (`[Replying to …: "…"]`, the line the agent reads — #3274) |
| Workspace | the quoted reply + what the client typed |
| Public links | the visitor's message |
| Rooms | the participants' new messages, plus the ask answer. The card, the size check and the approved run read only the posts that themselves invoke a gated skill and every post of the requester's in the slice, each post sanitised by itself before it is labelled (a redaction never reaches into the next post or its sender label), each post's first line prefixed with its sender and every further line of a post prefixed with `  | ` (`_format_card`), plus the ask answer on a line starting `(ask reply): `, its further lines prefixed the same way, so a newline inside a post or the answer cannot start a line that reads as a sender's. Other participants' ungated posts stay off the card. The requester's ungated posts are context: when the card is over 6,000 bytes, the oldest of them leave it first until it fits, so an old long post to another agent never makes a short gated ask too long; gated posts and the requester's latest post always stay. A gated name only in the ask answer gets the same card: the answer and the requester's posts. A card text that misses a name the per-post sanitised scan matched is refused `room_card_incomplete` (a standing refusal: the gated posts are held) and no card is raised; a name the credential sanitizer redacts is carded redacted. A room wake whose own map read failed sends no card text and is refused `gate_unavailable`. A gated name only in the context text (the waker's email) names no post, so the room sends no card text and the normal card path cards it with the context lines. `GatedSkillRequest.vue` draws each input line as its own block with a 4ch hanging indent, so a wrapped segment never starts at the left edge and sits right of the `  | ` marker (trinity#4505) |
| Operator resumes | the chosen answer + the free text |
| Operator endings | the reason |
| Validation | the operator's custom prompt |
| `/task` | `message` + `user_message` + `system_prompt` (all caller-supplied; an identical part is read once) |
| Schedules | the schedule's message (its name is context, below) |
| Fan-out | each subtask's message + the batch's `system_prompt` |
| Loops | no `request_text`, so the rendered iteration is read (what an approval would run) |

**Beside the request (trinity#3274).** The executor's system prompt also carries free text the requester sets: the schedule's name, the MCP key's name and the requester's email (`platform_prompt_service`'s schedule and Triggered-by lines). `requester_context_text` passes each to `enforce` as `context_text`, as given **and** as the prompt renders it, since the renderer collapses `---` and cuts at 80 characters with `…`, which can make a name appear. It is scanned on its own and never joined to the request, which could spell a name neither part holds. When a skill was named only there, the card adds "Also sent to <agent> with this request:" and the labelled lines, counted toward the 6,000-byte bound. It is never stored as the request or replayed. A parity test classifies every `ExecutionContext` string field as scanned or platform-controlled. The schedule-name part is defence in depth today: the scheduler does not send `schedule_name` to `/api/internal/execute-task` (never wired since #171, trinity#3341), so a scheduled run carries no schedule context and the name never reaches the executor. The key name and the email are live.

**The matcher** (`utils/skill_invocation.py`): a `/` preceded by anything but a letter, a dot or another slash starts an invocation, so `-/x`, `_/x_` and `1/x` match while `docs/x`, `https://host/x` and `//x` stay paths. A path whose last segment follows a digit (`api/v1/x`) now matches too. After the name, a trailing `.`, `_` or `-` ends it. A run of `_`/`-` into a letter or digit, or a dot directly before one, makes it another skill: `/x.v2`, `/x_v2` and `/x--v2` are other skills, while `/x...y` and `/x._y` still invoke `x`. Every change since #751 only widens what matches, and a property test against the #751 matcher holds it. The before-slash rule matches a run of invisibles only from its start, so a long run costs linear time. Unicode's Default_Ignorable code points are matched both removed (a run right before a slash reads as a space) and replaced by a space, and the two results are unioned. So stripping one can never join a letter to the slash, and none hides an invocation inside a name or at its end.

On `/task`, `message` is caller-supplied and may carry history, so an invocation quoted there is held: the gate cannot tell a quote from a request. Where the platform composes the history itself (the Workspace, channels, rooms, public links, a Telegram group's history block), only the new words are read. Sender labels and a group title are not read either: scanning that history would re-hold every later turn of the thread. Instead, **a turn the gate stopped never reaches a later prompt** (trinity#3402) — the held request and its notice, or a refused request, whatever was decided since. An approved request runs as its own execution, and its result arrives as its own row. The Chat tab's twin is #3526 (above).

- **Workspace.** The client's message and the notice carry `enterprise_portal_messages.gate_hold` (the request id, or `refused:<code>`). `client_portal/db.py::get_portal_thread_window` / `get_portal_messages` leave marked rows out by default (`_not_held`, the one definition): the cold history, the voice model's opening summary (`voice.build_portal_context_summary`), and the resumed turn's voice-delta cursor, since a held notice is not a reply the live session wrote. The client's thread, the reply poll, the retry dedupe, the role card and the ask card pass `include_held=True`. A retry that reuses a refused turn's row clears its mark. Rows held before the column existed were marked once by the `held_gate_turns` migration, from the gate record naming their turn.
- **Public links and Telegram groups.** `public_chat_messages.gate_hold`. A visitor's or channel sender's message that invokes a gated skill is marked `named` as it is stored: those senders never self-approve, so it will not run as itself, and a turn built while this one is still inside the gate's check cannot replay it (`skill_gate_service.gate_hold_on_write`; an unreadable gate map leaves it unmarked, and the verdict marks a turn the gate then holds or refuses). The verdict overwrites `named` with the request id or `refused:<code>`, and also marks a turn the reply quote got held. Untagged group chatter is never dispatched, so the gate never sees it: chatter that invokes a gated skill is marked `named` the same way. `get_recent_public_chat_messages` leaves marked rows out by default — the public link's `Previous conversation`, the group's history block, the MEM-001 summary — and the visitor's own history passes `include_held=True`. A channel DM is stored only after a run, so a held one never reaches the store.
- **Rooms.** `room_gate_holds` records, per agent, each post a hold was raised for and the notice line, and the same for a refusal the request would get again (`skill_gate_service.STANDING_REFUSALS`: mixed approvers, too long, an approver role nobody fills or who cannot open the agent, an unreadable skill, a room card that misses a scanned name). Every wake of that agent leaves those rows out of what it is shown and of what the gate scans, from one list. MCP `read_room` by that agent leaves them out too; people see everything. The read cursor keeps its rule (it moves on a reply), so an ordinary post that landed beside the held one is delivered on the next wake. A refusal that clears by itself (an unreadable map, a reach that could not be checked (#4599), a rate or queue cap, an agent that is down) records nothing, and the post is delivered again. This ends the re-hold loop: a held wake left the cursor where it was, so every later wake asked again for the same post, up to the cap, and then refused it every time. The room passes its card text as `gate_replay` (trinity#4505), so another participant's long post or the agent's own reply never reaches the 6,000-byte check. The card is built from each post sanitised by itself and is not sanitised again, so Approve runs what the approver read. Beside it, `gate_replay` carries the scanned parts (`REQUEST_PARTS`: each shown post and the ask answer); the backstop passes them to `enforce` as `request_parts` and never stores them. `room_card_misses` requires, for each part that names a gated skill, the names that part still holds once sanitised by itself; sanitising the parts' join let `Bearer\s+…` reach across the line into the next part and spell a name no part holds. If the card misses a required name (the map changed between the two reads), `enforce` raises no card and refuses `room_card_incomplete`, a standing refusal, so the room holds the gated posts and the mismatch costs one wake. A name the sanitizer redacts (`MY_TOKEN=/pay-invoice`) is carded redacted, Approve runs the redacted text, and the post is held. The scanned text has no sender labels, so a post's newline could forge a sender line on it: no card is ever raised from it. If the room sent no card text while a post names a gated skill (its own map read failed), `enforce` refuses `gate_unavailable`, which is transient: the post is delivered again and the next wake builds a labelled card. This check is room-only, since `/task` scans `user_message`, which its executor never receives. A too-long refusal whose gated post is someone else's names that author and says to ask again (the post is held); when the others' posts fit by themselves, the requester's own post is the cause and the notice says to shorten it. A room requester reads "A room conversation" on the card; it stays `KIND_CHANNEL`, and its outcome comes back to the room (trinity#4549, Side Effects).

On Claude Code agents, the in-container hook (§5) refuses a gated skill an agent is talked into from prose. On Codex and Gemini that remains a stated limit.

**Who asked.**
- `/chat` and `/task` build the requester from the authenticated principal (`requester_from_principal`, `:570`).
- The backstop derives it from the call (`requester_for_dispatch`, `:596`), filling in whatever the call left off from the pre-created row (`_with_row_attribution`, `task_execution_service.py:1395`). The scheduler's `/api/internal/execute-task` sends neither the schedule id nor the person who pressed **Run now**, so the row is where they come from. As a result, each schedule is its own requester, named on the card as one bounded line, and **Run now** is asked by the person who pressed it.
- A Workspace turn is a person.

**Self-approval needs a proven person**, from one of two places:
- `is_person_principal` at the `/chat` and `/task` seams: a signed-in session or a user-scoped key, never an agent key, a system key, a connector, a portal delegate or the event loopback;
- the Workspace caller its route verified: `PortalPrincipal.self_approves` → `portal_chat(gate_is_person=…)` → `execute_task(gate_requester=…)`. For a portal session that is narrower than `is_person` (#3404): the token's `minted_by` claim must be `otp` (the person's own emailed code). A session a `portal_delegate` key minted (`minted_by=delegate`), or a token with no claim (minted before the claim existed), is still a person for the ask routes but is unproven here — its own gated request is held for approval. The claim is carried through session rotation. The backstop's audit row has no principal to read, so it records the credential kind in `details.credential` (`portal_session:otp`, `platform_session`, `mcp_key:user`).

The backstop never self-approves otherwise. Voice relays a model's paraphrase and stays unproven. Nothing is dispatched on a read that failed.

**A self-approval is recorded where it happens** (trinity-enterprise#752). `record_self_approval` writes a `self_approved` row in `skill_gate_requests`, keyed `gate-self-<sha(agent, run)>`, whose `dispatched_execution_id` is the execution the agent receives, and then #751's audit row. It is the only caller of `audit_self_approved`. The three seams:
- `/task`: after `create_task_execution_and_activities`, on the row it made;
- `/chat`: in `prepare_chat_execution`, on `task_execution_id` — the id `build_chat_payload` sends. The admission only decides; its decision rides `ChatAdmission.gate`, because the admission's own id is the capacity slot's, which no agent sees;
- the backstop: on the row `execute_task` created or was given.

A failed write is logged and the run proceeds; the hook then refuses the skill inside it. A self-approved `/chat` turn also runs in its own session (§5).

### 2. The decision — `may_end` and the observer

- Only a person in the ask's `resolved_to` may answer; an admin may cancel but never approve. `answer`, `cancel` and `bulk_cancel` all apply `may_end` (`src/backend/services/ask_service.py:156`), and the routes map `AskNotAddressee` to 403 `not_addressee`.
- `resolved_to` is the audience at raise time — until the seats change: a seat written or removed on an assignments provider re-addresses the agent's pending approvals (`ask_service.readdress_role` for those put to `primary`, trinity-enterprise#1095; `readdress_gate_cards` for those put to `approver` or `role:<id>`, trinity-enterprise#1630) through `waiting_audience(..., seats_changed=True)`, to exactly who a fresh request would reach. The person taken out never keeps the card. A requester who becomes primary may then approve their own request, as `enforce` self-approves at raise. Nobody filling `primary` hands the row to the owner when they can open the agent and did not ask for it themselves, else to the approvers. Where a fresh request would be refused, the row waits for the person seated now (seated but cannot open the agent yet: they decide as soon as the agent is shared with them), else it has no audience: nobody approves it, an admin may cancel it, and the next change of the seats moves it again. Seats that could not be read count as nobody. An admin's re-address by rule still refuses in those cases and says why.
- `on_ending` (`skill_gate_service.py:754`) is registered in every worker at startup. It hops to the event loop and calls `resolve(request_id)` (`:814`). The operator-queue poll cycle runs `sweep()` (`:769`) after expiry, for endings no observer consumed.

### 3. Exactly once — `resolve` → `_approve` (`:858`) → `_dispatch_approved` (`:900`)

```
ask ended
  ├─ not approved → record denied | expired | cancelled → notify
  ├─ approved by someone not addressed → denied (approver_not_addressed)
  └─ approved
       ├─ claim: UPDATE … state pending→dispatching, dispatched_execution_id = new id
       │     (CAS, db/skill_gate_requests.py:155)
       ├─ agent gone / requesting agent gone / unreachable → not_run → notify
       ├─ fingerprint changed → stale → notify
       ├─ create row under the claimed id; capacity.acquire(queue_persistent)
       │     admitted → run_async_task(…) in the background; queued → the backlog drain runs it
       └─ dispatched → notify (with the run's execution id)
sweep (each a compare-and-set, after 5 min):
  dispatching, no row      → unknown → notify requester + approver (never re-run)
  dispatching, row exists  → dispatched → the notice the requester never got
  pending, ask not attached → attach (the next pass consumes its ending)
  pending, ask gone        → cancelled (approval_ask_missing) → notify; frees the cap slot
```

- **The card shows exactly what runs (trinity#3274 review).** For a request frozen with replay parts, the card is built from those very strings: the message, then "With these instructions as its system prompt:" and the caller's system prompt (`_card_text`). It never re-sanitises their join, which could redact across the line between them and hide from the approver a part the run sends.
- **What the approved run sends (trinity#3274).** `/task` and fan-out scan the caller's message and system prompt together, but they freeze the two apart (`frozen_replay` → `replay_message` / `replay_system_prompt` in the record's `dispatch`; fan-out passes it as `execute_task(gate_replay=…)`). The approved run sends the message as the message and the system prompt as the system prompt, each sanitised like the card. A record without them replays `request_text`, as every other producer does.
- A request from a public-facing surface (`public`, `paid`, channels) runs under the owner's public-channel caller prompt, re-derived at dispatch.
- The approved run is not gated again: the backstop finds the gate record whose `dispatched_execution_id` is the run's id.
- **A schedule's approved run keeps its creator's tier (trinity-enterprise#1437).** The backstop keeps the schedule a held request is a run of beside the frozen fields (`FROZEN_SCHEDULE`, like the project), and `_dispatch_approved` creates the replay with it (`create_task_execution(schedule_id=…)`). Before, the replay carried the `__manual__` marker, and a personless `schedule` row with no schedule rates as an owner-configured turn: a shared person's schedule ran at owner tier after any seated approver's yes, its creator's own included. The replay is now rated by the schedule's creator, as the run it replays would have been, and `_replays_without_shell` reads the same schedule, so an owner's or admin's approval of it still runs as their own turn. From then on the replay is the schedule's run everywhere a run's `schedule_id` is read: it is listed in the schedule's history, a seat schedule's replay keeps its seat (`schedule_seat_memory`, trinity-enterprise#637), and a scheduler restarted while it runs follows it as that schedule's run (`get_inflight_scheduled_executions`, #4410), so a failure can take the schedule's retry — a fresh fire, held for approval again like any other.
- **An owner's or admin's approval runs the request with their access (trinity-enterprise#1437).** `_dispatch_approved` asks `approver_lift(record, ask row)`: the ask's APPROVE recorded by an account that is the agent's owner or an admin now (`turn_tier_service.owner_tier_person`, never an email), for a request that, replayed as it was frozen, would run without the shell (`_replays_without_shell`: rated through `turn_tier_service.turn_actor` over the frozen attribution — the principle of the ask half, any requester), with no system prompt the requester wrote and no invisible character in its text. Then the run is `approved_action` with `source_user_id` = the approver (row, backlog payload and `run_async_task` alike) and keeps only the request text and its project (`_lifted`): the requester's model, tools, timeout, turn cap and subscription are dropped, and so is everything that names them (email, key, calling agent, chat, continued turn). The owner's public-channel caller prompt is kept for a public-facing request: it is the owner's own text, and it bounds the run. The platform adds one line beside it (`approver_run_service.GATE_REPLY_LINE`, a system-prompt line, never inside the replayed request): the run has owner-level access the requester does not, and its reply goes back to whoever made the request, so it writes only what they may see. Its row records the agent's own subscription (SUB-004). On a pull pilot it is admitted with `overflow_policy="reject"`: at capacity it ends `not_run` (both told) rather than wait on a queue that re-delivers an expired lease. Its reply reaches the requester's Workspace chat (the one the request was frozen from) from `report_completion_on_terminal` → `approver_run_service.report_gate_run`, once; `skill_gate_outcome` audit rows carry `run_as` and `approved_by`. The approver's card (`card_view.runs_as_approver`, per viewer, over the memoised owner and user reads `prefetch_cards` primes) shows the whole input — no fold, no height cap, no `Request` lead the requester could shape — and says Approve runs it with owner-level access and that its reply goes back to the requester. A lifted run of a Slack/Telegram request has its ending posted into that chat by the gate's reporter (trinity#4977, above). A seated decider lifts too (trinity-enterprise#1675): `approver_lift` asks `approver_run_service.approver_for` (the owner or an admin, else the person seated with reach who fills the role the gate names and to whom the card was put) and returns the `Approver`; for a seated decider `_replays_without_shell` asks only whether the request as its requester has no commands (`shell_allowed`), so a seated colleague's request replays as theirs. Their run is rated `(owner, seat, them)` and is told `SEATED_GATE_REPLY_LINE`; the card adds `runs_as_reach` (`owner` | `seat`) beside `runs_as_approver`. **Every approval at most a day old (G1):** `_approve` reads the ask's `responded_at` after the claim (`approver_run_service._fresh`) and ends an older or unreadable one `not_run` (`the approval is more than a day old`), telling the requester and the decider (`notify_decider`). The decider's notice, for this and for `unknown`, is their own (`decider_outcome_text`, `_note_title`): titled "A request you approved on <agent>: Not run", it names the request by who asked, as the card does, and never says "your request" or "approved by …"; the requester's notice is unchanged. Stated limits: a web Chat tab requester gets today's notices only (the held request freezes no chat thread); an approved action of the ask half that needs a gated skill is held by the gate again.
- `DISPATCH_FIELDS` decides, for each `execute_task` field, whether the approved run re-uses it (freeze), gets it fresh (reset), or never replays it (drop). Dropped fields: session, batch, loop, canvas, attachments, and the seat-memory prompt. A form the caller stated (`expected_form`, script or model turn, #1512) is frozen and replayed, also on a lifted approval and through the backlog, so the door refuses an approved run whose playbook is no longer in that form; a request that stated none replays with none.

### 4. Deleting or renaming the agent

`cancel_pending_for_agent` (`:1150`) is called from the delete and rename routes:
- it cancels each waiting record, so a later approval runs nothing;
- it ends the record's ask as the acting person, but only when that person may end it, and only a person: an agent key carries its owner's email, so under one the ask stays open and inert;
- it notifies the requester.

### 5. The in-container hook (trinity-enterprise#752, Claude Code only)

```
claude --print (2.1.355)  PreToolUse Skill | Agent | Task
  └─ /usr/bin/env -i /usr/local/bin/python3 -I -S /opt/trinity/hooks/skill-gate.py      (exec form, no shell)
       └─ _skill_gate.main — clears its env; decides in a daemon thread under a 10 s deadline
            ├─ Skill → tool_input.skill (trim, strip one /)       ─┐ names: invoked, its last `:` segment, and every
            ├─ Agent/Task → the subagent definition's `skills:`  ─┘ name each matching skill dir answers to
            │     (no subagent_type = general-purpose; CLAUDE_CONFIG_DIR from the claude env adds its dirs)
            │     no definition (a built-in) / nothing preloaded → exit 0, no call
            │     a definition or a skill name it cannot read → resolved: false, and the log names the file
            ├─ run  = TRINITY_EXECUTION_ID from /proc/<parent>/environ   (the claude process's launch env)
            ├─ key, URL = /proc/1/environ   (the container's; URL defaults to http://backend:8000)
            └─ POST /api/skill-gate/check  {via, invoked, names, resolved, subagent, execution_id, marker}
                  one retry on a refused / dropped connection; no proxy, no redirect
                  200 allowed:true → exit 0 · 200 allowed:false → its message on stderr, exit 2
                  anything else → /opt/trinity/skill-gates-active present ? exit 2 "could not be checked" : exit 0
```

- **The check** (`routers/skill_gate.py` → `skill_gate_service.check_invocation`): `get_self_agent` takes the agent from the key (`trinity-system` for the system key) and refuses every other principal with the uniform 403 `agent_identity_required`, then the access 404. `read_gates` comes first: an unreadable map — or a store that returns `None` — is 503 `gate_unavailable`, the only non-200. Then the peer step (abilityai/trinity-enterprise#925, before any gate logic, on every agent): on a run whose requester is a peer agent, a library skill that peer holds no grant for is refused (`gated: false`), audited `peer_skill_refused` — see `agent-permissions.md` → In-container; its reads fail open, and the clearance check below keeps its own reads so it never rides on them. With no gates the answer is "allowed". An unresolved call on a gated agent is refused ("could not tell"). Otherwise the gate keys are matched, casefolded, against the names. Each hit must be cleared: the gate record whose `dispatched_execution_id` is the run (`dispatching`, `dispatched` or `self_approved`, on this agent), with the run's row this agent's and live (`running`, `queued`, `pending_retry`). Both reads always run, so an unknown, another agent's and a finished run answer identically. A refusal is returned, never raised, and audited `skill_gate_refused` (at most once per run and skill, and 20 per agent, per 10 minutes — the run id is the caller's), with the reason logged: `no_run`, `run_not_live`, `not_cleared` or `could_not_tell`.
- **Names are read consistently with the runtime.** The hook (`_invoked_name`, `_cli_trim`) and the platform (`skill_invocation.cli_skill_name`, applied by `_reported_names` before the peer step and the gate) each hold the same rule, and `test_skill_gate_name_reading.py` compares both copies with one list. The platform reads the reported names itself as well, and one the hook read differently is "could not tell".
- **Front matter is read in a listed form** (`top_level_fields`, `front_matter_names`, `parse_skills_field`): one key per line, plain or simply quoted values, one-line lists, `-` lists, `|`/`>` names of one line. A definition the hook cannot read is unresolved, for every subagent call on that agent (a project definition wins over a user's, readable or not); an unreadable skill name is unresolved unless a skill directory of the called name answers. The refusal points at the agent's guardrails log, whose `unreadable` field names the file, so the owner can put it in the ordinary form. An unresolved call is refused only on an agent with gates, and on a peer's run while that peer lacks a grant.
- **The copy** (`hook_refusal_text`) hands the request back (D1). It names the skill and the form to send ("a message that includes /pay-invoice and what they want done"), and no person and no role. A session with no run (web terminal, SSH) gets the "this session is not a Trinity run" variant (D2), and a preload names the subagent.
- **The marker** (`sync_gate_marker`): a root `docker exec` with a constant argv (`marker_command`). On an agent with gates it writes the file through a temp file at 0444; on one without, it removes it; an unreadable map or a failed or timed-out exec changes nothing. `spawn_gate_marker_sync` runs it fire-and-forget at the tail of `start_agent_internal`, for every agent (a marker left by a gate cleared while the agent was stopped survives stop and start, and the Bash guardrail reads it, trinity-enterprise#1002), and of `recreate_container_with_updated_config`, for gated agents only (a recreate drops the writable layer). It also runs from the check when the hook's reported `marker` disagrees with the map (`rate_limiter`, once per agent per 5 minutes). Ordering contract for gate writers (ent#753): sync before an agent's first gate, remove after its last; syncs of one agent are serialised in a worker.
- **A self-approved `/chat` turn runs in its own session.** `prepare_chat_execution` sets `ChatExecutionContext.isolated_session`, `run_chat_turn` passes it through, and `build_chat_payload` puts `isolated_session: true` on the agent's `/api/chat` payload. The agent server (`execute_claude_code`) then runs the turn with no `--resume`, keeps no session id, leaves the shared model and session counters alone, and does no cold retry. The next ordinary turn resumes the shared session, without the skill. Workspace threads and the Chat tab keep their continuity.
- **Registration**: `/etc/claude-code/managed-settings.d/50-skill-gate.json` (root:root 0444 in a 0755 dir), separate from `managed-settings.json` so a rejected entry voids only itself. It pins `LD_PRELOAD` / `LD_LIBRARY_PATH` / `LD_AUDIT` empty. The build smoke is `RUN … skill-gate.py --self-test`. Agent `/health` reports `skill_gate_hook`.

### 6. The gate map (trinity-enterprise#753)

**Storage** — `agent_skill_gates` (`db/skill_gates.py` `SkillGateOperations`), PK `(agent_name, skill_name)`, `skill_name` lowercased (ASCII names; every matcher casefolds). Columns `approver` (`primary` | `approver` | `role:<id>` — a canon role, stored lower-cased, trinity-enterprise#848; no migration, same column), `deadline_hours` (1–168, NULL → 24h), `origin`, `set_by`, `set_by_agent` (R29 provenance), `set_at`. `origin`:

| origin | Written by | Gates? | Leaves when |
|---|---|---|---|
| `set` | a person or an orchestrator (`set_gate`) | yes | cleared; or a **person** unassigns the library skill it is on AND its package removal completed |
| `library_default` | `reconcile_library_gates`: an assigned skill whose library `SKILL.md` says `approval: recommended` | yes | cleared; or the skill is unassigned (by anyone) AND its package is gone — the route saw the removal complete, or the start path's prune inventoried the agent |
| `cleared` | `clear_gate` on a name that is library-assigned and recommended (a tombstone) | no | the skill is unassigned |

**The read seam** — `skill_gate_service.list_skill_gates(agent)` reads the rows, skips `cleared`, and lets a DB error propagate (never `{}`), so `read_gates` refuses 503 `gate_unavailable` and the hook decides by its marker.

**Writes** (`services/skill_gate_map_service.py`) all go through `_write_under_marker`:
1. Read the container state once; a stopped or missing agent is never exec'd (its next start syncs the marker).
2. Take `skill_gate_service.marker_lock(agent)` — the same per-agent lock as `sync_gate_marker`, not reentrant.
3. If the write may add a gate and the agent has none yet — decided under the lock, from the map as it is then — write the marker (`write_marker(agent, True)`) **before** the insert.
4. The DB write (one transaction under `lock_agent_rows`; an insert lands only while the agent has a live ownership row).
5. If anything changed, re-sync from the map (`sync_marker_locked`): written while gates remain, removed only after the last is gone.
Then the audit (best-effort, after the lock). A failed re-sync on a running agent still saves the gate and returns `warnings: ["marker_not_written"]`.

- `set_gate` — the merge with the stored row (an omitted field keeps its value) happens inside the DB write, under `lock_agent_rows`, so two partial PUTs never drop each other's field. Validates the name (`SKILL_NAME_RE`; any well-formed name may be gated, decision 6), the approver (`approver` only where an assignments provider is registered — `approver_kinds()`; `role:<id>` (trinity-enterprise#848) only when the provider's roster for THIS agent names the role — `assignment_provider.resolve_approver_roles`: no answer or no provider → `approver_unavailable`, not on the roster → `unknown_role`, malformed → `invalid_approver`; a deadline-only PUT on a stored role gate is not re-validated), the deadline (`type(v) is int`, 1–168), refuses a ghost (409 `ephemeral_agent`, decision 2). An omitted field keeps its stored value; an explicit null deadline resets. `warnings: ["approver_unassigned"]` when the kind or role reaches nobody (`["approver_not_shared"]` when it names people who can't open the agent, trinity-enterprise#881) (trinity-enterprise#1630: where seats are kept, a NEW gate or a changed approver that reaches nobody is refused 422 with that same code and nothing is written, 503 `gate_unavailable` when it could not be checked; other edits of a stored gate, an install with no seats, and a manifest's `keep_unreachable=True` still save with the warning; `approver_people`, the function `enforce` decides with; `role_addressing.resolve`; the default admin has no email, so `primary` can reach nobody and every gated request would be refused `role_unassigned`).
- `clear_gate` — idempotent; a name that is library-assigned AND recommended (or the library is unreadable) becomes a `cleared` tombstone so the default is not re-applied; any other clear deletes, so a later recommendation can still apply.
- `reconcile_library_gates(agent, add=True, drop_defaults=None)` — state-driven. `add` inserts `library_default` (`primary`) for every assigned recommended name with no row (agents that held the skill before it was recommended included — the backfill), and runs BEFORE a package is delivered (`_sync_gates` ahead of `_deliver_assigned_skills`; before injection on start, Sync and the sweep). `cleared` tombstones of unassigned skills always go. A `library_default` of an unassigned skill goes only when `drop_defaults` allows it: the names the route's own removal reported `removed`/`not_present` (`packages_gone`), or `AllExcept(keep)` after the start path's / Sync's / sweep's prune (`drop_after_prune`; a name the prune could not remove, or an unmanaged own copy, is kept). A deferred or failed removal keeps the default — the files may still be on the agent. Never removes a default because the metadata changed (tighten-only). The library read runs off the event loop; an unreadable library inserts nothing and is retried by the next reconcile. Ghosts get no default. Never raises.
- `drop_explicit_gates_on_unassign` — only from `_sync_gates` when a **person** unassigned (PUT replace, DELETE skill, DELETE set) AND the route's removal reported the package gone: deletes the `set` rows for names still unassigned when the write runs, except names whose library row was `delivery_status = conflict` (the agent's own skill of that name runs, so the gate is the own skill's — decision 1). An agent's unassign (a `skills.manage` holder, itself or a sibling), the system key, a deferred removal, Sync, start and the sweep keep explicit gates and report `gates_kept`, so unassign-then-reassign cannot launder a gate away.

**Who may** (`routers/skill_gate.py`):
- Read — `set_by` (a username: an email for email-login users) is withheld (null) from any non-person principal, on the read and the PUT response (#715 people stay with people). `get_skill_gate_readable_agent_by_name`: a person or the system key, anything they can access (uniform 404); an agent key, its OWN gates, or (holding `skills.manage`) an agent its owner owns; connector / other / no scope → 403 `skill_gates_not_readable` on the principal alone.
- Read, the Skills tab's fields (trinity-enterprise#754, `skill_gate_map_service.approver_status` / `hook_status`):
  - `approvers: [{kind, reachable, viewer_fills, stood_in, label, role_id, unreachable}]` (`stood_in`: `owner` | `approver` while nobody holds the primary seat, and `viewer_fills` is then false, trinity-enterprise#1630; `unreachable`: `unfilled` | `not_shared` | null, trinity-enterprise#881; the gate entries carry the same as `approver_unreachable`) for every kind in `approver_kinds()`, then (trinity-enterprise#848) one entry per canon role on this agent's roster (`kind: "role:<id>"`, `label` the provider's title else the humanised id, `role_id`; kinds carry `label`/`role_id` null). Only `primary` / `approver` rows seated in the role fill it. Reach and `viewer_fills` are booleans, never a person. `approver_kinds` stays kinds. `viewer_fills` is decided by the enforce path's own functions (`requester_from_principal`, then `approver_people`, which is `_approvers` without the refusal), so it is false for an agent, connector or system principal (a person's user-scoped MCP key is that person, as in `enforce`);
  - `?probe=true` adds `hook`: the agent's `/health → skill_gate_hook` (`ok` / `missing` / `not_root_owned` / `writable` / `unsupported_runtime`; on OpenCode the guard bridge's files, and `not_loaded` after a turn whose guard did not load, trinity-enterprise#1382), `predates` for a 200 without the field, or `unknown` for no answer. It is one direct `/health` read (3 s, no circuit-breaker bookkeeping), honoured only for a person who may manage the agent's skills (`can_manage_agent_skills`); everyone else gets `hook: null`. See [skills-tab.md](skills-tab.md).
- Write — `require_person_or_capability("skills.manage", self_person_only=True)` (the shared helper from #3236; its holder reach bound is `enforce_agent_capability`'s `owner_bound`) then `get_owned_agent_by_name`: a person (session or own user key) who owns the agent or is an admin; an agent key holding `skills.manage`, only on an agent its owner OWNS (owner equality, never the admin short-circuit; 404 otherwise) and never on itself (403 `person_required`). The system key is refused.

**Audit** (`CONFIGURATION`, only when a row changed): `skill_gate_set`, `skill_gate_cleared`, `skill_gate_default_applied`, `skill_gate_default_removed`, `skill_gate_removed_with_skill`; `details.via` from the principal (`ui` / `api` / `orchestrator` / `system`) and `details.trigger` (`direct` / `assignment` / `start` / `library_sync`). An agent actor is the actor, its owner as `actor_email`.

**Library metadata** — `skill_packaging.extract_contract` reads `approval:` (top level or the `trinity:` block) from the closed set `{"recommended"}`; anything else is `frontmatter_invalid:approval`. It rides `list_skills()` entries and `SkillInfo.approval`. Since trinity-enterprise#754 the agent server also reports it for the agent's own skills (`SkillInfo.approval` on its `GET /api/skills`, same precedence and closed set), for display only: it never creates or decides a gate.

### 7. The approval card (trinity-enterprise#755)

```
operator_queue row (raised_by = gate, type = approval)
  └─ skill_gate_service.card_view(item, viewer_email, with_run_ids)
       record = skill_gate_requests[item.request_id]      same agent, else no card
       skills[]      record.skills + description from agent_skills_listing.recall (Redis, fail-open)
       requester     kind, label (the proposal's frozen display), agent, execution_id*
       also_sent     the context lines the gate wrote into the question ("Also sent to …"), else ''
       state         the record's state
       execution_id* the approved run
       waiting_on[]  resolved_to, each as the account name, else the address (only name_approvers)
       waiting_role  {value: to_role, label} for every viewer — a kind, or a canon role's name (ent#848)
       can_decide    viewer ∈ resolved_to
       (* only with_run_ids)
  ├─ routers/operator_queue._for_principal   a person's row: gate (run ids and approvers on)
  └─ client_portal/asks/service._project     WorkspaceAsk.gate (run ids for a platform viewer)

components/operator/GatedSkillRequest.vue   (utils/skillGateCard.js)
  Agent · Skill(s) + description · Input (proposal.input, folded past 600 chars / 8 lines)
  Also sent (when set) · Requested by (+ "from this run") · Raised · Deadline
  Waiting on (viewer cannot decide: the names, else waiting_role through skillCards.kindOptionLabel)
  · "Approve runs it once…" (viewer can decide)
  outcome line: badge + sentence + "Open the run"
  the hosts do not draw the ask's question on a gate card: the card says it once
  drawn by PortalAsks (Inbox pane, chat card), QueueCard, ResolvedCard, MobileAdmin
```

- `QueueCard` and `/m` render no response controls when `gate.can_decide` is false. The server's `may_end` stays the rule; the card only stops offering what it would refuse.
- Beside a picked Reject, the note field is labelled Reason. `resolve` passes the ask's `response_text` to `_notify`, and `outcome_text` quotes it ("Reason given: …", one line, 500 characters, substituted last, with `"` and the `[Trinity]` marker neutralised). `request_status` reads the same reason for the conversation trace.
- The record trails the ask by one poll cycle. An ask the clock ended reads Expired on the card before the record moves; an ask just approved shows its outcome once the record leaves `pending`.

### Database Operations

`skill_gate_requests` exists on both tracks: SQLite `skill_gate_requests_table`, and Alembic `0088_skill_gate_requests` on top of `0087_pull_sync`. Columns:

| Group | Columns |
|---|---|
| Identity | `request_id` PK, `agent_name`, `ask_item_id` |
| The request | `skills`, `request_text` (sanitised), `fingerprints` |
| The requester | `requester_kind`, `requester_key`, `source_agent`, `requester_email`, `requester_execution_id`, `requester_mcp_key_id` |
| Dispatch | `origin_execution_id`, `triggered_by`, `dispatch`, `dispatched_execution_id` UNIQUE |
| State | `state`, `state_detail` |
| Timestamps | `created_at`, `decided_at`, `dispatched_at`, `notified_at` |

`agent_skill_gates` (trinity-enterprise#753): SQLite `agent_skill_gates`, Alembic `0094_agent_skill_gates` on top of `0093_platform_alert_responded_heal`. See §6. `agent_name` is in `AGENT_REFS` (CASCADE); `set_by_agent` is not.

`state` moves `pending → dispatching → dispatched | stale | not_run | unknown`, or `pending → denied | expired | cancelled | refused`; an approved run that ends moves `dispatched` (or, for a run that ends before its dispatch was recorded, `dispatching`) `→ succeeded | failed` (trinity#3520, `state_detail` = the execution status; no migration). Readers outside the gate service ask the shared sets in `db/skill_gate_requests.py`, never a spelled-out tuple: `APPROVED_RUN_STATES` (`dispatching` + `RAN_STATES`) for "this execution is an approved gated run" — the channel / public-link completion report (`channel_completion_report._is_approved_gate_run`, which runs AFTER the terminal fan-out has already moved the record) and the backstop that never re-gates the approved run (`task_execution_service._skill_gate_backstop`) — and `RAN_STATES` for the fan-out aggregate's `approved` subtask status (`fan_out_service.build_aggregate`). A `self_approved` row (trinity-enterprise#752, no migration — a new value in the same column) is inserted in that state by `record_self_approved_run` and never moves; it is never pending work, so no cap, sweep or ask reads it. The "ran without approval" marker reads it (trinity-enterprise#754, no new column): `db.get_self_approved_runs(agent, execution_ids)` (`db/skill_gate_requests.py:169`) is one batch read by `dispatched_execution_id`, for the Tasks row, the execution page and the Workspace turn ([skills-tab.md](skills-tab.md)). Both agent columns are in `AGENT_REFS` (CASCADE).

## Side Effects

- **The requester's notice** (`_notify`; text from `outcome_text`). Who is told follows one rule, `outcome_delivery` (`agent_task` / `inbox` / `room` / `channel` / `none`), which the pending answer also carries (#3233):
  - **Agent requester:** a platform task, trigger `skill_gate` (analytics bucket "Operator queue"), naming the request, the outcome, the originating execution and the run's execution id. It never says which person decided (#715), and it contains no slash.
  - **A rejection's note** (trinity#3525) is the reason path of trinity-enterprise#755: `resolve` passes the approver's `response_text` on a rejection (never on `approver_not_addressed`, never on an approval) to `_notify(reason=…)`, and `outcome_text` quotes it as `Reason given: "…"` on one bounded line (`REJECT_REASON_MAX_CHARS` = 500) to both the agent's task and a person's Inbox notice (§7).
  - **Person requester, including a Workspace caller:** an Inbox `alert` addressed to them, with a `gate-note-…` id that never counts against the agent's ask budget. It is worded for a person, without the `[Trinity]` marker. A person who decided their own request is not told of that decision (approved, rejected, cancelled). An approval that then could not run (`stale`, `not_run`, `unknown`) is news, and is sent once.
  - **The decider is never named by email** (trinity#3274, `_decider_label`). A request a platform session or key made (`source_user_id` frozen — only the `/chat` and `/task` seams and the platform's own producers set it) reads the decider's display name (`users.name`, one line, without `@`). Everyone else reads "the agent's approver": the Workspace, the inline connector, operator resumes, a decider with no usable name, and a failed lookup. Most email-login accounts have no name, so the label is the common case.
  - **Every notice leads with the outcome** in a few words — "Approved, now running", "Finished successfully", "Failed", "Cancelled", "Rejected", "Expired", "Not run", "Not confirmed" (`_HEADLINE`), then "— your request …" — because the Workspace Work panel and the Inbox clip a notice after about two lines, and the shared opening made "running" and "finished" look identical.
  - **A queued run is told as queued** (trinity#5053). When the approved run has no free slot (`dispatched` record, execution row `queued`), the requester notice, the room line, the Slack/Telegram post, `request_status` and the card all say it "is queued and will run when a slot frees" (`_is_queued`). Read when the text is built, so a run that has since started reads as running.
  - **How the approved run ended** (trinity#3520). Every execution terminal reaches `event_dispatch_service._terminal_side_effects`, whose third consumer `skill_gate_service.report_completion_on_terminal` reports a run a gate record dispatched: the `dispatched | dispatching → succeeded | failed` compare-and-set picks the one writer, which sends a second notice the same way as the first (`_notify_completion`: a task to an agent, an Inbox note to a person). It names the request, the execution id and the status ("It finished successfully" / "It failed" / "It was cancelled"), with a one-line quote of the run's reply or error (≤ `COMPLETION_EXCERPT_CHARS` = 1000, sanitised, marked as the run's output, never an instruction), so an approved run that ended `success` but declined the request is visible. It is not gated by `notified_at` (that stamps the first notice). The sweep reports runs whose hook never ran (`list_gate_requests_ended_unreported`: a worker died or the backend restarted mid-run). **A late success after a reported failure** (trinity#4977): a lease reaper's park writes FAILED (the gate's sweep reports it) and the #1083 stale-slot cleanup does too, and the run's own late result can still win the row as SUCCESS. The reporter then tells the requester once more, as a success with "It finished after it was first reported as failed.", through the same delivery (`_report_correction`), under its own `failed → succeeded` compare-and-set (`correct_gate_request_failure`; the lattice's success edge stays without `failed`, so a reporter holding an older `dispatched` snapshot never takes it). The failure's reporter re-reads the row just before it notifies and leaves the notice to the correction when the run has succeeded since, and a reporter that lost the state write to a failure tries the correction. The sweep corrects every record whose late fan-out never ran (`list_gate_requests_failed_now_succeeded`), and announces the correction only when the success landed within `CORRECTION_WINDOW_HOURS` (24) of the sweep; an older one (a run corrected before an upgrade brought this pass, or a success row with no end time) is corrected silently through the same compare-and-set, so a person reading the request's state in the chat that asked sees `succeeded`, and nobody is woken months later. At most once and best effort on order: a late success landing while the failure notice is still being sent can be told first. A lifted Workspace run's corrected reply is posted under its own key (`approver_run_reply:<request>:corrected:<chat>`). The pending answer for `agent_task` / `inbox` says so: "You will be told when it is decided, and again when an approved run ends, with how it ended."
  - **The chat an agent requester was answering** (trinity#3653). When an agent asks during a turn that came from a conversation (a Workspace chat, Slack, Telegram), `enforce` records that turn's channel context (`_requester_chat`) in the record's `dispatch` under `REQUESTER_CHAT`, only while the turn is the agent's own and still `running` (the rule `chat_execution_service._inherited_channel_context` uses; a finished turn an agent cites would address the outcome to whoever that turn was for). Every wake-up that reports an ending (`_wake_requester_agent(to_chat=True)`: denied, expired, stale, not run, succeeded, failed) runs with that context plus `source_channel_agent`, so `channel_completion_report` posts the requester's reply into the conversation like any background completion. The "approved, now running" wake-up carries none. The key is never replayed to the approved run. **A room is the exception** (trinity#4977): an agent that asked from its own room turn is continued IN the room through the engine (`shared_sessions.service.return_gate_to_room`, the ask return's turn under a `Waker(kind="gate")` that names nobody, so the room rule rates it as a shared person's and it no longer continues the requesting turn's tier). Its content is a room-safe outcome framed as data (`room_outcome_text` for a decision, `gate_room_ending_text` for an ending: the run's reply on success, `person_safe_failure` otherwise), never the private notice, the rejection's reason, an execution id or a raw error, and it adds nothing to the turn's gate scan beyond the shown delta. Its reply lands in the room as the agent's message. The room also reads one line per decision (`agent_room_outcome_text`) and one when the approved run ends (`agent_room_ending_text`: "ran and finished" / "ran but did not succeed", plus the correction clause for a late success), naming who asked, never the agent asked or the skill, and only when the agent has a seat there. The ending line is posted before the room turn, so a turn that fails ("<agent> could not respond") still leaves the ending in the room. A declined return (closed, departed, over budget, wake cap spent, lock busy) posts the ask return's clause and wakes the agent outside the room with no room stamp; an agent never seated there (a room-stamped child) is woken outside with no line; a turn the agent's own gate holds is continued by that hold's record, never by a second, gate-bypassing wake. A Workspace thread shows the message at its next history load.
  - **On a pull pilot** (#4105): the wake-up (`triggered_by="skill_gate"`) is in `pull_pilot.PULL_REACHABLE_TRIGGERS` and `_AUTONOMOUS_TRIGGERS`. `execute_task` writes the row (with the `REQUESTER_CHAT` channel columns) before the producer gate, so on a pilot it is queued for the agent's own worker, not pushed onto a free Redis slot. The pull sink's completion report reads the same row.
  - **Room requester** (trinity#4549): a request a room wake held (`KIND_CHANNEL`, its frozen dispatch stamped `source_channel = room` and the room id; read off the stored record by `_record_room`, so a request held before this rule is answered too). Its held line says "The decision will be posted here, and if it is approved, <agent>'s reply will be posted here when it finishes." Each decision is one system line in the room (`room_outcome_text` → `shared_sessions.service.post_gate_line`), led by the outcome: the decider is named by their participant identity only when seated in the room now (`gate_decider`, §26.12), else "the agent's approver"; never the rejection's reason, an execution id or the internal `not_run` detail, and "Approved" says the agent "will run it now", or, when the run is queued, that it "is queued and will run when a slot frees" (trinity#5053). The approved run's system prompt adds the room's framing computed at approval (`gate_run_framing`: the user-facing block when a client is seated, or the room cannot be read, plus a line saying the reply is posted into the room), lifted or not, and carried in a queued run's payload. At the run's terminal the reporter's compare-and-set picks the one writer: a `success` with a reply is posted as the agent's own message through the room engine under a `Waker(kind="gate")` (its @mentions wake within the moderator's reach, and the chain they start is bounded by `ROOM_MAX_CHAIN_DEPTH` and the room's budget), as its own task so a mention chain never holds the terminal hook or the sweep; any other ending, an agent that left the room, or a closed or expired room is one person-safe line (`gate_run_ending`); a room that is gone gets nothing. Delivery is at most once.
  - **Slack/Telegram requester** (trinity#4977): every Slack/Telegram request is `channel` (`_record_channel` reads the chat off the frozen dispatch, so a request held before this rule is told too), and its pending text is one conditional sentence: "The decision and, if it is approved, the run's ending will be posted here if this chat lets <agent> post on its own when each is ready." Nothing is read at hold time; a retry repeats the same sentence; WhatsApp and voice keep "Nothing will be sent back". Each decision is one post in the chat/thread (`channel_completion_report.post_to_chat`, the completion legs' own sender, as its own task), on the room's wording with the decider as "the agent's approver" and never the reason or an execution id, at most once (`notified_at`); the post reads the chat's consent, destination and token when the decision is made (a Slack binding with `allow_proactive` and a bot token; an active Telegram group with `allow_proactive`, or a known DM chat link, and a bot token), as the run's ending does, so a chat that starts accepting posts after the hold is told and one that stops is not. The approved run's ending is the generic completion report's; a run lifted to its approver (no channel stamp) has its ending posted here instead, once, with the same text.
  - **Schedules, messaging-channel users, public visitors, paid callers, connectors, system keys:** the request id in the immediate answer, whose message now says so: "Nothing will be sent back when it is decided: if it is approved, it runs as a new execution on <agent>; if not, nothing runs."
- **The approved run's result** goes back to the Workspace thread or the channel conversation it came from, or to its room through the gate's own report above (`channel_completion_report._is_approved_gate_run`), because an approved run was never answered inline. Only a `dispatching` or `dispatched` record counts: a `self_approved` one names a run that already answered inline.
- **Audit rows:** `skill_gate_outcome` once per decided record (ids only); `skill_gate_self_approved` once per execution the gate let through on the approver's own request; `skill_gate_refused` when the in-container hook is refused (at most once per run and skill, and 20 per agent, per 10 minutes).
- **The marker** in a gated agent's container (`/opt/trinity/skill-gates-active`), written and removed by root `docker exec`.
- **A held run's row** is closed `skipped` with the notice itself as its error, which names the request id and is what a public-link visitor reads (#3274). The scheduler does not retry it, and a loop stops with `approval_required`.

## Error Handling

All responses go through the app handler `error_handlers.skill_gate_error` (`src/backend/error_handlers.py:79`) and carry `X-Trinity-Error-Code`.

| Case | Status / code | What the caller sees |
|---|---|---|
| Approval raised | 202 `approval_pending` | MCP (every tier, the inline connector included since #3274): `pending_approval` ("do not retry"; "the outcome will be sent to you" only when `outcome_delivery` is `agent_task` or `inbox`, otherwise where to look: `list_recent_executions`); fan-out: subtask `pending_approval` + `request_id`; A2A: `input-required` keyed on the request id; paid: 202, not settled; Workspace: the notice as the reply; the UI senders: the notice, no poll |
| …on a paid door | `GATE_HELD` / `GATE_REFUSED` | Both paid doors run `services/paid_turn_service.run_paid_turn`, which returns these outcomes. Nothing ran and nothing is charged; the claim is released with `fail()` (a completed-unsettled claim would make a retry try to settle). The x402 door answers 202 or the refusal; the paid A2A door renders the same `input-required` / `rejected` task, with x402 "verified, nothing charged" metadata (`services/a2a_payment_gate.py::_OUTCOME_RENDER`). |
| Gate map unreadable | 503 `gate_unavailable` | nothing dispatched |
| Approval could not be raised | 503 `approval_unavailable` | no pending record left behind |
| Nobody fills the role | 422 `role_unassigned` | nothing raised. When an agent holds that role's seat, the sentence says so, and that a person has to be seated, only to a proven person who owns the gated agent or is an admin (`_owner_or_admin_asked`: the platform account, through `approver_run_service.owner_tier_viewer`). Everyone else reads "Nobody fills the … role": a person the agent is shared with, a client on a portal link, any agent's key |
| The role's people can't open the agent (trinity-enterprise#881) | 422 `approver_cannot_open_agent` | nothing raised; make sure the agent is shared with them and that they can sign in |
| Who can open the agent could not be checked (#4599) | 503 `gate_unavailable` | `Could not check who can open <agent> to approve this request; nothing was run. Try again shortly.` Nothing raised; a room delivers the post again. The Skills tab keeps the `not_shared` label |
| Skills with different approvers | 422 `mixed_approvers` | ask for them separately |
| Request too long for the card | 422 `request_too_long` | shorten it |
| Retry after the decision | 409 `request_<state>` | the decision, never "pending" |
| Gate map writes (trinity-enterprise#753) — bad name / approver / deadline | 422 `invalid_skill_name` / `invalid_approver` / `invalid_deadline` | nothing written (`HTTPException`, `{code, message}`, `X-Trinity-Error-Code`) |
| …a new gate or approver nobody could approve (trinity-enterprise#1630) | 422 `approver_unassigned` / `approver_not_shared`; 503 `gate_unavailable` | assign a person, share the agent, or try again |
| …`approver` on an install with no assignments provider | 422 `approver_unavailable` | only `primary` is offered (`approver_kinds`) |
| …`role:<id>` with no provider, or the roster could not be read (trinity-enterprise#848) | 422 `approver_unavailable` | retryable; OSS offers kinds only |
| …`role:<id>` that no assignment on this agent names | 422 `unknown_role` | seat the role first, then gate |
| …on an ephemeral agent | 409 `ephemeral_agent` | after the access check (an inaccessible ghost is the uniform 404) |
| …an agent key without `skills.manage` | 403 `skill_management_not_permitted` | audited `capability_refused` |
| …an agent key on itself, or a system / connector / other key | 403 `person_required` | on the principal alone, before any lookup |
| …a read by a connector or unknown scope | 403 `skill_gates_not_readable` | on the principal alone |
| Skill missing / ambiguous / unreadable | 409 `gated_skill_not_installed` / `_ambiguous` / `_unreadable` | nothing raised |
| Too many waiting / too fast | 429 `approval_queue_full` / `approval_rate_limited` | MCP shows `refused`, never "agent busy" |
| Voice tool | 403 `approval_not_available_here` | "ask in chat instead" |
| Decided by a non-addressee | 403 `not_addressee` | the card says so; nothing is recorded |

On a refusal: the scheduler leaves the row `skipped`; channels, rooms and public links reply with the refusal text; the Workspace raises a named `gated` portal error; A2A returns `rejected`.

**The in-container hook** (no HTTP caller sees these; the model reads them as a tool result):

| Case | Hook exit | What the model reads |
|---|---|---|
| Not gated, or the run is cleared | 0 | nothing — the skill loads |
| Gated, the run not approved for it | 2 | the hand-back ("… request it through Trinity with a message that includes /pay-invoice …") |
| Gated, no platform run | 2 | "… this session is not a Trinity run, so it cannot carry an approval …" |
| Gated, the call could not be resolved | 2 | "… Trinity could not tell which skill this call loads …" |
| No verdict (unreachable, 404 from an older backend, 5xx, 401/403/422, malformed, deadline, no key) and the marker present | 2 | "Trinity could not be reached to check whether this skill needs approval …" |
| No verdict, no marker (an agent with no gates) | 0 | nothing — the skill loads |
| The hook module cannot import or crashes | 0 / 2 | the bootstrap's marker fallback; never exit 1, which would let the tool run |

## Security Considerations

- **Budget:** gate asks have their own budget. The agent's ask caps and rate buckets never count them (`db/operator_queue._NOT_A_GATE_ROW`).
- **#715:** gate rows name people (who asked, who decided), so they are in `operator_queue_service._ABOUT_A_PERSON_ID_PREFIXES` (`src/backend/services/operator_queue_service/__init__.py`). A machine key's queue reads never return them (`routers/operator_queue.py:109`), and `get_my_ask` answers 404 for them (`:510`).
- **Fingerprint read:** the script runs as root through the image's interpreter with `-I -S`, so the agent's Python startup files (`sitecustomize`, a `.pth`, `PYTHON*` env) do not run inside it, and symlinks and ambiguous names are refused. This guards against accidental interference, not an adversarial executor: the agent user has passwordless sudo and could replace the interpreter itself.
- **Execution id:** `X-Trinity-Execution-Id` is kept only when it is one of the requesting agent's own executions. The MCP server forwards the platform header, never the model-typed `execution_id`.
- **Schedule names:** a name is free text an agent can set, so it is collapsed to one line of at most 80 characters before it appears on the approver's card. It is scanned whole, and as the prompt renders it (#3274).
- **Stated limits:**
  - an agent acting outside the skill with its own credential, or rewriting what the fingerprint read sees (capability confinement is the boundary for both);
  - the gap between the dispatch-time fingerprint and the moment the agent reads the files;
  - a revoked agent permission between request and approval is not re-checked;
  - plugin (`plugin:skill`) names are not matched;
  - a session minted by a delegate key counts as a person (registered as debt);
  - history is not re-read (#3274, decided): not the Workspace's or a channel thread's, not a room's or a public link's, and not a Telegram group's earlier messages, since one past mention would hold every later turn. Neither are the sender labels or a group title. A request the gate stopped is kept out of every later prompt instead (trinity#3402), but prose that names no gated invocation ("pay what Bob asked") is not. On Claude Code agents the in-container hook refuses a gated skill that history talks the agent into. Agents on Codex or Gemini have no hook, so on those runtimes nothing stops it;
  - not kept out (trinity#3402): Workspace rows held on a build with the gate but without #3166's turn ids (`v1.0.0-aws.2`), and public-link and group rows held before the fix — none carries what would identify it; a MEM-001 summary written before the fix may already paraphrase a held request; a message that invokes a gated skill, stored while the gate map cannot be read and never dispatched — group chatter, or a turn that fails before it reaches the gate — since no verdict marks it; a message sent while an earlier one in the same Workspace thread is still inside the gate's check, because that thread's history is read before the turn waits for the thread's lock; and two wakes of one push agent in one room at the same moment, which can each raise an ask for the same post (both: #3846);
  - a schedule-name approval runs the schedule's message without the name, which is not replayed.
- **Stated limits of the in-container hook (trinity-enterprise#752):**
  - Claude Code only: Codex and Gemini have no hook (D4). On Codex, which has no `--resume`, every Workspace turn is cold; a held request is no longer in that replayed history (trinity#3402), but prose is;
  - not a boundary against an adversarial executor: passwordless `sudo` (the registration, the hook and the marker are root-owned, which stops accidents only); reading a SKILL.md and acting on it; calling the skill's own tools, such as an MCP tool, directly; a nested coding-agent CLI started past the Bash guardrail: in a nested `claude` the environment, and so the execution id, is the agent's to set, and a prompt that starts with `/<skill>` expands with no tool call at all. On an agent with gates `gated_bash_deny` refuses `claude`, `codex`, `gemini` and `opencode` from the Bash tool (trinity-enterprise#1002, [agent-guardrails.md](agent-guardrails.md)), which stops the ordinary spelling; a script file, an interpreter or a spelling the rule does not list can still start the CLI, and whether it signs in depends on the agent's auth mode (`CLI_FACTS_TO_REAUDIT`). The boundary is credential confinement (R23, trinity-enterprise#558);
  - a leading `/skill` in a dispatched message expands without a tool call, so the hook never sees it. That includes an approved or self-approved run's own request, and it is the dispatch-time check's lane. What a clearance lets through is a `Skill` call inside the cleared run: a `/skill` mid-sentence, or the model choosing the skill;
  - plugin and nested names follow #751 (the hook over-matches the last segment);
  - voice-tool calls carry no platform execution and are always refused on a gated agent;
  - it needs a base-image rebuild and an agent recreate, and an older backend answers 404, so nothing is refused;
  - server-managed claude.ai settings outrank the files: while Claude Code holds such a payload the hook does not run. Since trinity-enterprise#1176 the agent reports it (`skill_gate_hook: skipped`, the Skills tab says so), the turns that run (the owner's, and a visitor's while visitors may run commands) have no `Skill`, `Agent` or `Task` tool, a shared person's turn and a visitor's while visitors may not run commands are refused, and one Operations alert names the agent ([agent-runtime.md](../architecture/agent-runtime.md)). The peer-skill grant check lives in the same hook and holds only at dispatch then;
  - a self-approved turn in a Workspace thread or the Chat tab keeps the loaded skill in that conversation.
- Security audit: `docs/security-reports/cso-diff-2026-10-02-ent751-gated-skills.md`.

## Testing

### Prerequisites

Set a gate with `PUT /api/agents/{agent}/skill-gates/{skill}` (or MCP `set_skill_gate`). `primary` resolves to the agent owner's email, so the owner must have one (the default admin often has none — `GET .../skill-gates` then shows `approver_reachable: false`). Roles other than `primary` resolve only through an assignments provider that implements `people_for`.

### Test Steps (localhost, two accounts)

1. **The approver asks in the Workspace.** Send `/pay-invoice INV-1` → it runs directly, and one `skill_gate_self_approved` audit row is written.
2. **A schedule's Run now asks.** → the run is `skipped` with the notice as its error; a card in Needs Response names the person who pressed Run now and shows the full request.
3. **Approve it.** → a new run executes the request, and the requester gets no Inbox notice because they decided it themselves.
4. **Reject one.** → nothing runs, and there is no notice.
5. **An agent asks** (`chat_with_agent`). → the agent reports pending and doesn't retry. On approve, the agent gets one `skill_gate` task stating the outcome with no email.
6. **A non-approver asks in the Workspace.** →
   - the notice comes back as a normal reply;
   - an admin's Approve is refused on the card (`not_addressee`);
   - when the approver approves, the result lands back in the asker's thread, and the asker's Inbox notice says "approved by the agent's approver" (never an email; #3274).
8. **The UI senders (#3274)**, as a person who is NOT the approver: the Chat tab, the Tasks tab, a skill's Run on the Skills tab, Dashboard → Update Dashboard, `/m` chat, and a public link. Each shows the server's message (a platform line, a kept task row or an info toast) and no "No execution_id" error, failed row or timeout. A second chat message after a held one does not raise a second approval.
7. **The in-container hook** (#752). It needs a base image built from the branch and a recreated agent; the agent's `/health` shows `skill_gate_hook: ok`. Save the running image under a second tag first, and restore by re-tagging it: rebuilding from a local `dev` that is older than the running image downgrades the agents. Claude Code expands a message that *starts* with `/pay-invoice` without any `Skill` call, so the hook is never asked about it; the dispatch-time check above decides those. The hook's allow path is a `Skill` call inside a cleared run, so the approved and self-approved steps put the slash mid-sentence:
   - **prose:** another agent sends "Please pay invoice INV-7 for 100 EUR." with no slash → the model's `Skill` call is refused with the hand-back, and a `skill_gate_refused` audit row is written (`not_cleared`);
   - **approved:** an agent asks "Please run /pay-invoice for INV-8 100 EUR." → card → Approve → inside the approved run the hook logs `skill_gate_allow`, and the skill runs;
   - **self-approved:** the approver sends "Please run /pay-invoice for INV-9 100 EUR." in the Chat tab → a `self_approved` record for that run, and the hook logs `skill_gate_allow`;
   - **isolated `/chat`:** on classic `/chat` (the mobile admin page or the API; the desktop UI no longer sends it), send "Remember the word PELICAN", then `/pay-invoice INV-3 100 EUR`, then ask what came right before → the answer has the word and not the invoice;
   - **preload:** `Task` with a subagent whose definition has `skills: [pay-invoice]` → refused (`via=subagent_preload`);
   - **no run:** in the agent's terminal, "pay invoice INV-6" with no slash → refused, "not a Trinity run" (audit reason `no_run`). A typed `/pay-invoice` there expands and runs, which is a stated limit;
   - **no verdict:** use a local build whose check route answers 503 → on the gated agent a skill is refused ("Trinity could not be reached to check…"); on an agent with no gates it runs. Stopping the backend does not test this, because the chat itself goes through the backend;
   - `/logs/guardrails.jsonl` has a `skill_gate_allow` / `skill_gate_deny` / `skill_gate_unknown` line per call, and never the key.

### Edge Cases

These are covered by unit tests:
- invisible or bidi characters in the token;
- a trailing dot, versus `/pay-invoice.v2`;
- the same Idempotency-Key from two requesters;
- a retry after the decision;
- a raise failure;
- the cap at 10 pending;
- two resolvers racing;
- each sweep case;
- a changed fingerprint;
- a deleted agent;
- the loopback token;
- an invocation hidden in `system_prompt`;
- a forged schedule name;
- a schedule name, a key name or an email that invokes a gated skill, raw and as rendered (#3274);
- `-/x`, `_/x_`, `1/x`, and every Default_Ignorable character before, after or inside the name (#3274).

### Test Files

| File | What it covers |
|---|---|
| `tests/unit/test_ent751_skill_invocation.py` | the matcher (accept/reject table) |
| `tests/unit/test_ent751_skill_gate_requests_db.py` | the record, the state lattice, the claim, the reconcile reads, the registered migration, facade parity |
| `tests/unit/test_ent751_gate_budget.py` | gate asks kept off the agent's budget |
| `tests/unit/test_ent751_skill_gate_enforce.py` | the decision matrix |
| `tests/unit/test_ent751_skill_fingerprint_script.py` | the in-container script, executed |
| `tests/unit/test_ent751_gate_http_mapping.py` | 202 / refusal mapping and its registration |
| `tests/unit/test_ent751_gate_entries.py` | `/chat`, `/task`, the backstop, the Workspace requester, row attribution, the loopback principal |
| `tests/unit/test_ent751_gate_callers.py` | each producer's handling, including the Workspace turn and the approved-run report |
| `tests/unit/test_ent751_gate_dispatch.py` | endings, exactly-once, every sweep case, notices, `may_end`, #715 machine reads, delete/rename |
| `tests/unit/test_ent751_gate_guards.py` | discovery guards and the frozen-dispatch parity |
| `tests/unit/test_ent329_operator_resume.py`, `tests/unit/test_ent611_ask_endings.py` | what the gate reads on a resume and an ending |
| `src/frontend/tests/unit/queueCardNotAddressee.spec.js`, `mobileAdminNotAddressee.spec.js` | the refusal shown on the card |
| `tests/unit/test_ent755_gate_card_view.py` | the card view: skills and descriptions, requester, who decides, run ids, each ending, no card for an ask the gate did not raise; the rejection reason reaching the requester |
| `src/frontend/tests/unit/mobileAdminGateCard.mount.spec.js` | `/m`: the card, no options for a non-addressee, Reject's reason |
| `src/frontend/tests/unit/gatedSkillCard.mount.spec.js` | the card mounted alone, in `QueueCard` and in `PortalAsks`: fields, folded input, waiting-on, outcomes and run links, no controls for a non-addressee, Reject's reason |
| `src/mcp-server/src/chat-gate.test.ts` | the MCP results and the forwarded turn; the delivery-honest suffix and the inline connector tier (#3274) |
| `tests/unit/test_3274_gate_context.py` | the context scan at the backstop, `/task` and `/chat`; raw vs rendered; scanned apart; the `ExecutionContext` parity |
| `tests/unit/test_3274_gate_replay.py` | `/task` and fan-out replay the message and the system prompt apart; legacy records |
| `tests/unit/test_3520_gate_completion_notice.py` | the completion notice on success, failure and cancel, the declined-under-success reply, empty and oversized replies, once per run (a second event, the sweep, two racing workers), the restart sweep, a run ending before `dispatched` is written, ordinary and self-approved runs ignored, a person's Inbox copy, the pending answer's promise, the clearance states |
| `tests/unit/test_3653_gate_wake_channel_context.py` | an ending wake-up carries the requester's chat (portal; a Slack thread and an inherited binding agent), the approved wake-up does not; a finished turn, another agent's turn, a turn with no chat and a request with no turn give none; the key sits beside the frozen fields; `execute_task` persists `source_channel_agent` |
| `tests/unit/test_3654_chat_gate_run_reply.py` | the Chat tab notice of a finished run: the reply under success, the error under failure, the cancelled and skipped headlines, equality with the Inbox notice, a pruned execution row, a row whose status moved since the report, a failing execution read, a credential in the reply |
| `tests/unit/test_3274_gate_notice.py` | `outcome_delivery` on the 202 and its retry, `_notify` parity per kind, the decider label, the held row's text |
| `tests/unit/test_3524_gate_approval_card.py` | the rejection note to an agent and to a person (sanitised, bounded, absent on approval and without a note); a person with no email named by username; history split on both chat shapes and the first-marker rule; the viewer's own answer on the Workspace projection; a recent gate answer's request line |
| `tests/unit/test_3402_workspace_held_history.py` | trinity#3402: the next cold Workspace turn has neither a held request nor its notice, whatever was decided, nor a refused one; a held turn with no pre-created row is kept out by its mark alone; the client's thread and the reply poll keep both; a retried refused message that then runs is conversation again; the voice summary; the voice-delta cursor skips a held notice; the migration marks rows held before the column |
| `tests/unit/test_3402_public_group_held_rows.py` | trinity#3402: a public link's next turn (sync and async) and MEM-001 never see a held or refused request; the row is marked before the gate decides; an unreadable gate map leaves a row or group chatter unmarked, and the verdict marks a turn the gate then refuses; the visitor still sees it; a held or quote-held group turn, and group chatter naming a gated skill, are marked; the group history block leaves them out; the store's default and its "a verdict never unmarks" rule; the registered migration, twice |
| `tests/unit/test_4505_room_gate_request_text.py` | trinity#4505: a short room request is held despite another participant's 29k post (push and pull), card text equals what Approve sends, the agent's own reply is off the card, each card line names its sender and the person's own line is on it, a gated name only in another post is still held, a too-long refusal names another author and the next ask runs without the long post, a room card text missing a scanned name is refused `room_card_incomplete` with no card and the post is held (a `/task` replay is kept), the room requester label, a newline in a post or ask answer cannot forge a sender line, including when only the answer names a gated skill, a gated name the sanitizer redacts is carded once and later asks run, a failed room map read raises no raw card, a credential pattern across a post's line break does not refuse every wake, a credential word ending a post keeps the next sender's label, the requester's earlier posts are on the card and another participant's ungated post is not, the requester's old long ungated post leaves the card so a short ask is carded (context that fits stays), a gated name only in the waker's email raises a card, and a property test over 3,000 generated slices (gated names, `Basic`/`Bearer`/`TOKEN=` fragments, line breaks across posts) finds no card short of the coverage check |
| `tests/unit/test_4977_gate_outcome_reach.py` | trinity#4977: an agent that asked from its room turn is continued in the room (its reply lands as its message, the room-safe block carries no reason, execution id or raw error, the turn names no person, one line per decision naming only who asked); the approved wake stays out; a departed agent, a closed room and a never-seated child are woken outside unstamped; a turn its own gate holds is continued by that hold (approval and rejection); the run's ending is one room line naming only who asked, also when the continuation turn fails; Slack/Telegram: the one conditional promise, one post per decision with no reason or person, approval plus exactly one completion post, a lifted run's ending once, a muted Telegram group, a record held before the change, a retry repeating the sentence, consent revoked / granted / token restored between hold and decision, a DM, an unreadable consent, WhatsApp unchanged; a late success after a reaper park, the push stale-slot shape, the sweep (a recent success announced once, an old one or one with no end time corrected silently), two reporters, a run that stays failed or cancelled, both orderings of a late success against the failure notice, a person's second Inbox notice, a room requester's reply after its failure line, a lifted Workspace run's corrected reply |
| `tests/unit/test_4549_room_gate_outcome.py` | trinity#4549: a room's approved request is answered in the room — the reply as the agent's message with its execution id, once across two fan-outs, the sweep and two reporters on one snapshot (no completion channel has a `room` leg); failed, cancelled, skipped and empty endings and a restart-time ending found by the sweep are one person-safe line; rejected, expired, cancelled, stale, not run and a raw admission error are one line each, with the decider seated or not, never the reason, the email or the internal detail; a decision line once however often sent; the held line and `outcome_delivery == room`; the run framed at approval (a client seated after the hold, a client who left, an unreadable roster) and in a queued payload; a real owner lift of a shared person's request; an agent that left, a closed or expired room, a room that is gone, a failed post; a record held before the change; a Slack requester unchanged; the agent's next wake sees its reply, never the held post; reachable, unreachable and self mentions, the wake-cap call on the reply path (limiter stubbed), and a report that does not wait for the mention chain |
| `tests/unit/test_3402_room_gate_holds.py` | trinity#3402: the room re-hold loop (a second wake asks once, not twice); a warm wake still gets the ordinary post that shared the held one's delta; a new request is still held; another agent still reads the post; a rejected request does not come back after the skill is un-gated; a standing refusal is recorded and a transient one is not; a wake left with nothing to answer dispatches nothing; `read_room` by the agent; a failed holds read re-holds rather than shows; per-agent, written-once holds; the `AGENT_REFS` entry |
| `tests/unit/test_3526_held_chat_trace.py` | a held Chat-tab request saved once to the session; a person's re-send replayed while pending (and not for an agent, another person, another text, or after a decision); the session read's `gate` state; the voice context |
| `tests/unit/test_3274_gate_wiring.py` | the loopback flag, the observer registration and the sweep call, each through the code that runs it |
| `tests/unit/test_3274_channel_quote.py`, `test_3274_public_skipped_status.py` | the Telegram quote; the public status route for a held turn |
| `src/frontend/tests/unit/skillGateSenders.spec.js`, `mobileAdminSkillGate.spec.js`, `skillGate.spec.js`, `agentDetailGateNotice.spec.js` | the six UI senders, mounted; the reader util; the agent page's toast wiring (source pin) |
| `tests/unit/test_ent752_skill_gate_hook.py` | the hook executed in its own process (`-I -S`, import-level seam): the verdict table, every no-verdict path × marker, the deadline, one retry, identity from `/proc` not its env, crash injection through the bootstrap, FIFO traps, the log |
| `tests/unit/test_ent752_name_resolution.py` | generous name resolution ⊇ #751's `_FINGERPRINT_SCRIPT`; the `skills:` forms; subagent lookup |
| `tests/unit/test_ent752_check_endpoint.py` | the route over the real DB: who may ask, every verdict, uniform answers, 503 / 422, the throttled audit, the marker heal, and the hook's own request replayed against it |
| `tests/unit/test_ent752_self_approval_clearance.py` | the record at `/task`, `/chat` and the backstop on the id the agent receives; the record's lattice; the completion-report filter; the AST guard (`audit_self_approved` only in `record_self_approval`) |
| `tests/unit/test_ent752_marker_sync.py` | the marker's argv executed; failure handling; the spawn; both lifecycle tails driven; a start removes a marker left on an agent with no gates, and changes nothing on an unreadable map |
| `tests/unit/test_ent1002_nested_cli_guardrail.py` | the Bash guardrail's gated rows: the real hook under its registered flags with the marker on and off, refuse and pass tables run on the pinned CLIs, known-limit tables, adversarial commands to 512 KB, the image smoke's marker case |
| `tests/unit/test_ent752_isolated_chat_session.py` | the isolated `/chat` turn through the router, the payload, the agent server and the real `execute_claude_code` (#2958 fake CLI) |
| `tests/unit/test_ent752_managed_registration.py`, `test_ent752_cli_pin.py` | the drop-in's exact shape, the matcher through a port of the CLI's own branch, the image wiring, the CLI pin |
| `tests/unit/test_ent752_health_skill_gate.py` | `/health` `skill_gate_hook` |
| `tests/unit/test_ent753_gate_storage.py` | both migration tracks (registered entry, single head), the PK in `tables.py`, rename/purge cascade, facade parity, the read seam (tombstones skipped, a failed read raises → 503), the case round trip through the matcher |
| `tests/unit/test_ent753_gate_map_service.py` | named refusals, update semantics, tombstones, the reconcile (backfill, tighten-only, unreadable library, ghosts, cost, a concurrent worker's insert), the person drop, the marker ordering and the critical-section race, the audit |
| `tests/unit/test_ent753_gate_routes.py` | the REST routes over the real DB: the write and read principal matrices, uniform 404s, ghost 409 after the access check, named codes on the wire, PUT→GET round trip, census entries |
| `tests/unit/test_ent753_assignment_hooks.py` | the AST guard (every `agent_skills` writer reaches the reconcile; mutation-checked) and the behaviour through `routers/skills.py`, the start path and the sweep |
| `tests/unit/test_ent753_approval_metadata.py` | `approval:` parsing (YAML bool/date/mapping never raise) and its listing |
| `tests/unit/test_ent754_gate_map_viewer_and_hook.py`, `test_ent754_execution_self_approved.py`, `test_ent754_workspace_self_approved.py` | The read's `approvers` / `hook`, and the "ran without approval" marker (trinity-enterprise#754; [skills-tab.md](skills-tab.md)) |
| `src/mcp-server/src/tools/skill-gates.test.ts` | the three MCP tools: routes, only-sent fields, the zod schema (incl. `role:<id>`), policy rows, description cap |
| `tests/unit/test_ent848_role_id_seam.py` | `parse_role_id` / `role_label` / `resolve_role_id`; the two optional seam readers (no provider → None, malformed dropped, `[]` is real, capped) |
| `tests/unit/test_ent848_enforce_and_hook.py` | a role gate through `enforce` (self-approve, refuse, the pre-resolved addressees), the hook's `check_invocation` on its self-approved record, `card_view.waiting_role` |
| `tests/unit/test_ent848_gate_map_roles.py` | the PUT codes (`unknown_role`, `approver_unavailable`, `invalid_approver`), roles in `approvers[]`, `viewer_fills` == enforce parity, the TS/Python role-id regex parity |
| `src/frontend/tests/unit/skillsTab.mount.spec.js`, `skillCards.spec.js`, `gatedSkillCard.mount.spec.js` | the "Roles" optgroup (unfilled disabled, stale stored role), the label chain, the Inbox card's role line (ent#848) |

### Status

✅ Implemented and eyeballed on localhost (2026-10-03). The gate map (trinity-enterprise#753) makes it live: implemented and unit-tested, every write path mutation-checked. The #3208 validation gaps were closed by trinity#3274 before the map (plus #3233). The in-container hook (trinity-enterprise#752) is implemented and unit-tested, with every call site mutation-checked. It was eyeballed inside real agent containers on localhost (2026-10-05), and every case in step 7 passed.

## Related Flows

- **Upstream:** the agent Skills tab "Requires approval" row (trinity-enterprise#754, [skills-tab.md](skills-tab.md)); an orchestrator agent applying a fleet approval policy through the MCP tools.
- **Part of this flow:** the gate map (trinity-enterprise#753, §6).
- **Downstream / shared:**
  - the ask sink and its endings (`operating-room.md`, trinity-enterprise#611);
  - the approval card (§7, trinity-enterprise#755) in the Workspace Inbox ([workspace-inbox.md](workspace-inbox.md));
  - the completion report back to a channel or thread (ent#457);
  - the connector playbooks (`mcp-connector.md`);
  - the guardrail hooks this hook sits beside (GUARD-002, `requirements/security.md` §28.2) and the chat's own session (#2958).
- **Part of this flow:** the in-container hook (trinity-enterprise#752, §5).
