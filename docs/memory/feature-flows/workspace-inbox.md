# Workspace Inbox — what needs you and what came back, across your agents (trinity-enterprise#610)

## Overview

The Workspace opens on an **Inbox**. Three tabs answer two questions across every agent
on the viewer's roster: **Action** (asks addressed to you, waiting), **Unread** (chats
where something came back since you last read them — replies, completed runs delivered
to you, deliverables addressed to you) and **All** (every chat of any age, read or not,
plus pending asks and asks that ended in the last 7 days — §3g D-4). A reading pane opens an item without leaving the Inbox:
an ask is answered in place; a chat shows its new arrivals and deliverables, and is
marked read.

It is four windows over rows the Workspace already owns — no table, no store, no router.

Requirement: `docs/memory/requirements/core-agent.md` §5.40. Asks honesty (PR A0):
`requirements/security.md` §26.8. Journeys: J05, J11.

## User Story

As a Workspace user (an external client with a portal token, or a platform user), I want
one landing view that shows what my agents need from me and what came back since I last
looked, across every agent, so I can act on it without opening each agent's chat.

## Entry Points

- **UI:** sign-in or reload on bare `/workspace` → `/workspace/inbox` (route `WorkspaceInbox`,
  `src/frontend/src/router/index.js:263`); the brand mark and the pinned sidebar row
  (`PortalInboxRow.vue`) link there.
- **API:** `GET /api/enterprise/client-portal/chat-state?previews=true`
  (`src/backend/client_portal/router.py:687`); the existing `GET /client-portal/asks`,
  `POST /client-portal/asks/{id}/answer`, `POST /chat-state/thread/{id}/read`,
  `GET …/agents/{name}/history` and the deliverables reads. No new endpoint.

## Frontend Layer

