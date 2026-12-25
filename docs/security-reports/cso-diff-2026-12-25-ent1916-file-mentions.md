# /cso --diff: fix/1916-at-path-read (abilityai/trinity-enterprise#1916)

Date 2026-12-25 · daily gate · diff against `b9977ae94` · not a full run.

Scope: file mentions in a message are not expanded in a turn that is not the owner's. One decision in the backend, the message made plain on the push and the pull path, a per-turn switch at both places the agent server starts Claude Code, and a check in the base image build.

No new HTTP endpoint, MCP tool, WebSocket channel, dependency, workflow or table. New: one yes/no field on an answer only the agent's own key can read, and one build step that removes its own script.

## Findings (fixed on the branch)

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | platform-lines-counted-as-the-persons-words | In a Workspace chat, lines the platform adds counted as the person's own words | P7 (ASI01) | `src/backend/client_portal/service.py` (`portal_chat`) |

**1.** The first version of the change judged a Workspace turn by who sent it. The message of such a turn also holds lines the platform puts before what the person typed, and those can quote somebody else. The rule for the owner's own words therefore covered text the owner did not write. Now those lines are made plain on every turn, the owner's included, and so is the wording of a voice call. Tests: `test_the_lines_around_the_message_are_plain_and_the_typed_text_is_not_touched`, `test_a_voice_calls_wording_is_plain_too`; both go red with the fix undone. Also checked on a running stack.

Nothing open.

## Checked, nothing found

- Every way a message reaches an agent: chat, task, session, Workspace, public link, channels, rooms, schedules, webhooks, loops, reminders, events, the pull claim, redelivery, connect retries and both re-issues. All pass one of the two places the rule is applied. The one message sent another way, a public link's introduction, is a constant.
- Text added after the decision's inputs are fixed: a schedule run sends exactly the text on its row, and a retry sends the schedule's own; the redelivery notice is a constant; the lines added for a person's own upload name that person's files.
- Who can create an allowed turn: an agent's key that writes a person's trigger is refused by the key on the row; a schedule's text counts only when an owner-tier person created the schedule and the run sends that text unchanged.
- Inside a turn, on the pinned Claude Code: a skill the model starts itself, a subagent's prompt and the system prompt open no file, with mentions on or off. A typed mention, the control, opened with mentions on and did not with them off.
- The agent's own settings files cannot turn the switch back; run against the pinned version.
- Failure direction: every unknown is a no (no run id, an unreadable row, an error, a timeout, another status, an older platform, any value but a true boolean). The turn itself still runs.
- The two regular expressions are linear: 1 MB of the worst input I could build takes 0.05 s.
- Logs carry the run id and the tier, no message text.
- The build check runs the CLI as the agent's user, without a credential, in a temporary folder it removes. A run that proves nothing fails the build.
- Route, admin-gate, attribution, agent-token and command-line credential guards pass.
- Secrets, hidden characters, private-feature text: none in the diff.

## Stated limits

They are written in `docs/memory/architecture/security.md` §5g, and none passed the gate as a finding. The full rule applies to an agent once it runs on an image with this change.

## Coverage gaps

- The independent reviewer read the branch before the fix for finding 1. That fix was proved by tests and a live run, not by a second independent review.
- No secret scanner was installed; the branch's diff was searched by pattern.
- Slack and WhatsApp were not run live. They use the same message router as Telegram, which was.
- Phases 3 and 4 have no overlap with the diff. Of phase 5 only the base image's Dockerfile is in it.

## Trend

First run on this branch.
