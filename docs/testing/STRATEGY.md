# Trinity Testing Strategy

> **One document.** How Trinity is tested: the method, the CI lanes as they are
> built, and the bar a harness must meet. Everything else in `docs/testing/` is a
> pointer target — the [invariant catalog](orchestration-invariant-catalog.md), the
> generated [journey list](JOURNEYS.md), the click-through
> [scenario phases](phases/INDEX.md) and the `ui-sweep/` reports they produce.
> Retired material lives under [`docs/archive/testing/`](../archive/README.md).
> The structural claims in this file are pinned by
> `tests/unit/test_2339_testing_docs_consolidated.py` (#2339, Rail R5 of the
> journey-coverage deck, epic #1850).

## Glossary — four words that all say "tier"

| Word | Where it is used | Meaning |
|---|---|---|
| **Tier A / Tier B** | the invariant catalog | *when* an invariant must hold: at every observable instant (A) or within a reconciliation window (B) |
| **journey tier** — `journey-smoke`, `live-stack`, `soak` | `tests/journeys/catalog.yaml` | the *cost class* of a journey, which decides what it gates: every PR, the release cut, or a long run |
| **runner tier** — `unit`, `integration`, `git_sync`, `security`, `scheduler_tests`, `agent_server`, `journeys`, plus the `api`, `standalone` and `postgres` invocations | `tests/run-full.sh` | one pytest invocation with its own verdict, timeout and skip audit |
| **lane** | this document | a CI workflow: what triggers it, what it runs, where those tests live |

## Method

Three kinds of test, and the suite only earns trust when all three are present.

1. **Promise tests — journeys.** A journey is a sentence a person can say about
   Trinity ("I can create an agent with no configuration and get a useful
   answer"), asserted end to end through the public API against a live stack.
   The list of promises is `tests/journeys/catalog.yaml`, the harnesses are
   `tests/journeys/`, and the generated `JOURNEYS.md` shows which promises have
   a harness and which are honestly `built: no`.
2. **Invariant tests — catalog and canary.** An invariant is a property of
   system *state* — no `running` execution older than its timeout plus the
   cleanup window (E-01), a harness that can prove its own collector is not
   blind (H-01) — written as a predicate a query can evaluate. Definitions live
   exactly once, in the catalog's `**X-NN**` entries; the canary in
   `src/backend/canary/` evaluates the live subset continuously, and journeys
   *cite* ids rather than restating them. The catalog's own
   [Framework](orchestration-invariant-catalog.md#framework) names five layers.
   What exists today is the catalog itself and the black-box canary;
   property-based testing covers pure functions (#1771, partial); the chaos
   and load layers are not built — the `soak` journey tier (J04) is where they
   would land.
3. **Regression tests.** The bulk of `tests/unit/` is ticket-named
   (`test_<issue>_*.py`): each defends a fix that already shipped. They are
   necessary, and they are the one kind that cannot say whether a promise still
   holds — which is why the first two exist.

Two rules keep the three honest:

- **Intent lives in git, state lives in CI.** The journey catalog never carries
  a pass/fail field; `JOURNEYS.md` is produced by
  `scripts/ci/generate_journeys_md.py` and byte-compared in CI; coverage is
  computed from JUnit artifacts at report time, never committed.
- **A skip is not a pass.** `tests/run-full.sh` fails on any skip whose reason
  is not allowlisted, and a journey may not skip at all (see the acceptance
  bar). Verification means running the command and showing the output — a
  "done" without evidence is not done (CLAUDE.md, Rules of Engagement).
- **A model turn's 503 or 429 is classified, never blanket-skipped (#2889,
  #2919).** The backend answers 503 both for "agent server unreachable" and
  for "the turn ran and failed" (an exhausted credit balance, a dead token),
  and a bare `if status == 503: pytest.skip(...)` accepts both. A 429 is
  likewise either admission refused (`capacity` — skip with evidence) or an
  exhausted subscription (`billing` — fail); the bare
  `if status == 429: pytest.skip(...)` shape is the same laundering primitive
  one status over. Model-turn tests route the
  response through `testkit.readiness.require_agent_answer` — it reads the
  backend's `X-Trinity-Error-Code`; only `network` skips, and the skip names
  its evidence — and carry `@pytest.mark.requires_model`, which opts them into
  the session preflight that fails once with one cause (`tests/README.md`).

Feature flows carry a `## Testing` section — a manual runbook for that flow
(most flows have one), created with the add-testing skill (`/add-testing`,
dev-methodology plugin). Read it as a runbook, not as coverage: its
`Last Tested` stamps are not maintained.

## Lanes — what runs, when, and from where

| Lane | Trigger | What it runs | Tests live in |
|---|---|---|---|
| `backend-unit-test.yml` | every PR to `dev`/`main`; pushes to both | **Tier 1** (#2945): `cd tests && pytest unit/` under one pytest-randomly seed on the merge commit, diffed against the **cached** base JUnit that the base SHA's own push run uploaded (an inline base run only when that artifact is missing); the **regression diff** of failing ids is the signal, and a missing side fails closed. On a push the absolute run compares against the committed baseline and publishes the JUnit the PRs read | `tests/unit/` — the per-PR island (`pytest.ini` sets `norecursedirs = ..`) |
| `dev-nightly.yml` | 05:00 UTC on `dev` itself (**Tier 3**, #2945; the cron registers at the next release cut) | the three-seed pytest-randomly matrix of `tests/unit/` against the committed baseline, and the live-instance suite (everything under `tests/` except `unit/`) against a stack booted from `dev`; a red night opens `dev-nightly red` and every night posts one Slack message | `tests/unit/`, `tests/` root and its sibling directories |
| `backend-unit-nightly.yml` | 06:00 UTC | the same three-seed diff over every open same-repo PR's merge commit (fork PRs skipped with a warning, #3103); a sticky comment on a PR that introduces failures. No job has Actions cache access (`cache-mode: none`), and the diff runs in a separate `verdict` job that never fetches or runs PR code and reads the PR job's output as untrusted data (`scripts/ci/nightly-leg-verdict.py`, abilityai/trinity-enterprise#1125) | `tests/unit/` |
| `journey-smoke.yml` | every PR to `dev` — deliberately no path filter, so a docs-only PR pays the boot too — and every push to `dev` (**Tier 2**, #2945, folded into the `dev-ci` status by `dev-ci-status.yml`) | boots the stack from the PR's own tree and runs the credential-free lifecycle journey; 30-minute budget, and a timeout is a failure, never a pass | `tests/journeys/` |
| `journey-impact.yml` | every PR to `dev`/`main` (open, edit, sync, reopen) | validates the `Journey Impact:` line on the PR and on any epic it references; `new:` without a skeleton in the diff fails, and so does a bare `none` | PR and epic templates |
| `integration-nightly.yml` | 06:30 UTC | a live-instance sweep, per open same-repo PR (forks skipped), of everything under `tests/` except `unit/` (`-m "not slow"`): the root-level API files and the `integration`, `git_sync`, `security`, `scheduler_tests`, `agent_server` and `journeys` directories. Same cache and `verdict`-job rules as `backend-unit-nightly.yml` (abilityai/trinity-enterprise#1125) | `tests/` root and its sibling directories |
| `frontend-build.yml` | PRs and pushes touching `src/frontend/**` | `npm run check:tokens`, `npm run test:unit` (Vitest, including the raw-colour, loading-gate and source-text ratchets), `npm run build` | `src/frontend/tests/unit/` |
| `frontend-e2e.yml` | nightly 07:00 UTC; PRs touching `src/frontend/**`; the `ui` label; dispatch; every push to `dev` (**Tier 2**, #2945) | Playwright `@smoke` specs against a booted stack; `@visual` and `@interactive` never run in CI | `src/frontend/e2e/` |
| `mcp-server-test.yml` | PRs and pushes touching `src/mcp-server/**` (path-filtered, so not a required check) | `npm run build` (the package's only typecheck), an ESM boot smoke of the built output, then `npm test` through `scripts/ci/node_test_floor.py`, which fails a run that reports zero tests (#2363) | `src/mcp-server/src/` |
| `helper-mcp-test.yml` | PRs and pushes touching `src/helper-mcp/**` | `npm run build`, `npm test` through the same zero-test floor, and a pack-and-run stdio smoke | `src/helper-mcp/src/` |
| `opencode-managed-real-binary.yml` | PRs touching `docker/base-image/agent_server/**`, `docker/base-image/Dockerfile`, the test, its fixtures or `tests/requirements-test.txt` (path-filtered, so not a required check) | the pinned OpenCode binary on Linux, at the version the base image installs, driven by the agent server at a local stand-in model source, with the image's provider seed and its OpenCode guard and hooks installed root-owned where the image puts them; a missing binary fails | `tests/unit/test_ent1350_opencode_real_binary.py` |
| `schema-parity.yml` | every PR (self-skips when no schema file changed) | SQLite DDL ↔ migration parity, plus the cross-track Alembic and single-head guards | `tests/unit/test_schema_parity.py`, `scripts/ci/` |
| `opencode-real-binary.yml` | PRs and pushes to `dev`/`main` touching `docker/base-image/**`, the OpenCode real-binary test files or the workflow | installs the `opencode` release `docker/base-image/Dockerfile` pins, the image's provider seed, and the image's OpenCode guard and hooks root-owned at `/opt/trinity` (the Dockerfile's own COPY lines and modes), and runs the `real_binary` tests of `test_lilu257_opencode_runtime.py`, `test_ent1387_opencode_real_binary.py`, the container-start check's real-binary test in `test_ent1387_opencode_start_check.py`, `test_ent1389_opencode_plugins.py` and the guard's `test_ent1382_opencode_guard_liveness.py` and `test_ent1382_opencode_unhooked_paths.py` with `TRINITY_REQUIRE_OPENCODE_BIN=1` against a local fake model (no key, no network to a provider); a skipped test or zero tests fails the job | `tests/unit/test_lilu257_opencode_runtime.py`, `tests/unit/test_ent1387_opencode_real_binary.py`, `tests/unit/test_ent1387_opencode_start_check.py`, `tests/unit/test_ent1389_opencode_plugins.py`, `tests/unit/test_ent1382_opencode_guard_liveness.py`, `tests/unit/test_ent1382_opencode_unhooked_paths.py` |
| `gemini-real-binary.yml` | PRs touching `docker/base-image/Dockerfile`, the Gemini system settings file, `execution_env.py` or `gemini_*.py` in the agent server's services, the test, its helpers, `tests/requirements-test.txt` or the workflow (path-filtered, so not a required check) | the pinned Gemini CLI on Linux, at the version the base image installs, with the image's system settings file installed root-owned where the image puts it, driven by the agent server at a local stand-in model (no key); a missing binary or settings file fails | `tests/unit/test_ent1772_gemini_own_dotenv.py` |
| `backend-image-smoke.yml` | pushes and PRs touching the backend image inputs | builds the production backend image and boots it | — |
| canary loop | continuously inside the backend, one cycle per fleet | the live invariant subset (`POST /api/canary/run-cycle` evaluates one on demand); a green→red transition pages with that invariant's runbook | `src/backend/canary/`, joined to the catalog in its *Canary mapping* table |
| `/ui-sweep` — core-team skill, daily on the dev agent | Mon–Fri 04:00 UTC | one click-through lane per run — a scenario phase from `phases/`, an exploratory sweep of one UI area, edge probing, or a phase refresh — driven through a real browser; dated reports and the rotation cursor land in `ui-sweep/`, and reproduced defects become public bugs | `docs/testing/phases/`, `docs/testing/ui-sweep/` |

Locally, `tests/run-full.sh` runs every runner tier as its own invocation with a
verdict, a timeout and a skip audit. Mechanics, wall times and the rule for
where a new test goes are in [tests/README.md](../../tests/README.md#tiers);
the frontend commands and the fixture contract are in
[src/frontend/e2e/README.md](../../src/frontend/e2e/README.md).

**Which checks are required to merge is a branch-protection setting, not a
commit.** Read it rather than trusting a document —
`gh api repos/abilityai/trinity/rules/branches/dev` (rulesets), or the
branch-protection endpoint with admin rights. The intent on record: #2336 made
the journey smoke a required check and absorbed #1958, whose finding was that
`dev`'s required contexts ran no tests at all.

## Acceptance bar for a harness

A journey harness is accepted when each of these holds. The parenthesis names
what enforces it; "convention" means a reviewer does.

1. **It fails; it never skips.** A stack it cannot reach, an agent that never
   reaches `running`, a turn that never answers — each *is* the finding, and it
   is reported as a failure that names the URL or agent tried
   (`tests/journeys/conftest.py::journey_client`, `journey_agent`).
2. **Preconditions are checked once, loudly,** before any test runs, so a
   broken stack is one failure with a cause rather than forty confusing ones
   (the same fixture).
3. **It touches nothing it did not create.** Every agent is named
   `pytest-ephemeral-journey-<random>` and torn down by that name; teardown is
   idempotent, so a crashed run leaves the tier re-runnable
   (`journey_agent`, `delete_agent_idempotent`).
4. **Synchronisation is a deadline poll, never a sleep** —
   `poll_until(predicate, deadline_s=…, describe=…)`; a `sleep` used as
   synchronisation fails review.
5. **It has a runtime budget, and a timeout is a failure**
   (`run_tier journeys 900` in `tests/run-full.sh`; `timeout-minutes: 30` in
   `journey-smoke.yml`).
6. **It is declared before it is built.** The promise is a record in
   `tests/journeys/catalog.yaml` — `built: false` is legal and visible — and
   `harness:` may only name a file that exists
   (`tests/unit/test_2338_journey_catalog.py`).
7. **It cites invariant ids and never restates them;** every id must resolve to
   a catalog entry through the shared parser
   (`tests/unit/_invariant_catalog.py`, checked by test_2338 and test_2337).
8. **The PR that adds or extends a promise says so** on its `Journey Impact:`
   line; `new:` obliges a skeleton in the same PR, and a `strict=True` xfail
   asserting the journey's invariants is enough
   (`journey-impact.yml`, `.github/PULL_REQUEST_TEMPLATE.md`).
9. **Its tier is chosen by cost, not importance.** A journey that needs a fresh
   host is `live-stack` and gates the release cut; one a job can stand up is
   `journey-smoke` and gates every PR; a long run is `soak` (the catalog's
   `tier:` field, values validated by test_2338).
10. **Failure output names the broken promise** — "agent `x` was created but
    never reached `running` within 90 s" — never a bare status comparison
    (convention, from #2336).
11. **A credential-bound journey asks the INSTANCE, never the harness host.**
    Rule 1's one sanctioned exception is a journey that needs a real model
    answer (J03's first turn; J10's "I can read what they said" and "every
    fan-out subtask completes"). It decides through the single helper
    `tests/journeys/conftest.py::skip_unless_agent_can_answer`, which requires
    **both** instance-side reads:
    the **callee's own** `auth_mode` from
    `GET /api/subscriptions/agents/{name}/auth` (which credential the agent is
    routed to), **and** `claude_auth_configured` from
    `GET /api/settings/feature-flags` (whether the instance actually holds one —
    a non-empty platform key or a registered subscription). Either read alone is
    insufficient, and each failure mode has been observed:
    reading `ANTHROPIC_API_KEY` from the pytest process gates on the harness, so
    a subscription-authenticated stack skipped permanently and invisibly
    (#2812); gating on `GET /api/subscriptions` being non-empty describes the
    instance rather than the callee, which would turn that permanent skip into a
    false failure when a freshly created ephemeral agent never gets a
    subscription assigned; and gating on `auth_mode` alone fails the journeys on
    the credential-free CI stack, because `use_platform_api_key` is a per-agent
    ROUTING FLAG — an agent reports `api_key` when there is no key to use.
    A stack whose credential is present but INVALID passes both reads and FAILS
    rather than skipping; that is rule 1, not an exception to it.

## Evidence bar for a test — it executes the path (#2829)

The harness bar above is about *journeys*. This one is about every test in every
tier, and it exists because three of five ejections on the 2026-09-15 merge
train — the third train running — were tests that prove the code was
**written** rather than that it **runs**. All had green CI; all were present,
well-named and numerous. Nothing in the pipeline distinguishes "asserts the
behaviour" from "asserts the source", so the reviewer sees coverage.

Three spellings, all of which pass identically when the code above throws the
result away:

1. **Source-text regex** — `readFileSync` + `toContain`, `inspect.getsource`,
   `read_text()` + `.index(...)`, a slice anchored on a comment string. #2811's
   interceptors, `storage` listener and 401 handler were pinned this way;
   restoring the reported bug left 2937 tests green.
2. **A tautology** — a bound check parameterised at the one value where the two
   candidate bounds coincide (`t + 310 >= t + 310`). #2817's marker test.
3. **An unverified rationale** — a claim about what CI would do, asserted in a
   docstring or a `learnings.md` entry, never negative-controlled. #2805's
   SQLite rebuild ran a `DROP TABLE` at boot on every install for a guard that
   a one-line control showed was blind.

The rule, and what enforces it:

- **Every changed value has a live consumer, and a test executes the path to
  it.** Two greps decide nearly every case, and the second is the one that
  matters: (a) `grep -nE 'readFileSync|inspect\.getsource|read_text\(\)|\.index\(|toContain\('`
  over the changed test files says whether the assertions are source-text — a
  *question*; (b) `grep -rn '<symbol>' src/` says whether anything outside the
  definition and the test reads the value — "definition + test only" *is* the
  finding. A frontend `ref` declared, bound to a child and never assigned is
  conclusive from that grep alone (#2619). (`/review` Step 2.5, `/validate-pr`
  §5.4.)
- **A source-text test is a *guard*, and is fine, when its live consumer is CI
  itself** — a workflow YAML, a vendored-copy parity, a route table. #2819 was
  six substring matches and was correctly kept because an Actions run on the PR
  proved the workflow registered; #2811 was the same shape over a module nothing
  imports and was correctly ejected. The discriminator is the consumer, not the
  assertion style.
- **A component is a live consumer that the harness CAN execute (#2918).** Two
  PRs on the 2026-09-20 train and three on the one before put the pure layer
  under executing tests and the wiring/gate layer — a fleet-delete
  confirmation's `canRemove`, a modal's Esc/focus-trap — under source-text
  regexes, each stating that this repo's vitest cannot mount. It can:
  `vitest.config.js` carries `plugins: [vue()]`, `jsdom` and `@vue/test-utils`
  for a per-file `// @vitest-environment jsdom` opt-in (precedent:
  `portalThemeSwitch.spec.js`). For a predicate that gates a destructive verb,
  a keyboard contract or a store write, source-text-only coverage is ❌, and
  `tests/unit/sourceTextRatchet.spec.js` makes the direction mechanical: a new
  spec reads no SFC source unless it says why with `@source-text-pin: <reason>`.
- **A bug fix's evidence is a mutation.** Revert the fix from a scratch copy
  (never `git checkout --` over uncommitted work), run the new tests, show
  which go red, restore byte-identical, name the test in the PR's `Mutation:`
  line. A fix whose tests stay green with the fix reverted has no regression
  test, whatever the file is named. (`.github/pull_request_template.md`;
  `/implement`'s done-criteria.)
- **A bound test asserts the relationship at a value where the bounds differ**,
  never a literal at the coincidence.

## Pointers — what lives where

| You are looking for | It lives in |
|---|---|
| the invariant definitions and the live canary set | [orchestration-invariant-catalog.md](orchestration-invariant-catalog.md) — definitions are its `**X-NN**` entries; the *Canary mapping* table is the join to `src/backend/canary/` |
| the promise list, and which promises have a harness | [tests/journeys/catalog.yaml](../../tests/journeys/catalog.yaml) → generated [JOURNEYS.md](JOURNEYS.md) |
| how to run the backend suites: env vars, tier wall times, friction recovery | [tests/README.md](../../tests/README.md) |
| how to run and tag the Playwright specs, and the fixture-agent contract | [src/frontend/e2e/README.md](../../src/frontend/e2e/README.md) |
| what each test file covers | [tests/registry.json](../../tests/registry.json) — it indexes tests; the journey catalog indexes promises, and the two are linked, never merged |
| the 1.0 system chains (J15–J19) — how to run them and read their go / no-go report | [tests/system_chains/README.md](../../tests/system_chains/README.md) |
| the click-through scenarios and their run reports | [phases/INDEX.md](phases/INDEX.md); `ui-sweep/` (created by the first sweep) |
| a feature's own test record | beside that feature's docs — e.g. [PULL_MIGRATION_TESTING.md](../planning/PULL_MIGRATION_TESTING.md) next to the pull-migration status |
| the manual runbook for one feature | that feature flow's `## Testing` section under `docs/memory/feature-flows/` |
| the charters | epic #1850 (CI health and journey coverage) and #1259 (execution correctness) |
| retired plans, reports and guides | [docs/archive/testing/](../archive/README.md), indexed with what superseded each |

## Where a new testing document goes

- **Guidance about how we test** goes *here*. If this file cannot hold it as a
  section, it is probably a feature flow or a README, not strategy.
- **A promise** goes in `tests/journeys/catalog.yaml`; **an invariant** goes in
  the catalog as a `**X-NN**` entry with a `Signal:`; **a test** goes where
  [tests/README.md](../../tests/README.md#where-does-a-new-test-go-1895) says.
- **A feature's test plan or record** sits beside that feature's documentation,
  not in `docs/testing/`.
- **A click-through scenario** is a phase under `phases/`; **a sweep report** is
  written by `/ui-sweep` into `ui-sweep/`.
- **Anything dated or superseded** moves to `docs/archive/testing/` with a row
  in [the archive index](../archive/README.md). Testing records are archived,
  never deleted (#2339); a planning document may be deleted once a successor
  states everything it did (#2657).

The guard (`tests/unit/test_2339_testing_docs_consolidated.py`) fails CI when
a new file appears at the top of `docs/testing/`, when a subdirectory other
than `phases/` or `ui-sweep/` appears, when a link here stops resolving, when
this file copies a run of lines from a README or the catalog, when it defines
an invariant, when a runner tier or a test-running workflow exists that this
file does not name, or when a live file still points at a retired path.

## Known gaps

- The sibling directories (`security`, `scheduler_tests`, `git_sync`,
  `agent_server`) run in the nightly sweep and locally, not per PR; the
  placement rule that keeps new unit-safe tests out of them is in
  [tests/README.md](../../tests/README.md#where-does-a-new-test-go-1895).
- Property-based coverage is partial (#1771); the chaos and load layers are
  unbuilt.
- How many promises have a green harness is a report-time number: read
  [JOURNEYS.md](JOURNEYS.md), never this file.