```
Sign-in / reload on bare /workspace
  Portal.vue bootstrap()
    landing = inboxLandingTarget({path, params, query})   read BEFORE the first await
    try: if (landing) await router.replace(landing)       the FIRST await, inside the try
         … fetchRoster, refreshThreads, asks poll …
    finally: bootstrapResolved = true                     → no conversation frame on bare /workspace
  Explicit targets never redirect: /c/:id, /r/:id, /a/:agent, ?agent=, ?new=1, ?voice=1

/workspace/inbox  (route WorkspaceInbox, the same Portal.vue shell)
  stage branch: isInboxRoute && stage.state === 'ready'   (after rooms, before the conversation)
    failed / empty roster → falls through to the existing bare-stage copy
  PortalInbox  (props: threads=sidebarThreads, previews, threadsLoaded, threadsFailed, labels, isPlatform;
                asks/openAsks/asksLoaded/asksFailed/asksAbsent read from the clientPortal store)
    OverflowTabs  Action (needs) · Unread (came) · All          ?tab=&item= via router.replace
                  tablist-label="Inbox" (role=tablist, manual activation — §3g B6a); each
                  counter caps at 99+ (utils/tabTitle.js::capCount, the one cap every
                  Workspace counter uses) and the tab is NAMED with the full number
                  (badgeLabel from askBadgeTitle / unreadBadgeTitle — §3g A8c)
                  counters solid: needs = white on status-urgent-700, new = white on
                  action-primary-700 — the same two on the pinned row, the agent pills
                  (agent-ask-count / agent-unread-count), the chat rows (§3g A3b)
      layout (§3g A4): inboxLayout({width: useContainerWidth(root), allowance: Portal's
               inboxRailAllowance — the rail width its column has not grown into yet
               (target − measured; the rail enters from 0) —; an open rail with nothing
               selected is PortalRailPlaceholder (collapse control, open width),
               phoneViewport, prev}) → split ≥ 720 (16px hysteresis; w-96 list ≥ 1100) |
               stacked (list → pane + Back; no preview); data-layout on the root; a flip
               keeps an opened item and focuses its heading (stacked) / row (split)
      phone (§3g A5 / F4): an sm:hidden 44px Menu button (inbox-menu) emits open-menu →
               Portal's mobileNav = true; watch(route.fullPath) closes the drawer on ANY
               navigation (the pinned Inbox row is a router-link and left it open)
      history (§3g A6): stacked, an open PUSHES (the hardware Back returns to the list, focus on
               the row, via a routeItem watcher); split, it REPLACES. The pane's Back pops the
               entry our open pushed, else replaces the item away (a deep link never walks out)
      split: the tab's first row is a local PREVIEW — not ?item=, NOT a read, emitted as
               update:preview (§3g S5, T2); stacked: nothing selected
    actionItems(openAsks, now, sort)  Action's order is NEWEST by default (ent#856,
                               askRecencyCompare: created_at desc, ties on id desc); on the
                               sort switch, URGENCY (§3g C1, askUrgencyCompare): asks
                               expiring within 24h first (soonest first — the A10 badge is
                               the reason shown), then priority critical > high > medium > low
                               (unknown = medium), then the OLDEST first; ties on id.
                               See "Sort: Newest / Urgency" below
    agent facets (§3g C2)      Action only, when ≥ 1 agent is waiting (round 2: from one, so a
                               second agent's ask never pushes the list down): a second dense
                               OverflowTabs strip (inbox-agent-facets, tablist "Asks by
                               agent") — "All agents" (FROM_ALL) then each agent, most asks
                               first, with its count; the choice is ?from=<agent> (never
                               ?agent=, a stage key) → filterByAgent before stableRows; a new
                               ?from= is a new visit; it holds while the agent has asks or its
                               ended ask is selected (activeAgentFilter), then leaves the URL
                               — unless the reader's OWN answers emptied it: then it is kept
                               (keptFrom), with "Nothing is waiting on you from X." + "Show
                               all agents" (see "Answer, then next" below)
                               (its strip stays while it holds, even at zero asks); a tab
                               change drops it; choosing another agent closes an open ask
                               that is not theirs; counts are badgeVariant 'neutral' with a
                               badgeLabel ("Relay Bot, 2 asks"); the list head names the
                               filter ("3 asks from Relay Bot") since its chip can sit in More;
                               the strip keeps the order the visit first drew (an answered ask
                               moves a count, never a chip); a ?from= on another tab leaves the URL;
                               a ?from= the page OPENS with is kept even with nothing waiting (empty
                               state "Nothing is waiting on you from X." + "Show all agents"); one
                               answered down to nothing mid-visit clears, the head saying
                               "Nothing waiting from X · …"; arriving with a
                               ?from= while nothing holds focus focuses the list column
    stableRows(fresh, visit)   rows keep their place for one TAB VISIT (§3g S1): a row that leaves
                               stays as a ghost (chat drawn read, ask drawn ended); a poll never
                               re-sorts; a new row goes in before its nearest fresh neighbour; a
                               deleted chat drops. New visit = tab change, re-click, bulk read.
                               THE ONE EXCEPTION to principle 5: the reader's own answer in
                               Action removes its row (dropFromVisit) — "Answer, then next" below.
    selectedItem = the row, else resolveItem(key, threads/asks/previews) — never "Pick something"
                   for an old chat; on a phone a key that resolves to nothing goes Back
    PortalInboxList   bounded; the head counts LIVE rows in units — listHeadLabel: "21 asks",
                      "15 chats · 70 new", "3 chats · 2 asks", "All caught up" (§3g A8 / D-1);
                      rows are <button>s; outcome pill done / failed (icon + label)
                      every tab pages (§3g SM / C4, pageWindow): 50 rows, then "Showing 50 of
                      212" (tabular-nums) + a secondary "Show more" (+50, focus to the first new
                      row); the limit resets on a tab change, never on a poll; a selected row past
                      the window widens it (a ?item= at row 72 shows 72). Not virtualisation.
                      All's footer (§3g D-4b, allFooterNotes): "Answered, expired and cancelled
                      asks drop off after 7 days."; "Showing your first 200 asks: the ones waiting longest come first." when the
                      asks read hit its cap (T16; server total is #3059). (The "Rooms aren't in
                      the Inbox yet" note is gone since trinity-enterprise#959.) Empty All: "No chats or asks yet"
                      + a New chat link (/workspace?new=1)
                      ask rows (§3g A10, portalAskUrgency.js): kind by SHAPE in gray
                      (shield-check / question-mark-circle / bell, kind sr-only); no
                      "Waiting on you"; Critical (danger) / High (urgent) only; "Expires
                      in 18m" (warning, < 1h) / "Expires in 5h" (neutral, 1–24h), absolute
                      + zone on hover; ≤ 2 badges; a 30 s clock only while such a row exists;
                      a pending row with none of those carries one neutral "Unanswered"
                      badge (#4229) so the badge line is never empty and the ended badge
                      (Answered · you / Expired / …) replaces it in place — a row is one
                      height in every state, nothing below it moves on answer;
                      an alert the agent raised again (trinity-enterprise#1367) carries
                      "Raised N times · first raised 3d ago" on its OWN line under the
                      badge row (workspaceRaisedText), never a badge inside it: beside a
                      priority and an expiry badge it wrapped and the row grew, so a
                      re-raised row is one height whatever badges it carries and a row
                      with no raise has no such line; it stands in the place of the
                      "Replaces …" badge (the open card keeps both lines); the count and
                      the date go to whoever the alert reaches, the replaced ask is named
                      only to a viewer who could already see it
                      a row being crossed off (prop `crossing`: key → done | leaving) is
                      li.grid > div.min-h-0 > div.pb-1 > button: `done` only marks it
                      (data-crossing); `leaving` adds grid-rows-[0fr] opacity-0 +
                      overflow-hidden on the wrapper, `inert` and aria-hidden — the row's
                      height collapses over 200 ms ease-out and the rows below follow it
                      (no FLIP, no <TransitionGroup>: nothing else in the list animates);
                      motion-reduce:transition-none + motion-reduce:duration-0. The gap
                      between rows is that pb-1 (not space-y), so it collapses too
    PortalInboxPane
      ask   → <PortalAsks :ask-ids="[id]" testid-prefix="inbox-ask" :notify-answered :hold-ms>
              → store.answerAsk → asks/router
              the card (§3g L6, every surface): a pick focuses the note (not on a coarse
              pointer) so Enter sends; a question's options are quick picks that FILL the
              answer (questionQuickPicks, ≤ 500 chars) and never send; the badge is
              workspaceAskBadge (queueSyncBadge minus "Unconfirmed"); after Send focus
              lands on the answered card (tabindex=-1, focus ring); a submit while one is
              in flight is dropped; the pane passes show-urgency (priority + expiry
              badges in the card header, portalAskUrgency's row rule, 30 s clock) and
              agent-label ("<display name> recommends"); order inside the card: body
              (PortalMarkdown) → QueueProposal (a gated-skill approval: GatedSkillRequest,
              ent#755, skill-gate.md §7; every row uncapped when the viewer's answer runs
              it with owner-level access; a workflow run's approval / stop request,
              `proposal.kind ∈ {workflow_approval, workflow_stop}` (trinity-enterprise#1749,
              utils/workflowRequest.js): the rows behind a closed "Details", options read
              with a capital — the value sent stays the option — and "Open the run" to
              the run page only for a platform role above `user` (the run route checks
              `workflow_runs`; the card reads no operator store, #837); only a run-page-shaped path is linked;
              an answer the viewer may not give (a run's starter, when the step it releases
              cannot be undone) arrives as the card's per-viewer `not_approvable`
              (`{text, options}`, `ask_service.withheld_answer` over a provider the raising
              family registers; never written on the row, so no other addressee reads it):
              the card shows `text` before any button and drops those options
              (`utils/operatorQueue.js::notApprovable` / `answerableChips`, shared with the
              operator queue card, item detail and `/m`); the server still refuses the answer) → the approval-run notice (`approval_run`,
              trinity-enterprise#1437: who it runs as, where it came from, where the
              reply goes; operating-room.md) → QueueBrief lead (Why now → "{agent}
              recommends") → options (stacked with an impact hint when the brief has one)
              → answer row → QueueBrief fallback ("If you don't answer by …") — the brief
              is the E2 seam, fixture-tested; L8 supplies it
            → <PortalAskContext :ask> BELOW the card (§3g L7, E1; the card's thread link
              is off in the pane — "Open the conversation" lives here): store.fetchAskContext
              (RETHROWS) → GET /asks/{id}/context; skeleton → LoadFailed dense (retry) in
              its slot, the controls above never depend on it (a failed read still offers
              "Open the conversation" → the ask's own chat, for an in-turn ask only); the skeleton is the smallest
              loaded shape (4 lines, chrome fill); meta line askContextMeta ("Asked 8m ago
              during a scheduled run · started 09:00" — the clock for a schedule/manual run
              only; expiry and priority are on the card); Where it came from (a chat turn's verified
              thread: its title — "Main" for Main — + "Filed in your Main chat" when the
              ask was filed elsewhere, the 3 messages before the ask, Open “<chat>” →
              ?anchor=m:<last>; else, for an in-turn ask, "Filed in …" → the chat; a
              background ask has no origin section) → Delivered in
              that chat (verified only, fetchSessionDeliverablesStrict → ?anchor=d:<id>,
              read BEFORE the context paints; a failed read is LoadFailed dense with its own
              retry) → Your recent answers (a gate ask's entry adds its request
              line, `request` — every gate ask on an agent shares a title, trinity#3524)
              An ask the viewer answered says which answer: the projection's `answer` /
              `answer_note` (only for `ended_by = you`) → "You approved" / "You rejected" /
              "You answered “…”" + "Your note: “…”" on the card (`workspaceOwnAnswer`), and
              "Approved · you" / "Rejected · you" on an approval's row
      chat  → store.fetchHistory(agent, id, {limit: 50})  render from first_unread_message_id
              store.fetchSessionDeliverablesStrict → ReportRenderer (+ ReportSummary fallback)
                                               a failed read is LoadFailed, never "no deliverables"
              grouped by paneRuns (§3g A13): one 12.5px header per run of one sender (a
              system line, or a gap > 10 min, starts a new run), relative time with the
              absolute on hover; the chat's own bubbles (user accent bubble; PortalAvatar +
              PortalAgentBubble); system lines in meta ink; body capped at --ws-message-max
              at most PANE_TAIL (5) messages from there (§3g S2); the hidden ARRIVALS are said:
              "N earlier arrivals — Open in chat" (also when the first unread is outside the 50)
              markRead('thread', id)           a function prop; called when readIntent (a click, or
                                               the initial ?item=) === the pane's rendered(key):
                                               history + deliverables + every payload settled OK
                                               (§3g S5). A failed payload leaves it unread; a false
                                               result is inbox-pane-read-error; "Mark read" (n>0)
                                               reads on demand. The row stays, drawn read, for
                                               the tab visit
              header (§3g L5), never wrapping: split [title flex-1 truncate] … [Mark read]
                [Reply][Open in chat] — volatile actions leftmost; stacked [Back][title] …
                [Open in chat][More ▾ → Mark read · Reply] (a disclosure: Esc returns focus),
                and the Inbox's title, subtitle and tabs are hidden over the pane
              ask header (#3714): split [title] … [Open in chat] when a chat turn raised it;
                stacked [Back][title] … [Open in chat] — no More (never an empty menu);
                a background ask: no actions (the header keeps its reserved height)
              ask's Open in chat → portalInbox.askOriginThread(item) → askThreadLink(item.ask)
                             → $emit('open-thread', {id: chat_id, agent_name}) — the card's
                               own path → Portal.openNewThread (lands at the chat's bottom)
              Open in chat → /workspace/c/:id?anchor=m:<first_unread> | d:<report>
                             → PortalConversation + composables/useConversationAnchor.js
                               (data-message-id / data-report-id, useStickToBottom.detach(),
                                not found → bottom + "That message is further up"; key stripped)
              Reply in chat → the same, then focusConversationComposer() (A2: no composer in the pane)
              Reply on one message (each agent bubble's own action, ent#738 — PortalAgentBubble
                             reply-label "Reply to this message in the chat", Copy's place)
                             → $emit('reply', ?anchor=m:<id>, {sessionId, messageId, excerpt})
                             → replyInChat: the chat at that message + the "replying to" chip
    In the chat itself (ent#738) — the second door to the same target:
      every PERSISTED agent message (id && currentSessionId) carries Reply in its action row,
      Copy · Reply · thumbs (one recipe, ACTION_BUTTON; disabled in place during a voice call)
      → PortalConversation emit('reply', {sessionId: currentSessionId, messageId, excerpt})
        — currentSessionId, never the prop: a URL with no :sessionId resolves the chat inside
      → Portal.setReplyTarget (messageId guard) → replyTarget → the composer chip, which
        describes the textarea (aria-describedby); the composer is focused inside the tap
      Esc in the composer → resolveComposerKey(hasReply = chip on screen && !defaultPrevented)
        → 'drop-reply' (preventDefault, so the turn-cancel listener yields) — innermost first:
        an open typeahead takes the first Esc; with no chip, Esc reaches the turn
      × on the chip → reply-done + the caret back in the composer; Escape with focus on the ×
        → the chip's own @keydown.esc does the same (preventDefault — never the turn)
      cleared on leaving the chat: watch(route sessionId) and watch(convKey) (a New chat or an
        agent switch on a URL that does not name the chat); the Inbox path survives its own
        navigation because the /c/:id handler sets pendingSession in the remounting tick
              Open canvas  → shown when inboxCanvasCount({tabs: railTabs, canvases: the rail feed
                             store, agent}) > 0 — thread items only (#3714); split: leftmost of
                             the actions; stacked: in More → open-canvas → openRailOn('canvas')
                             (§3g C10)
    Mark N chats read (ghost; Unread + All only — §3g A9) → k > 1: ConfirmDialog (variant info,
      confirm-variant primary, Cancel focused, "M new messages across N chats will be marked read. You can't undo
      this.") | k = 1: direct → Promise.allSettled(props.markRead per chat — S4 rollback each)
      → all true: toast "Marked N chats read" + a new tab visit | any false: InlineError "N failed"
  inboxSelection (?item= || the Inbox's preview) → activeAgent (never activeAgentName) → the rail follows it

Counts (one projection)
  Needs me  = store.askCount                    (= openAsks.length)
  Came back = totalUnread(sidebarThreads)       (= the sidebar's own sum = the tab title's)
  pinned PortalInboxRow in PortalSidebar carries both (sidebar-ask-count, sidebar-unread-count),
  white on a 700 ground, tabular-nums, capped by capCount; the row is NAMED once —
  inboxRowLabel({needs, came}) → "Inbox, 2 asks are waiting on your answer, 5 new you haven't
  read" — and both badges are aria-hidden (§3g B6b)
```

