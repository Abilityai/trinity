# /cso --diff: feature/1631-approval-from-verified-channel (abilityai/trinity-enterprise#1631)

Date 2026-12-23 · cso 1.2.3 · daily gate · diff against `31c15d161` (working tree) · not a full run.

Scope: two platform commands in an agent's private Telegram chat. `/approvals` lists the approvals the agent raised itself that the verified sender decides; `/answer <code> <number> [note]` records one through the existing ask sink. New column `operator_queue.answered_via` (both migration tracks), a "via Telegram" label on the cards, and a receipt email.

No HTTP endpoint, MCP tool or WebSocket channel is added. One new writer of approvals is added behind an existing authenticated webhook, and one new outbound mail.

## Decided with the change, not findings

- The door trusts the person who holds the bot's credentials as it trusts the agent's owner, so it answers only an agent's own approvals and never a gate.
- A verified chat counts for 30 days, the rule the platform already uses for a chat turn.

## Findings (both fixed on the branch)

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | agent-text-imitates-platform-ui | A line break in the agent's text could pass for another row or label of the approval card | P7 (ASI09) | `src/backend/services/channel_approval_service.py` (`_card`) |
| 2 | MEDIUM | 8/10 | VERIFIED | SUPPORTED | one-bad-row-blocks-all | One approval with an unencodable character stopped every `/answer` of that person on that agent | P9 (A10) | `src/backend/services/channel_approval_service.py` (`_code`) |

**1.** The card listed the proposed action as one line per key, and a value may contain line breaks. A value could therefore show a second, false line beside the real one. The recorded option was never affected and the real line was always shown. Now each part of the proposed action stands in its own quote under a numbered platform label, title and question are quoted too, and letters that imitate bold labels get no code. Tests: `test_a_line_break_cannot_pass_for_another_part_or_a_label`, `test_a_card_that_cannot_be_shown_exactly_gets_no_code[bold-lookalike]`.

**2.** The code was computed over raw text for every candidate row, and a stored lone surrogate cannot be encoded. The person then read "try again" for good approvals too. The input is now ASCII-escaped JSON. Test: `test_one_unreadable_ask_does_not_block_the_others`.

Nothing open.

## Checked, nothing found

- Who decides: private chat with the sender's own id, not forwarded, address proved under 30 days ago, live account, access, put to this person, holds the seat now. All asked again at the answer; the write compares status, deadline and address in one UPDATE. Without a seat provider nobody decides.
- What is answered: `type = approval` and `raised_by = agent` only. A gate decision, a question and a credential ask are neither shown with a code nor answered.
- The code: HMAC-SHA256 with `SECRET_KEY` over the bot, the sender, the ask and its exact text; 40 bits, compared in constant time, 20 commands per sender in 10 minutes, counted before anything is read. Never logged, never stored. `SECRET_KEY` reaches no agent container and no response; its readers are pinned by a test.
- Webhook: the secret header is now compared in constant time, on bytes. Blocked senders are dropped before the command, in a caption too.
- Agent-context ingress: the commands never reach the agent, also not from a caption or as group context. The person's note goes to the agent as every answer's note does.
- Failure direction: every lookup that fails refuses and says "try again". The rate limiter fails open when Redis is down, its documented direction (an in-process limit then applies).
- Disclosure: people read a door label only; the raw door name stays in the row and the audit log, and a machine key reads neither. The receipt carries the title and the option, not the question, the action, the note or the agent's name.
- Injection: SQL through SQLAlchemy; the agent's text is HTML-escaped; Vue text interpolation, no `v-html`.
- Secrets: none in the diff.

An independent reviewer read the branch without this report's conclusions. Findings 1 and 2 are from that read; its five low items (punctuation and captions, one door without a name, an answer recorded but reported as failed, a list cut at 200 rows, a code on a changed ask) are fixed too.

## Coverage gaps

- Nothing was sent to Telegram: how a client draws the card is checked by hand.
- Phases 3, 4, 5 and 8 have no overlap with the diff.

## Trend

First run on this branch.
