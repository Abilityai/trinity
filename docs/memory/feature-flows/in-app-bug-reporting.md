# In-App Bug Reporting, Feature Requests & Feedback (#1116)

> Users report **bugs**, submit **feature requests**, and send general
> **feedback** from the floating **Help widget** without the deployed instance
> holding any GitHub credentials. Every report is emailed to the Trinity team.
> Bugs and feature requests are filed as public issues in `abilityai/trinity`
> today; once the intake change ships they are **held privately until a person
> has read them**, and a person files the public issue by hand (see
> [Held until read](#held-until-read-trinity-enterprise1729)).
> **Feedback is private** — emailed to the team only, never made public.
> Reporters may optionally leave a contact email for follow-up (kept private —
> see below).

## Held until read (trinity-enterprise#1729)

Decided: once the intake change ships, an in-app Bug or Feature report does not become a public issue until a
person on the Trinity team has read it. The intake delivers it to the team the
way it already delivers Feedback (the private email), and a person files the
public issue after reading it. Nothing unread is published under the
operator's GitHub account. The reporter is told the report went to the team and
gets no link.

What each part does. The intake lives outside this repo
(`trinity-ops-agent/bug-intake/`); its rows are the change specified for the
intake's owner, and take effect only once that change ships. Until then the
intake files Bug and Feature reports as public issues at once and returns the
link, and the widget shows it. The widget handles an answer with or without an
issue link either way.

| Part | Where | Behaviour |
|---|---|---|
| Title | widget (`utils/scrub.js::plainTitle`) and intake | One plain line: control characters and line breaks become spaces; a markdown image or link keeps only its text; `<` and `>` are dropped; leading `#` marks are dropped. A title left empty by this is refused on the form. |
| Daily limits | intake | Over the limit a report is refused (HTTP 429), never stored. There is a limit per instance and per network address, and a ceiling across all instances. A refusal for the per-instance or per-address limit carries `limit` and `window_hours`, and the widget then names them ("Reports are limited to 3 reports every 24 hours"); any other refusal reads "No more reports can be sent right now". |
| Success screen | widget | An answer with no `issue_url` means the report was held: "Sent to the Trinity team — thanks!", and "A person reads it before anything is made public". An answer that does carry an `issue_url` still shows "View the GitHub issue". |
| Out of the backlog | `.github/workflows/in-app-report-notice.yml` | An issue opened with `source:in-app` and no `priority-*` label gets `status-incubating`, which the backlog, roadmap and `/claim` queries already leave out. A person filing a read report adds its priority, so it is not held again. |
| A burst is told | the same workflow, and the intake's team email | The third `source:in-app` issue from one author within 24 hours is assigned to the GitHub login in the repository variable `IN_APP_REPORT_NOTIFY`, once per 24-hour window; with that variable empty the run fails, so a burst is never silent. The intake also emails the team the first time a limit refuses a report that day. |

The workflow runs on `issues: opened`, which GitHub runs from the **default
branch**, so it acts once it is on `main`. Its token reads code and writes
issues only; it never reads an issue's title or body, and every action is
pinned to a commit. The decisions are in `scripts/ci/in-app-report-notice.js`.

## Why a hosted intake

Trinity is open-source and self-hosted, so a deployed instance has no token to
file issues against `abilityai/trinity`. Reports POST to an **Ability.ai-operated
intake endpoint** that holds the GitHub token server-side — the same hosting
pattern as the `ask-trinity` Q&A function the widget already uses.

**Permanent, replaceable URL.** The widget URL is compiled into every frontend
bundle and can't be updated on already-deployed instances, so the intake is
fronted by a stable Cloudflare-managed vanity domain —
`https://intake.abilityai.dev/v1/report-bug`. The `/v1/` prefix versions the
contract; the backing service can be redeployed/replaced behind the domain
forever. (The intake service itself lives **outside this repo** in
`trinity-ops-agent/bug-intake/` — a Cloudflare Worker.)

## Flow

```
HelpChatWidget tabs: Ask · Bug · Feature · Feedback
  → form (title + description required; optional contact email)
  → client builds diagnostics + CLIENT-SIDE SCRUB (utils/scrub.js)
  → REVIEW screen (see-before-send): scrubbed preview + public/private warning
  → POST {type, title, description, email?, install_id, diagnostics} → intake Worker
       Worker: guards → SERVER-SIDE re-scrub + plain title → daily limits → dedupe (type+content)
               bug/feature/feedback → NO issue: held for a person to read (after the intake change;
                                      until then bug/feature open a public issue at once)
               → email the team via Resend (reply-to = reporter email if given)
       ← { ok, type, deduped, issue_url? }   // issue_url until the intake change; 429 may carry limit, window_hours
  → success state ("sent to the team" when held; an issue link when the
    answer carries one; "sent" for feedback)
```

`type` is `bug` (default), `feature`, or `feedback`. None of them opens an
issue on arrival. A person who files a read Bug or Feature report uses
`type-bug` / `type-feature` plus `source:in-app` and a priority.

## Frontend (in this repo)

- `src/components/HelpChatWidget.vue` — adds **Bug**, **Feature**, and
  **Feedback** tabs alongside the existing Q&A **Ask** (no second floating
  button); all three share one form keyed on `mode`, with type-aware copy. The
  review warning is public-vs-private — feedback shows a "sent privately, not
  public" note instead of the public-issue warning. Stages: `form → review → success`.
  Form takes title, description, and an **optional contact email** (not scrubbed;
  shown in the review behind a "private — not published" note). The review stage
  is the explicit opt-in confirm (verified: no auto-submit) and renders exactly
  what will be sent, including the title already reduced to one plain line.
  The Bug/Feature review warning says the report *can become* a public issue.
  Returned `issue_url` is link-rendered only if it matches
  `https://github.com/` (href-injection guard); with none, the success screen
  says the report went to the team. Gated by `bugReportingEnabled`.
  Tests: `tests/unit/helpWidgetReportPath1729.mount.spec.js`,
  `tests/unit/scrubPlainTitle1729.spec.js`.
- `src/utils/consoleBuffer.js` — capped ring buffer (60 entries) of recent
  `console.error`/`warn` + `window.error`/`unhandledrejection`, installed in
  `src/main.js` **before app mount** so early errors are captured.
- `src/utils/scrub.js` — client mirror of the Worker's scrubber; scrubs title,
  description, route/url, and console lines so the review screen shows the
  already-scrubbed payload.
- **Config knobs** (build-time): `VITE_BUG_INTAKE_URL` (default the stable
  domain — operators can repoint) and `VITE_BUG_REPORTING_ENABLED=false` to hide
  the tab entirely. Vite statically inlines `import.meta.env.*` at `npm run
  build`, so these are **build args, not runtime env** — the prod build path
  plumbs them the same way as `VITE_API_URL`: `ARG`+`ENV` in
  `docker/frontend/Dockerfile.prod` (before `RUN npm run build`) and
  `${VAR:-default}` under the frontend `build.args` in `docker-compose.prod.yml`,
  with the compose default == Dockerfile ARG default == the code default here so
  an unset `.env` reproduces today's behavior. Disabling therefore requires a
  frontend image rebuild. `.env.example` documents both (#1489, umbrella #1485).
  Static regression guard: `tests/unit/test_1489_vite_bug_build_args.py`.
- **CSP**: `https://intake.abilityai.dev` added to `connect-src` in **both**
  `vite.config.js` (dev) and `security-headers.conf` (prod nginx) — without this
  the browser blocks the POST (the April 2026 `ask-trinity` CSP bug class). Both
  copies hard-code the intake host, so a repointed `VITE_BUG_INTAKE_URL` to a
  self-hosted host is CSP-blocked until that host is added here too —
  parameterizing the CSP from the build arg is a deferred #1485 follow-up (the
  **disable** switch works end-to-end without it).
- Build info (`app_version`, `git_commit`) sourced via the existing
  `useBuildInfo()` composable (`GET /api/version`, Invariant #7).

## Diagnostics captured (scrubbed before the user reviews)

App version + git commit, current route/URL, user agent, viewport, OS, and the
last N console errors/warnings. Optional screenshot is **deferred** to a
follow-up (image hosting + visual-leak surface).

## Intake service (`trinity-ops-agent/bug-intake/`, out-of-repo)

Cloudflare Worker. `GITHUB_TOKEN` is a Worker secret (least-privilege
fine-grained PAT, `Issues: write` on `abilityai/trinity` only) — never client-exposed.

Defense-in-depth: Cloudflare edge DDoS (native) + a per-IP Rate Limiting Rule;
Worker method/`Content-Type`/256 KB body guards; daily limits (after the intake
change: per instance, per network address and across all instances, refused
with 429; before it, a soft per-instance cap); content-hash
dedupe (a repeat gets `deduped: true`, no second email); **second server-side
scrub** and the plain-title rule (never trusts the client); optional Turnstile.

**Report kind:** `type` selects the email's heading; after the intake change no
kind opens an issue on arrival (see
[Held until read](#held-until-read-trinity-enterprise1729)). Until then `bug` and
`feature` open a public issue labelled `type-bug` / `type-feature` +
`source:in-app`.
Dedupe is keyed on `(type, scrubbed content)`.

**Optional contact email:** rides only the private team notification (as its
`reply-to`) and is **never** written to the public issue — the body just notes
"a contact email was provided." It is exempt from the email-masking scrub since
the submitter intends to share it.

**Team notification (Resend):** on each new report (not dedupe hits) the
Worker emails `NOTIFY_EMAIL_TO` from the Resend-verified `NOTIFY_EMAIL_FROM`
(`noreply@abilityai.dev`) — type, title, scrubbed description, diagnostics,
`reply-to` = reporter email when given. `RESEND_API_KEY` is a Worker secret.
After the intake change, a held report's email **is** its delivery, so the
Worker answers success only once the email was accepted; a failed send answers
502 `retryable` and the widget asks the reporter to retry. Until then the email
is sent best-effort and a failed send is not reported.

At #1116: 21 unit tests (scrubber + email/issue-body builders); verified live end-to-end
against `abilityai/trinity` (bug + feature filing, correct labels, feedback
files NO issue, secret scrubbing, submitter email kept out of the public body,
dedupe, 400 guards, Resend delivery).

## Security notes (public repo)

A filed report lands in a PUBLIC, indexed repo. Tokens (`Bearer`, `trinity_mcp_*`,
`sk-*`, `gh*_`, `xox*`, `AIza*`, `AKIA*`, JWTs), URL credentials/signed tokens,
`key=value` secrets, emails, and RFC-1918 IPs are scrubbed **on both the client
and the server**. The screenshot path is deferred precisely because an image
can leak secrets visually that regex scrubbing can't catch.