Key sites: `Portal.vue:2224` (landing target read before the first await),
`Portal.vue:929` (`inboxBranchVisible`), `portalInbox.js:52` (`inboxLandingTarget`),
`portalInbox.js:169` (`inboxCounts`), `stores/clientPortal.js:1468` (`fetchChatState`),
`stores/clientPortal.js:1511` (`markChatReadStrict`).

## Backend Layer

```
GET /api/enterprise/client-portal/chat-state?previews=true      (only while the Inbox is mounted)
  chat_previews.get_chat_state_with_previews(email, is_platform)
    db.unread_arrivals_with_latest(email)       ONE statement over _UNREAD_ARRIVALS
      arm (i)  assistant messages in my chats, after the cursor / baseline
      arm (ii) agent_reports addressed_to_email = me, stamped to a session I own, after the cursor
      → {sid: (n, latest, first_unread_message_id)}
    service.get_chat_state(email, unread={sid: n})   same counts, same instant
    attach latest{kind,id,at,excerpt,outcome} for roster agents, ≤100
      excerpt: credential-sanitised, markdown-stripped, ≤160; a deliverable's excerpt = its title
      response_model_exclude_none → no preview = keys absent; roster read failure → raises (fail loud)

GET /api/enterprise/client-portal/asks/{item_id}/context        (PR A2 §3g L7 — one per selected ask)
  rate_limiter.enforce("portal_ask_context:{email}", 120, 60)
  asks/service.get_ask_context(item_id, email, is_platform)
    _owned_ask(strict=True)   lookup + addressee + _VISIBLE_KINDS + roster → uniform 404;
                              roster outage → AsksUnavailable → 503 (answer_ask shares it, non-strict)
    _validated_run            db.get_execution(row.execution_id — AGENT-written): same agent AND
                              started_at ≤ created_at ≤ (completed_at|now)+300s (parsed) AND
                              a schedule run, or the viewer's own (email / a thread they hold) — manual too
    _run_view                 kind + label (schedule NAME for platform only, T12) + started_at
    _origin                   the run's portal thread if get_portal_session(chat, agent, email):
                              get_portal_messages(limit=3, before=created_at) → _arrival_excerpt(280);
                              else the ask's own chat (workspace_session_id), no excerpt
    _recent_answers           the viewer's own 3 newest answered asks from this agent (7 days)
  → WorkspaceAskContext (asks/models.py): no cost, no execution_id; any read failure → 503

Where arrivals come from
  a turn's reply / an agent-started message         → enterprise_portal_messages (role=assistant)
  a delivered run (portal turn, delivery schedule)  → channel_completion_report → source="completion:done|failed"
  an addressed report                               → report_service.resolve_report_session
                                                       addressee's in-flight chat, else their Main (+ touch, added=0)
```

Key sites: `client_portal/db.py:1131` (`_UNREAD_ARRIVALS`), `client_portal/db.py:1224`
(`unread_arrivals_with_latest`), `client_portal/chat_previews.py:114`
(`get_chat_state_with_previews`), `chat_previews.py:62` (`_arrival_excerpt`),
`services/report_service.py:83` (`resolve_report_session`), `report_service.py:147`
(`touch_report_session`, called after the insert at `routers/reports.py:255`).

Database operations: reads only on the Inbox path (`enterprise_portal_messages`,
`agent_reports`, `enterprise_portal_sessions`, `enterprise_portal_chat_state`). No new
table, no migration. The report publish may mint the addressee's Main
(`ensure_main_session`, race-safe by the partial unique index) and touch it with `added=0`.

## Side Effects

- Opening a chat row advances the existing #557 read cursor (`POST /chat-state/thread/{id}/read`);
  Mark all read does the same per unread chat.
