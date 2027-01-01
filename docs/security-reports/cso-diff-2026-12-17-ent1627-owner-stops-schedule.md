# /cso --diff — feature/1627-owner-stops-schedule (abilityai/trinity-enterprise#1627)

Date 2026-12-17 · cso 1.2.3 · daily gate · diff against `dev` at `36c8e69a3` · not a full run.

Scope: who may edit, delete and switch a schedule. Schedule PUT and DELETE now resolve the agent with the access dependency first, so a person who lost access can no longer change the schedules they created. The agent's owner (a person) and an admin may delete a schedule someone else created, without a take-over. An agent or connector key may not edit or delete a schedule its owner did not create. A disable by anyone but the creator also turns the schedule's webhook off and keeps the URL; an enable turns it back on. Every enable, disable and delete that changed a schedule writes an audit row, and a disable or delete of someone else's schedule tells its creator in-app and, when the install's own mail provider can send, by mail.

No endpoint, MCP tool, WebSocket channel or agent-context ingress is added. New outbound: one mail per disable or delete of someone else's schedule (fixed subject, HTML-escaped body, the name cut to 120 characters, 30 s timeout, at most 5 per schedule per hour).

## Decided with the change, not findings

- The owner's disable is not a hold: the creator can switch the schedule on again.
- An agent's key may disable and enable any schedule on its agent, as before; the change is now recorded.

## Findings

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | incomplete-stop-on-a-sibling-write-path | A new webhook URL switched a webhook the owner had stopped back on while the schedule stayed off | P6 | `src/backend/db/schedules/webhooks.py` |

**1. Fixed on the branch (4ccc3071f).** A01 / ASI09. The owner disables a schedule another person created; its webhook goes off and keeps its URL. The creator (or anyone allowed to manage that webhook) then makes a new URL. `generate_webhook_token` wrote `webhook_enabled = 1` unconditionally and the rotate answer said `webhook_enabled: true`, so calls to the new URL started runs (202, reproduced through the real routes) of a schedule the owner's list showed as off. The branch's own reason for stopping the webhook was that it "kept starting runs while it was off"; this path reopened it. Fix: a rotation keeps a webhook that is off while its token is kept (the state only the owner's stop writes) off until the schedule is switched on, and the answer reports the stored flag. Two tests, red before the fix: the rotation after the owner's stop, and a creator's own switched-off schedule that still gets a live URL.

Nothing open.

## Stated limits

- After the owner's stop, the creator can still bring a webhook back with two deliberate calls (revoke, then a new URL), as they can switch the schedule on: the stop is not a hold. The panel then shows the webhook on.
- A save that edits a field and switches the schedule writes twice; if a take-over lands between them, the edit is kept and the switch is refused with a 403.
- The per-schedule notice cap is kept per process when Redis is down.

## Present before the branch, not in its diff

- The admin fleet pause switches schedules off but leaves their webhooks on, so a webhook still starts runs during a fleet pause.
- The scheduler's webhook and manual trigger paths do not re-check `enabled` (a switched-off schedule run by URL is a supported pattern); only retries re-check it.

## Checked, nothing found

- Access: enumeration-uniform 404 (test_186 green); owner delete for a person only, pinned in SQL to the creator read and the caller's live ownership; agent-key guard; admin through the fleet-admin helper (test_ent872 green); a creator's switch pinned against a take-over.
- Output: mail body HTML-escaped, subject fixed; notification and confirm dialog rendered as text.
- Failure direction: the key guard fails closed when the scope attribute is absent; the notice and the audit write never raise into the request; the rate cap fails open (the limiter's stated rule); the webhook route refuses an off flag.
- Logging: an audit row per change, with key id and scope, no prompt or address.
- Secrets: no credential patterns in the added lines; the enterprise-docs guard pattern has 0 hits on the doc diff.

## Coverage gaps

- The live route census and the other tests that import the assembled app fail on the audit host's virtualenv (a missing OpenTelemetry exporter). They run only in CI, which must show them green.
- No image was built: the diff changes no image.
- The audit host's other pinned-guard failures (Linux-only tools, version-pin parity, a newer private submodule) are the same at the branch head before and after this run's fixes.

Verifier: an independent fresh-context read of the routes and writers, given the invariant but not the conclusion, confirmed finding 1 and the fleet-pause note.
