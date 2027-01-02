# /cso --diff: run reads ask who reads the turn's reply

Date 2027-01-02 · daily gate · diff against `acc0140d9` · not a full run.

Scope: reads of runs with an agent's own key. They were narrowed to the person the turn is for; now the key reads that person's runs only when they alone read the turn's reply. One function answers who that is, one place asks it.

No new HTTP endpoint, MCP tool, WebSocket channel, dependency, workflow or table. New: one code on an existing response header and its sentence in the MCP server.

## Findings (fixed on the branch)

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 8/10 | VERIFIED | SUPPORTED | reply-audience-read-from-the-link-only | A run that is also reported into another conversation counted as read by its person alone | P9 (A01), P7 (ASI03) | `src/backend/services/turn_tier_service.py` (`only_reader`) |
| 2 | LOW | 8/10 | VERIFIED | SUPPORTED | room-turn-without-account-not-counted | A room's turn of a writer with no account did not make other turns wait, as an account holder's does | P9 (A01) | `src/backend/services/turn_tier_service.py` (`a_shared_reply_runs_elsewhere`) |

**1.** The first version of the rule followed a run's link to the turn it came from and did not look at where the run's result is posted. Those can differ. Now a person's own call that is reported into a channel or a chat is closed, and so is work an agent sent when that conversation is not the one the first turn is in. Tests: five rows of `test_a_turn_others_may_read_reads_none_of_the_persons_runs`; four rows of `test_a_turn_only_its_person_reads_keeps_their_runs` hold the cases that stay open.

**2.** Found by the independent reviewer; older than this change, and against the rule it states. Turns of people with no account are one group for reads by id. A room's turn is no longer part of that group. Test: `test_a_private_chat_waits_for_the_room_turn_of_a_writer_with_no_account`.

Nothing open.

## Checked, nothing found

- Every kind of turn a producer writes: chat, Session, Workspace, tasks, own MCP calls and fan-out, channels, rooms, public link, paid, A2A, schedules with retries, webhooks and Run now, loops, reminders, wakes, answers, approved actions, events, voice and phone. Each has one known reader or is closed; an unknown one is closed.
- Every read of runs an agent's key reaches: lists, detail, log, stream, running list, capacity, queue, activity timeline, fan-out batch and a project's runs. All ask the same function.
- The callers that keep the person without the new question (ending a run, who switched a schedule, whose webhook, reminders) return no run text.
- What the caller chooses: the turn id widens no list, and by id it opens only the named turn's own run and what it started, and only for a turn that answers in the same place while a closed turn runs.
- The one thing a later message in a room opens is the result of a run the same person started from that room: no log, no message, no tool calls. It is decided by one query before the row is read, the same for a run that does not exist.
- One code for every id while a closed turn runs, with equal query counts for a refused and a missing id.
- Failure direction: an unreadable ledger, user, schedule, link or key, and a chain that is too long, all read as nobody. Stated in each docstring.
- SQL is built with bound parameters. Logs carry no run text.
- Route, admin-gate, agent-reach, attribution and ledger-column guards pass.
- Secrets, hidden characters, private-feature text: none in the diff.

## Stated limits

They are written in `docs/memory/architecture/security.md` §5d, and none passed the gate as a finding. Work handed on is judged by the turn its link names, and a schedule by who gets its results when the question is asked.

## Coverage gaps

- The independent reviewer read the branch after the fix for finding 1 and before the fix for finding 2. The second fix was proved by tests, not by a second independent review.
- No secret scanner was installed; the diff was searched by pattern.
- The rule ran as live rows on a local stack, before and after the change; all passed.
- Phases 3, 4, 5 and 8 have no overlap with the diff.

## Trend

First run on this branch.