- Answering an ask in the pane goes through the one end sink (`asks/router` → `ask_service`),
  which wakes the parked agent exactly as an answer anywhere else does.
- The agent's own addressed report publish may mint and touch the addressee's Main, so the
  sidebar, the tab title and the Inbox count it. No WebSocket event is added.

## Why it is shaped this way

- **One unread model.** The unit of Unread is a chat and "read" is the existing #557
  cursor. Per-item read rows would pile up against `MAX_CHAT_STATE_ROWS` (where
  `mark_chat_read` silently no-ops) and would be a second cursor the agent row must
  also count.
- **Runs need no source of their own.** Every terminal of a portal-stamped background run
  already arrives as an assistant message ("**Finished**" / "**Didn't finish**"). The
  Inbox reads no executions. Only runs **addressed into the Workspace** arrive (A8).
- **The outcome pill is a platform marker.** `source="completion:*"` is written by the
  completion writer from the same status that picks its wording. Parsing the body would
  make the pill agent-writable. The marker also takes the row out of the typed window, so
  the agent's next turn is told `[Background task report: …]` (resumed or cold), and the
  row is never the resumed-turn cursor.
- **Counts and previews from one statement**, so the number on a row and its excerpt can
  never disagree mid-poll.
- **Sidebar parity by construction.** The Inbox reads `sidebarThreads`, the projection the
  sidebar sums, and the report stamp touches Main so no thread with an arrival is hidden
  by that projection.
- **Honest states.** Asks and threads each carry loaded/failed verdicts; the empty copy is
  shown only after a successful read, a failed first read shows a retry, and a failed
  refresh keeps the list with a stale banner.

## Error Handling

