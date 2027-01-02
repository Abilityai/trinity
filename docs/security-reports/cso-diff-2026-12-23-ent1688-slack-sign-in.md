# /cso --diff — feature/1688-slack-sign-in-door (abilityai/trinity-enterprise#1688)

Date 2026-12-23 · cso 1.2.3 · daily gate · diff against `dev` at `e1c3fbbee` · not a full run.

Run again on 2026-12-24 at `02eae0bfb`, for the approval notice; nothing else in the product code had changed.

Scope: a Slack user proves an address with an emailed code in a direct message; for 30 days those messages are rated as that account. A channel turn no longer uses the writer's saved memory.

## Findings

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | MEDIUM | 8/10 | uncounted-guesses-name-an-account | with Redis down the older code step counts no guesses, and its redeemed code would also have been stored as a sign-in | fixed on branch |
| 2 | LOW | 9/10 | live-code-in-agent-history | `login code 123456` was passed to the agent while the code was awaited | fixed on branch |
| 3 | LOW | 8/10 | suspension-check-skipped-on-failed-lookup | when Slack's profile lookup fails, a suspended account behind the profile address is not seen | open, stated limit |
| 4 | LOW | 9/10 | notice-from-a-disabled-bot | the approval notice may come from a dedicated bot its owner has switched off | open, reported |

Exploit path for 1: on a workspace connected to one public link that asks for a verified email, while Redis is down, a Slack member gives somebody else's address in a direct message and sends guesses inside sentences longer than 40 characters, which the new flow leaves alone; one right guess in the code's 10 minutes (about 300 tries against a million) makes their direct messages that person's account for 30 days.

Exploit path for 2: none by itself: the code opens only the same Slack user's sign-in; it would be stored in the conversation.

Exploit path for 3: a person whose profile address belongs to a suspended account signs in with a second active account of their own and writes while the lookup fails; they get that second account's rights and nothing of the suspended one.

Exploit path for 4: none; the notice reaches the right person, but nobody reads an answer to that bot.

Fixes: 1, the older step stores a sign-in only while guesses are counted; 2, while a code is awaited, a message of up to 40 characters that starts with `login` and has six digits in it is read as the code. 3 is written down in `docs/memory/requirements/auth.md`.

## Checked and clean

- **The profile address names nobody.** `email_identifies_sender` needs a direct message, a link time and the same address; only a stored sign-in sets the link time, and only a redeemed code stores one.
- **Channels never match.** `_matched_account` refuses a message that is not a direct one; a code typed in a channel is refused and no longer awaited.
- **The code.** Its purpose holds the workspace and the Slack user: it opens no web sign-in and nobody else's Slack. Redeemed once by a conditional update. Not logged.
- **Guessing.** Same budget per address as the other doors; check and count are one locked step in a worker. As on the other doors, somebody can use up an address's budget and hold back its sign-in for the window.
- **Suspension, lost access, logout, block.** Asked on every message; the block comes before the sign-in.
- **Failure direction (A10).** Redis down: no code is made and a typed one is not passed on. Sign-in or account unreadable: the message is refused. Both stated in the code.
- **Enumeration.** Asking for a code answers the same for a member and an outsider; "suspended" needs a redeemed code.
- **Dedicated bots.** Their events come over Slack's own socket, so the owner of the tokens cannot make up a sender.
- **The approval notice** goes to the Slack user recorded from Slack's own event, never to an address or an id somebody typed. For a request from a direct message only the bot whose chat with that user is the recorded one may send it. It is always a direct message, never a post in a channel. Another agent's dedicated bot is not used, and a blocked person gets nothing. It runs after the approval is stored and cannot undo it.
- **P2** added lines: no key, private address or real email. **P4/P5**: no workflow, image or compose change; the migration is on both tracks, one head. **P8**: hidden characters: 0. **P11**: one new row type, an email address with a time, removed by `logout`.

## Accepted, as on Telegram and WhatsApp

Refusing codes in the login policy does not end earlier sign-ins; no second factor is asked for; whoever takes over the Slack account writes as the person until the sign-in ends.

## Verification and gaps

- Verifier: one independent read of the diff without the producer's conclusions. It found 1, 2 and 3; each was then traced in the code, and 1 and 2 have a test that failed before the fix.
- The notice had its own independent read (2026-12-24). It found 4, and three behaviours without a test, which now have one.
- The sign-in was checked by hand on a real Slack workspace. Not checked: the approval notice there; several workers guessing at once (the lock is per worker); no image was built and no dependency scanner ran, because no dependency changed.

Totals: 0 critical, 0 high, 1 medium, 3 low; open 2 (low). Diff run: no trend.