| Case | Behaviour |
|---|---|
| Asks read 5xx / network, no data yet | Action shows `LoadFailed` with a retry |
| Asks read fails after a good load | list kept, stale banner (`staleBannerMessage`) |
| Asks read fails, on All (§3g S3 / A11) | All waits on the chats only: its chats render, and `inbox-asks-stale` sits above them — "Couldn't load your asks — the chats below are current." with no ask data yet, the stale-refresh line otherwise. Never `LoadFailed` over chats that loaded |
| Asks 404/403 (not served) | `asksAbsent` counts as a verdict, so Action resolves to its empty state instead of a skeleton forever |
| Sessions or previews read fails, no data yet | Unread/All `LoadFailed` |
| Sessions or previews read fails after a good load | list kept, stale banner |
| Roster unreadable during `?previews=true` | 5xx (fail loud), never a 200 with previews dropped |
| Deliverables read fails in the pane | `LoadFailed` in the pane, never "no deliverables" |
| A room's read fails in the pane (trinity-enterprise#959) | `inbox-pane-room-failed` (`LoadFailed`, retry); no `rendered`, so the room is not read and keeps its count |
| A room the pane cannot read to its end (trinity-enterprise#959) | past ten pages, or a read that runs dry before the room's `message_count`: `inbox-pane-room-partial` ("too long to show here … open it"), no `rendered`, the room stays unread; the header's Mark read still clears it on purpose |
| The open room fails to load, or has not loaded all of itself yet (trinity-enterprise#959) | `PortalRoom` emits no `read` until its transcript reaches the room's `message_count`; opening a room from the sidebar writes no read of its own |
| Mark all read partly fails | `InlineError` naming the failed count; those rows keep "N new" |
| A single read write fails (any of `Portal.vue::markRead`'s 7 callers) | the optimistic zero is rolled back — only while the entry is still the one that call wrote (`portalUtils.optimisticRead` / `rollbackRead`, compared via `toRaw`) — and the call resolves `false`; it never rejects (§3g S4) |
| First unread message outside the 50-message window | "N earlier arrivals — Open in chat" |
| `?anchor=` target not found | bottom of the chat + "That message is further up"; key stripped |
| Roster error / empty roster on `/workspace/inbox` | the existing bare-stage copy, not the Inbox |

## Security Considerations

- **Scoping.** Both arms read only the caller's own rows (`m.client_email = :email`;
  `s.client_email = :email AND r.addressed_to_email = :email`); previews attach only for
  agents on `roster_agent_names(email, include_owned=is_platform)`.
- **No cost, no execution id** in any new projection (`PortalChatArrival` has neither;
  pinned by a test that walks the payload). The pane renders neither.
- **Excerpts** are credential-sanitised before markdown stripping and rendered by text
  interpolation; pane messages go through `PortalMarkdown` (DOMPurify).
- **Report stamp.** Only the agent's own publish (`current_user.agent_name == name`) may
  be placed at all (the addressee's in-flight chat, else their Main); a human sharer's
  publish is `NULL`, even when it quotes the addressee's live turn, so a sharer cannot push a badge into another person's Inbox. The
  addressee is roster-validated (`include_owned=False`) and the report route is rate-limited.
- **URL params.** `?tab=` is allowlisted; `?item=` resolves only against the viewer's loaded
  items; `?anchor=` compares `dataset` values in JS, never builds a selector.
- Asks keep the uniform 404 of `answer_ask` (Invariant #8); no new per-item endpoint.
- **Rooms** (trinity-enterprise#959): membership is the grant on every surface — the count, the
  preview, the stored row and the cursor write all go through the reader's own active participant
  row in their credential's identity space, and a participant who left is not a member. See
  *Rooms* → **Access** below for the rule and the tests that pin it.

## Known properties

- A viewer who has never read anything has no baseline, so nothing counts for them (#557).
- An owner is never the addressee of an ask or a report (`include_owned=False`), so their
  Action is empty and its empty state links to Operations (A9).
- Archived chats stay in Unread.
- Rooms are in Unread and All for their members (trinity-enterprise#959, *Rooms* below).

## Files

| Layer | File | Role |
|---|---|---|
| Backend | `src/backend/client_portal/db.py` | `_UNREAD_ARRIVALS` (two arms), `count_unread_by_session`, `unread_arrivals_with_latest` |
| Backend | `src/backend/client_portal/chat_previews.py` | `get_chat_state_with_previews`, `_arrival_excerpt`, `_outcome`; `MAX_PREVIEWS = 100` |
| Backend | `src/backend/client_portal/service.py` | `get_chat_state(email, unread=None)` — the optional precomputed map only |
| Backend | `src/backend/client_portal/router.py` | `GET /chat-state?previews=` (`response_model_exclude_none`) |
| Backend | `src/backend/client_portal/models.py` | `PortalChatArrival` (no `cost`), `PortalChatStateEntry.latest` / `first_unread_message_id` |
| Backend | `src/backend/client_portal/asks/service.py`, `asks/router.py`, `asks/models.py` | `_owned_ask`, `get_ask_context` (+ `_validated_run`, `_run_view`, `_origin`, `_recent_answers`); `GET /asks/{id}/context`; `WorkspaceAskContext` (PR A2 §3g L7) |
| Backend | `src/backend/services/channel_completion_report.py` | `source="completion:done" \| "completion:failed"` on the portal message |
| Backend | `src/backend/services/report_service.py`, `src/backend/routers/reports.py` | `resolve_report_session` — the addressee's in-flight chat, else (agent's own publish only) their Main; `touch_report_session` after the insert |
| Frontend | `src/frontend/src/router/index.js` | route `WorkspaceInbox` `/workspace/inbox` |
| Frontend | `src/frontend/src/components/portal/portalInbox.js` | every pure rule: landing, builders, counts, keys, `sidebarThreadsOf`, selection/hold |
| Frontend | `src/frontend/src/components/portal/PortalInbox.vue`, `PortalInboxList.vue`, `PortalInboxPane.vue`, `PortalInboxRow.vue` | container, list, pane, pinned sidebar row |
| Frontend | `src/frontend/src/views/Portal.vue` | stage branch, landing replace, `threadsLoaded`, `chatPreviews`, `replyInChat`, `setReplyTarget` + the `convKey` clear (ent#738) |
| Frontend | `src/frontend/src/components/portal/PortalAgentBubble.vue` | the message action row — Copy · Reply (`replyLabel` / `replyDisabled` / `reply`, ent#738) · slot, one `ACTION_BUTTON` recipe |
| Frontend | `src/frontend/src/components/portal/PortalSidebar.vue`, `portalUtils.js` | pinned row mount, `WORKSPACE_INBOX`, "new" wording (`unreadBadgeTitle`) |
| Frontend | `src/frontend/src/components/portal/PortalAsks.vue` | `askIds`, `testidPrefix`, `threadLink`; PR A2: pick → note focus, question quick picks, `workspaceAskBadge`, focus after Send, the QueueBrief seam and stacked impact options |
| Frontend | `src/frontend/src/components/operator/QueueBrief.vue`, `src/frontend/src/utils/operatorQueue.js` | the brief seam (`part` lead / fallback); `briefOf`, `briefImpactFor`, `ifNoAnswerLabel`, `workspaceAskBadge`, `questionQuickPicks` |
| Frontend | `src/frontend/src/components/portal/PortalAskContext.vue`, `portalAskUrgency.js` | the ask's context below the card; `askContextMeta` |
| Frontend | `src/frontend/src/components/portal/PortalConversation.vue`, `PortalDeliverables.vue`, `composables/useConversationAnchor.js`, `composables/useStickToBottom.js` | anchors (`data-message-id`, `data-report-id`, `loaded`, `detach()`) |
| Frontend | `src/frontend/src/stores/clientPortal.js` | `fetchChatState({previews})`, `markChatReadStrict`, `fetchSessionDeliverablesStrict`, `asksAbsent` |
| Backend | `src/backend/client_portal/db.py`, `service.py`, `chat_previews.py`, `router.py`, `portal_auth.py` | ent#959: `unread_room_arrivals`, `get_chat_state(room_reader=…)`, `room_reader_of`, room previews, `PortalPrincipal.username` |
| Backend | `src/backend/shared_sessions/service.py` | ent#959: `list_rooms` marks each room `member` |
| Frontend | `src/frontend/src/components/portal/PortalInboxRoomCard.vue`, `PortalRoom.vue` | ent#959: a room in the pane; the open room's `read` |

## Testing

**Prerequisites:** backend unit env (real SQLite); `src/frontend` with `npm ci`; for e2e a
live stack with an admin whose email is on at least one agent's roster.

**Test steps (manual):** sign in → lands on `/workspace/inbox`; the pinned row's two counts
equal the agent rows; answer an ask in the pane → its row shows the ended badge for a beat, the
next ask opens and the row collapses out of Action (it is in All, drawn ended, where it does
not move); answer the last one → "All caught up"; open an Unread chat → the pane shows the arrivals, the badge clears in the sidebar
too; a deliverable renders through `ReportRenderer`; `?agent=X` and `?new=1` still win;
375 px and both themes.

**Edge cases:** first-ever viewer (no baseline, nothing counts); archived chat with arrivals;
an ask that ends while selected; a deep-linked `?item=`; previews read failing mid-session.

**Status:** ✅ unit + mount + property tests green; verified in a real browser (both themes,
1280/375) and on a live stack without an agent container. ⚠️ No real agent turn exercised
(no LLM key in verification).

| Test | Covers |
|---|---|
| `tests/unit/test_ent610_inbox.py` | D3 deliverable arm, D4 report stamp, completion `source` marker, previews (property n == count, latest iff n > 0, no `cost`, off-roster, excerpt redaction, outcome only from the marker), the router flag |
| `tests/unit/test_ent557_unread_never_opened_chat.py`, `test_ent359_portal_chat_state.py`, `test_ent365_report_audience.py`, `test_ent457_portal_completion_report.py` | updated fixtures / retargets for the arm and the stamp |
| `src/frontend/tests/unit/portalInbox.spec.js` | pure rules + the seeded count-parity property |
| `tests/unit/test_ent959_room_unread.py` | ent#959: agent messages after the room cursor count, own/system lines never; the baseline for a never-opened room; a non-member (cursor row, other identity space, departed, no reader) gets NO entry and no preview; an admin keeps their own starred non-member row at 0; the read write moves a room cursor only for an active member (unknown and unauthorized answer alike); a removed agent can no longer fetch, list or post into the room; the platform door carries its username to the room reader; `member` on the rooms list |
| `src/frontend/tests/unit/portalInboxRooms.spec.js`, `portalInboxRooms.mount.spec.js`, `portalInboxRoomsShell.mount.spec.js` | ent#959: member rooms in Unread / All, non-member rooms never drawn or fetched, the pane reads the room after render, `roomTranscriptComplete`, a room past the page bound or short of its count stays partial and unread, the room view reads a multi-page room only once all of it is loaded and never on a failed open, opening a room from the sidebar writes no read, Mark all read by kind, the footer note gone, the count-parity property with rooms, the open room's `read` through the shell |
| `src/frontend/tests/unit/portalInboxStore.spec.js` | `fetchChatState({previews})`, `markChatReadStrict` |
| `src/frontend/tests/unit/portalInbox.mount.spec.js` (answer, then next) | the beat → advance → collapse → drop sequence with its states and classes; next below / above; `?sort=` and `?from=` order; the kept filter; "All caught up" with and without ended rows, and its next action per session; ended rows skipped and a far row scrolled to; a failed answer (409, 403), four poll endings and Dismiss move nothing; reduced motion; All (the row stays, the selection moves); an ask that is not a row; a confirm after the reader moved on; double and stale confirms; a new visit mid-sequence; no timer after unmount; gate / "Got it" / credential; the 300 ms guard; stacked history, last ask and focus. 46 call-site mutations across this change, all red |
| `src/frontend/tests/unit/reraisedAlert.mount.spec.js` | trinity-enterprise#1367: the raised line on its own row under the badges, in the place of "Replaces"; the ask card's line, the urgency order on the first raise and Newest on the latest |
| `src/frontend/tests/unit/portalInboxRowHeight.mount.spec.js` | #4229 one badge per state; the crossing row's `done` / `leaving` arms, the clip only while leaving, both reduced-motion classes, the gap inside the track |
| `src/frontend/tests/unit/portalAskWakePending.mount.spec.js` | the "Agent not yet woken" line; #4502: "Sent." for a stopped or missing agent from a roster re-read after the answer, the sentence kept for a running one, "Sent." only when the re-read fails (resolves without a verdict, or throws) or does not answer in 1.5 s, nothing drawn while it is out, no read without a wake, no "Sent" line and no read when a surface takes the answer over or the card is gone, the hook on the success path only |
| `src/frontend/tests/unit/portalRosterRefreshVerdict.spec.js` | #4502: `refreshRoster()` resolves `true` only for a read that succeeded; a failed quiet refresh keeps the last roster and reports nothing |
| `src/frontend/tests/unit/portalChatTileConfirmation.mount.spec.js` | through the real chat tile: an answer turns the tile into its history row, no "Sent" line and no "is picking this up", agent running or stopped, and no roster read |
| `src/frontend/tests/unit/portalInbox.mount.spec.js` | honest states, mark-read once, answer via store, Mark all read (Unread/All only, confirm for k>1 with Cancel focused, k=1 direct, success toast + new visit, partial failure), phone Back + focus; §3g S1 rows keep their place (A1 click-then-read, A7 answer on All, A12 poll ghosts + "All caught up"), a deleted open chat goes Back on phone; §3g S5 read after render (payloads awaited, a failed payload stays unread + Mark read, preview not in the URL, deep link reads, a false write shows the error) |
| `src/frontend/tests/unit/portalInboxShell.mount.spec.js` | the stage chain (roster error, empty roster, no `PortalConversation`), selection never writes `activeAgentName`; ent#738: `reply` → the target, the `messageId` guard, cleared on leaving (and back), cleared on a New chat from a URL that does not name the chat, the Inbox path keeps its target |
| `src/frontend/tests/unit/portalInChatReply.mount.spec.js` | ent#738: Reply only on persisted agent messages; the payload names the RESOLVED chat; focus in the tap; the chip + `aria-describedby`; the send carries the id and the sent bubble shows the quote; × returns focus; disabled during a call; Esc innermost first (typeahead, chip, turn — with a positive control), a hidden target never eats the turn's Esc, a claimed Esc is left alone; the bubble's row order and shared recipe; the pane's Reply still opens the chat at the message. 18 call-site mutations, all red |
| `src/frontend/tests/unit/portalSidebarInboxRow.spec.js` | the pinned row's counts and link |
| `src/frontend/tests/unit/portalAsksTestidPrefix.mount.spec.js` | default ids unchanged, prefix over every id, disjoint id sets |
| `src/frontend/tests/unit/portalConversationAnchor.mount.spec.js`, `stickToBottom.spec.js` | `?anchor=` found / missing / one-shot, `detach()` |
| `tests/unit/test_3524_gate_approval_card.py` | trinity#3524: the viewer's own answer and note on the projection (never someone else's), a gate answer's request line |
| `src/frontend/tests/unit/gateAnsweredVerdict3524.mount.spec.js` | trinity#3524: the verdict and note on the card, the row's verdict, "1 minute ago" |
| `tests/unit/test_ent610_ask_context.py` | PR A2 §3g L7: origin only from a verified thread, run gates (agent, live window, audience), schedule name for platform only, recent answers, no `cost`/`execution_id`, one 404 body, 503 on a roster outage, the `# mcp:` header |
| `src/frontend/tests/unit/portalAskAnswerFlow.mount.spec.js`, `queueBrief.mount.spec.js`, `portalAskContext.mount.spec.js` | PR A2: B2/B3/B5 + focus after Send; the brief seam order, impact hints, XSS; the context below the card, its states, anchors |
| `src/frontend/tests/unit/portalInboxActionSort.spec.js`, `portalInboxAgentFilter.spec.js`, `portalChatAsksElsewhere.spec.js` | PR A2: C1 urgency order, C2 `?from=` facets (+ mount cases in `portalInbox.mount.spec.js`), B1 a client's link to the Inbox |
| `src/frontend/tests/unit/portalInboxSort.spec.js` (+ the ent#856 block in `portalInbox.mount.spec.js`, the T3 case in `portalRailAsks.spec.js`) | ent#856: Newest default and its total order, Urgency = C1 unchanged, `?sort=` / memory / default precedence, identity-keyed fail-open storage, `?from=` + paging in both orders; mounted: the control on Action only, replace not push, stray/unknown `?sort=` stripped, a sort change is a new visit, the marks in both orders, one head-line box |
| `src/frontend/e2e/workspace-inbox.spec.js` (`@smoke`) | landing, the pinned row, explicit targets still win |
| `src/frontend/e2e/workspace-rail-reserved.spec.js`, `e2e/contrast-ratchet.spec.js` | retargeted to `?agent=` / `?new=1`; `/workspace/inbox` held at zero contrast failures |

## Sort: Newest / Urgency (trinity-enterprise#856)

Action opens **Newest first** — an inbox reads newest first (operator ruling
2026-10-09) — and the §3g C1 urgency order is one switch away, unchanged.

```
PortalInbox.vue
  sort = inboxSortFor(tab, route.query.sort, storedSort)       portalInbox.js (pure)
         ?sort= (newest|urgency)  →  this viewer's memory  →  'newest'
         null on Unread / All (T1: they are recency already)
  actionBase = actionItems(openAsks, now, sort)                 askRecencyCompare | askUrgencyCompare
  visitKey   = tab | from | sort                                a change = a new stableRows visit
  onSort(v)  → storedSort + saveInboxSort(storage, viewer, v)   'trinity-workspace-inbox-sort:<viewer>'
             → replaceQuery({ sort: v })                        replace, never a history entry
  watch: ?sort= off Action, or not one of the two → replaceQuery({ sort: undefined })
  <PortalInboxList> #head-end → <BaseSelect variant="ghost" aria-label="Sort asks"> Newest | Urgency
```

- **Precedence**: the URL, then the memory, then Newest. A link carrying
  `?sort=` shows that order without overwriting the reader's memory; a change on
  the control writes both. The memory is keyed by the viewer bucket the column
  widths use (`useColumnResize.resolveLayoutIdentity`), so a second person on
  the same browser starts at Newest; a storage that is absent or throws costs
  the memory and nothing else.
- **Holds still**: the sort is part of the visit key, so the click re-sorts the
  rows once and the visit then holds as on a tab change — a poll that raises a
  priority does not move a row until the reader asks.
- **The control**: a `BaseSelect variant="ghost"` beside the total in the list's
  head line, Action only. That line is one fixed 44px box (the ghost select's own
  height) on every tab and in every state — the loading reserve draws the same
  box — so switching tab or sort, or data landing, moves nothing. The native
  select carries keyboard operation and the phone picker.
- **`?from=` and paging** filter and page the sorted list, so both work the same
  in either order; the row marks that say why an ask is urgent (priority,
  "Expires in …") render in both.
- **The rail's Asks tab** lists Action's DEFAULT order (`INBOX_SORT_DEFAULT`,
  passed explicitly, T3); it has no control and does not read the memory.
- **An alert raised again (trinity-enterprise#1367)**: the urgency order reads
  its FIRST raise (`queueWaitingSince`), so a standing condition leads its
  priority; Newest keeps `created_at`, its latest raise, and the row's time
  label is the latest raise too.
- **Left as is, recorded in §5.40**: the operator queue's Open tab keeps its own
  triage order (T2); the unknown-priority and expiry splits between the two
  surfaces, and the server-newest vs client-oldest direction within a priority,
  are T5 (iii being a public bug for handoff).

## Rooms (trinity-enterprise#959)

A room — a chat with more than one agent — is a chat row in Unread and All.

```
GET /api/rooms            shared_sessions/service.list_rooms → each row carries `member`
                          (the caller has an active participant row; an admin lists every room)
GET /client-portal/chat-state[?previews=true]
  router.portal_chat_state → service.room_reader_of(principal)
                               platform session → ("user", username)   (PortalPrincipal.username)
                               Workspace session → ("workspace_user", email)
                               neither → None: no room is counted (fail closed)
    → service.get_chat_state(email, room_reader=…)       room entries' `unread`, plus
                                                         cursorless member rooms (ent#557 baseline)
    → chat_previews: room entries also get `latest` + `first_unread_message_id`
      db.unread_room_arrivals(email, kind, identity)     ONE statement: agent messages after the
                                                         `chat_kind='room'` cursor (or the baseline),
                                                         JOINed through the viewer's own active
                                                         participant row — membership is the grant
portalInbox.js
  isMemberRoom(t)          t.is_room && t.member === true — anything else is never a row
  roomItem(t, previews)    key room:<id>, type 'room', agent_names, n, latest (previews['room:<id>'])
  unreadItems / allItems   member rooms beside chats, ordered by latest arrival; isChatItem counts
                           a room as a chat in the head line and in Mark all read
  resolveItem('room:<id>') member rooms only — a deep link to another room resolves to nothing
  openInChatTarget(room)   /workspace/r/<id>
  roomPaneMessages / paneRuns   the room transcript in the pane's shape; a run is one SENDER
PortalInboxRoomCard.vue    store.fetchRoom(id, since) (GET /api/rooms/{id}, uniform 404 for a non-member),
                           paged until what is held reaches the response's `message_count`
                           (roomTranscriptComplete), at most 10 pages
                           → complete: the new messages → `rendered` → the container's markRead('room', id)
                           → short of it: "too long to show here", no `rendered`, stays unread
PortalRoom.vue             owes a `read` on a full load and when an agent message arrives, and
                           emits it once its transcript reaches `message_count` (the 3 s poll
                           brings the rest of a long room, a closed one included); Portal.vue → markRead('room', id), so
                           the open room never badges. openRoom (the sidebar) writes no read itself.
POST /client-portal/chat-state/room/{id}/read
                           service.mark_chat_read(…, room_reader=room_reader_of(principal)):
                           writes only for an active participant; otherwise the same 204, no write
```

- **What is new**: an agent's message after the cursor. The viewer's own messages and the
  room's system lines never count (a room seats one person — its creator).
- **Access**: a non-member gets NO entry for a room — no count, no zero, no id, no preview —
  even holding a cursor row for its id: stored room rows pass through one batched
  active-membership read (`db.active_room_ids`), and a cursorless room is emitted only through
  the membership join. The read write (`mark_chat_read`) moves a room cursor only for an
  active participant; an unknown or unauthorized id gets the same 204 and nothing is written.
  A platform account and a Workspace session with the same email are two identity spaces
  (ent#362) and never read or clear each other's rooms. A participant who left is not a member
  (the rooms API 404s their fetch and drops the room from their list). The one exception: a
  platform admin, who lists every room anyway, keeps their own starred rows for rooms they are
  not in, at 0. Pinned by `tests/unit/test_ent959_room_unread.py` and
  `portalInboxRooms.mount.spec.js`.
- **Reading only what is on screen**: a room is read only once the transcript held reaches the
  room's `message_count` (`roomTranscriptComplete`), in the pane and in the room view alike.
- **The read covers what the client held (trinity-enterprise#1010, chats and rooms)**:
  `POST …/read` takes `{"through": "<instant>"}` — the later of the last `GET /chat-state`
  `as_of` (stamped before the counts it labels) and the newest row the view rendered
  (`utils/readThrough.js::heldThrough`: the room's newest message, the conversation's newest
  row; the conversation also reads itself after its history loads). The cursor moves to
  `through`, clamped to now and never backwards (`db._later`, compared as instants, stored in
  the client's own spelling so a message's `created_at` sent back reads that message). An
  arrival after the last fetch therefore still counts. No body = up to now (the old meaning);
  a live reply with no instant sends none (`READ_UP_TO_NOW`), and so does a live call's read,
  the whole thread being on screen (a spoken turn persists after the last poll, which the call
  skips). Before any chat state was read there is no `as_of`, and no body is sent either: that
  read is also the viewer's first, and its ent#557 baseline (which otherwise takes the same
  instant) must not land at one chat's message. The conversation's after-load read compares
  what it holds with what this chat's last read covered (`store.readCovered`), not the newest
  `as_of`, which a poll during the load can move past an arrival. A `through` that is not an
  ISO-Z instant is a 422. A room read only through its identity-space row can still be starred
  at the row cap (the `room` row is created beside it, the mirror of the read's exemption).
- **One room read state per identity space (trinity-enterprise#1011)**: a room's cursor lives
  in `chat_kind = 'room:<participant kind>'` (`db.room_cursor_kind`), so one email seated as
  both `user` and `workspace_user` reads the room separately in each. The plain `room` row keeps
  the star and any pre-split cursor, which each space reads as its floor
  (`COALESCE(sp.last_read_at, st.last_read_at)`) until it writes its own — no count moves on
  upgrade, no migration. The payload is still one `room` entry per room; another space's row
  never lists one. Pinned by `tests/unit/test_ent1010_1011_read_cursor.py` and
  `portalReadThrough.spec.js`.
- **Counts**: the room's count rides `sidebarThreads`, so Σ "N new" == came holds
  (`portalInboxRooms.spec.js` property; `portalInboxRoomsShell.mount.spec.js` through the shell).
- **Known limit**: between an agent message landing and the open room's next 3 s poll, a
  20 s chat-state refresh can count it; the room's `read` clears it on that poll.

## A door from the agent page, and a calmer mark (trinity-enterprise#836)

The agent row's "needs you" mark is an **unfilled orange ring** with the count
(urgent ink at the AA tier, no ground), keeping its hover words and its spoken
name; the unread pill beside it, the pinned Inbox row's and the Action tab's
counters stay filled. Each agent's rail carries an **Asks** tab — present only
while that agent has an open ask — whose rows are this tab's Action list
narrowed to the agent (`actionItems`, the same builder) and whose click lands
here on `?tab=action&from=<agent>&item=ask:<id>`. Flow:
[workspace-rail.md](workspace-rail.md) → *The Asks tab*.

## Asks the platform addresses to a person (trinity-enterprise#981)

Action's asks are fenced on the raising agent's roster, which is right for an
agent's own asks. A row the **platform** raises about a person is raised under a
platform agent that person is not shared with, so the roster would hide it from
the one person it is for. For one narrow reserved family the address is the
fence instead: the platform chose the addressee; the roster was never its fence.

- **Reach by address.** A row reaches its addressee by address alone when ALL
  hold: its `request_id` starts with a prefix in `ADDRESSEE_REACH_ID_PREFIXES`
  (`gate-addressee-only-reach-`, a sub-family of the #980 addressee-only family,
  under the reserved `gate-` prefix so no agent can mint one), the row's own
  `raised_by = 'gate'`, and the viewer is its single addressee or one of its
  `resolved_to` (case-insensitive). The condition is SQL, OR'd beside the
  roster's agent set in `db/operator_queue.py::_list_conditions` for the page
  **and** its count, so a viewer on no roster still gets the row and an honest
  total. `client_portal/asks/service._owned_ask` applies the same predicate
  (`is_addressee_reach`), so answer and context open it off-roster and anyone
  else gets the uniform 404. The wider addressee-only family keeps its roster
  fence.
- **A project ask reaches its reader by address (trinity-enterprise#1134).** A
  third arm of the same SQL: `to_role = 'project'`, `raised_by = 'agent'`, the
  platform's `workspace_project_id` stamp in the context (a LIKE prefilter) and
  the viewer as its addressee (`_list_conditions(project_reach_key=…)`, applied
  to the page, its count and the agent names). `_owned_ask` applies the Python
  twin (`is_project_reach`, the parsed top-level key deciding), so the steward
  or creator answers it off the agent's roster; `discuss_ask` refuses them
  `422 not_discussable` there, because a discussion is a chat with the agent.
- **One person off a shared row.** `ask_service.drop_addressee(ask_id, email,
  reason=…)` removes one person from a row's `resolved_to` (and clears the
  single addressee when it named them), compare-and-set; the row stays for the
  others. The audit row carries ids and the reason, never the address.
- **A role-addressed row follows the role (trinity-enterprise#1095).**
  `ask_service.readdress_role(agent, role, reason=…)` re-resolves `role` and
  rewrites the audience of the agent's pending rows that were addressed BY
  ROLE — an allowlist: the agent's own raises and gated-skill approvals
  (`gate-` + 40 hex); a row the platform addressed to a named person (a gate
  note, a project consent card, a reach row) never moves. `readdress_item` is
  the one-row primitive beneath it (compare-and-set on the address columns
  and `status='pending'`; the Workspace chat keys dropped on a single-addressee
  change and the new person's Main re-attached). An agent's `primary`
  approval is re-stamped with the seat that chose its new audience, so its
  answer fence follows the seat (trinity-enterprise#1629). Nobody filling `primary` →
  a question: NULL audience (the operators, as a fresh raise); an approval: the
  owner when they can answer it, else it keeps its stamp with an empty audience
  and waits for the next primary (trinity-enterprise#1630); an unfilled `approver` /
  `viewer` → rows untouched (ent#1053), and so is an `approver` seat nobody
  in it can open (#4501: an agent's `approver` ask records only the seated
  approvers who can open the agent, refused `role_cannot_open_agent` when none
  can; #4599: a lookup that failed is refused under the same code with a
  "could not check, try again in a few minutes" message, a deactivated
  account cannot open the agent, and the client block stops an email with no
  account or a Workspace-only account but not an operator or admin); a
  credential row moves only to one
  person (ent#1066). One audit row per changed row (`platform_readdressed`,
  ids and the reason), one agent-keyed `operator_queue_new` trigger per call.
  The Inbox has no WebSocket — the new addressee sees it on the next poll. The
  trigger today is a `primary` write on an assignments provider.
- **No chat, platform-written context.** A gate raise may pass
  `attach_chat=False` (no Workspace attachment, no Main minted, no `chat_id`)
  and `platform_context`, merged into `context` after the agent-content strip
  and only for keys in `_PLATFORM_CONTEXT_KEYS`; both are refused (ValueError)
  on an agent's raise.
- **The `project` field.** `WorkspaceAsk.project` is `{id, task_id, event}`,
  projected from the platform keys `workspace_project_id`,
  `workspace_project_task` and `workspace_project_event` only; null without a
  project id. Those keys are stripped from agent-authored content at both
  ingestion boundaries (native and file), so an agent cannot forge one.

Tests: `tests/unit/test_ent981_addressee_reach.py`.

## Answer, then next — the one exception to principle 5

Principle 5 ("updates preserve scroll, selection, focus and expansion") is why a row that
leaves a tab stays as a ghost for the visit. That rule protects the reader from changes they
did not cause. Working down a queue is the opposite case: the reader caused the change, and
a list that never gets shorter makes them click the next row by hand every time. So **the
reader's own confirmed answer, given in the pane, removes its row and opens the next ask**.
Nothing else does.

**What triggers it.** Only the local answer path, after the server confirmed it:
`PortalAsks.submit` (a typed answer, an approval's Send, a one-click gate Approve / Reject,
"Got it") and `PortalCredentialField.submit`, each calling the `notifyAnswered(askId)`
function prop the Inbox hands down through the pane. A function prop, not an emit: the pane
is keyed by the item, so a reader who selects another row while the POST is in flight
unmounts the card, and Vue drops an emit from an unmounted instance. Never the data: an ask
that a poll brings back ended — by someone else, by an expiry, withdrawn, or answered by the
same person in another tab (`ended_by: 'you'`) — keeps its ghost and its selection. A failed
answer (409, 403, any non-2xx) calls nothing. Dismiss is not an answer and keeps its Undo.

**The sequence** (`PortalInbox.onAnswered`, Action):

| When | What |
|---|---|
| confirm | the row is already a ghost drawn ended ("Answered · you", "Approved · you") — that badge IS the done state; `crossing[key] = 'done'` |
| +150 ms | the selection moves to `nextPendingAsk(rows, key)` — the first pending ask below, else the nearest above; ended rows are skipped — by `replaceQuery({ item })`, never a push, also when the answered ask was only a preview; focus goes to the new pane's heading (when focus was inside the Inbox); the live region says "Answered. Next: <title>."; `crossing[key] = 'leaving'` and the row collapses |
| +350 ms | `dropFromVisit(visit, key)`: the row leaves the visit (the ONLY row of the list leaves at +150 ms: it has no rows below to bring up, and the empty state follows at once) |

Under `prefers-reduced-motion` both waits are zero and the three steps run in one pass.
A tab change, a click on the active tab, a filter or sort change, or a completed Mark all
read during the sequence ends it (the new visit has no such row). A next ask that is not
the adjacent row (ended rows or, on All, chats sit between) is scrolled into view once the
row is gone; an adjacent one is already where the reader is looking.

- **Stacked.** The advance replaces; the entry the reader's open pushed is still the only
  one, so `pushedKey`, `returnKey` and `returnIndex` move with the selection and one Back
  returns to the list (§3g A6). After the last ask the pane goes Back by itself.
- **Nothing left.** The selection is cleared, never moved to an ended row. With no rows the
  list column's empty block reads "All caught up"; with ended rows still listed the pane
  shows the same block (`inbox-caught-up`) instead of "Pick something on the left". Its next
  action: "Open Operations" for a platform session, "See what came back" → Unread for a
  client when Unread is not empty. A `?from=` filter the reader's own answers emptied is
  kept ("Nothing is waiting on you from X." + "Show all agents").
- **All.** An answered ask is still a member of All for 7 days, so its row stays; only the
  selection moves, to the next pending ask, and stays put when there is none.
- **Not selected / not a row.** If the reader moved on before the confirm, the row is
  crossed off and the selection, the URL and focus are left alone. An answered ask that is
  not a row of the current view (a deep link on another tab) stays selected.
- **The guard.** The next ask's buttons land where the last ones were. For 300 ms after an
  advance opens an ask (`hold-ms`, `ANSWER_HOLD_MS`), `PortalAsks` takes no send — a click,
  Enter, a one-click gate's Approve / Reject — so a late second click cannot answer an ask
  the reader has not seen. Nothing looks disabled, and an ask the reader opens themselves is
  never held. (The credential field needs a typed value, so it has nothing to guard.)
- **No "Sent" line here.** The card's confirmation would be unmounted with it; the Inbox's
  one `sr-only` live region (`inbox-announce`) speaks instead, and says only "Answered."
  when nothing advances.

**Limits.** The tab counter, the sidebar counts and the list head drop at the confirm, one
beat before the row goes. A second person answering first is a 409 on the card; the row
reads pending until the next poll. A reader who answers an agent's LAST ask under a
`?from=` filter and leaves the pane (Back) before the server confirms loses the filter: the
existing watcher drops it before the confirm arrives. The motion itself is not testable in
jsdom — the specs pin the states and classes, and the collapse is checked by eye in both
themes.

## Related Flows

- Upstream: [workspace-deliverables.md](workspace-deliverables.md) (addressed reports and the
  Main stamp), [operating-room.md](operating-room.md) (the asks table the Action tab reads).
- Siblings: [workspace-sidebar-ia.md](workspace-sidebar-ia.md) (the pinned row and the
  "new" counts), [workspace-agents-at-the-centre.md](workspace-agents-at-the-centre.md)
  (the landing rule; explicit targets win).
