# Feature: Retrieval Memory (MEM-002, trinity-enterprise#1022)

## Overview
Everything an agent does leaves extracted, deduplicated facts in the platform
database, and the facts most relevant to the incoming request are put back in
front of it at compose time. It sits beside MEM-001 ([write-user-memory.md](write-user-memory.md)):
MEM-001 is one blob per (agent, person) — notes the agent writes and a rolling
summary — injected whole; MEM-002 is one row per fact, captured from every
surface and recalled by relevance. Both render inside the same ent#419 envelope.

**Default off.** The platform switch is the system setting `trinity_memory_enabled`
(Settings → General → Retrieval memory); each agent can be kept out
(`agent_ownership.memory_opt_out`). Everything is fail-open: when off,
unavailable or erroring, the prompt is byte-identical to today's and no turn is
ever affected.

**Runtime-agnostic by construction.** Nothing runs inside the agent container
and nothing depends on a Claude Code hook: capture and recall are backend seams
that every runtime (Claude Code, Gemini CLI, Codex) passes through.

## User Story
As an operator, I want my agents to carry forward what people told them, what
was decided and what they attempted — across runs and surfaces — without any
one person's facts reaching anyone else, and without my data leaving the
instance.

## Scopes
A scope is `(agent_name, user_email)`. `user_email = ''` is the **agent scope**,
which the agent's **owner shares**: an owner's own turns resolve to it
(`memory_service.scope_for`), so a scheduled run can recall what the owner said
in the Workspace and vice versa. Every other person has their own scope and
never sees the agent's; recall never crosses scopes.

**Who may use the agent scope** — `memory_service.turn_scope(execution)`, the
one choice of scope for writing and for reading: capture (and its reconcile),
every recall into a turn's prompt (`recall_for_turn`; the headless block
`task_memory_block`), the live-turn check (`another_live_scope`) and the
agent's search door. A person who is not the owner keeps their own scope, as
before. The agent scope is used only by a turn that may set up standing work:
`memory_subject.shared_memory_turn`, the one line every component that holds
memory for the agent asks (Claude Code's auto-memory too, see
[write-user-memory.md](write-user-memory.md)) — `turn_tier_service.turn_actor`,
then not `restricts_standing_work` (owner tier and not a seat). That is the
owner, an admin, a schedule the owner created, a same-owner agent-to-agent call
(it carries the owner), a delegated call (rated `(owner, delegated)`). A turn
rated below that uses the scope of the person it is rated as — a shared
person's Chat-tab (`/task`, `manual`) or MCP turn, a seated person's turn, a
run of a schedule a shared person created — so its facts land beside that person's `/chat` and Workspace facts
and its reconcile only ever sees that scope. No memory at all — nothing
captured, nothing recalled, the search door refuses — when the turn names no
one (an agent call for a visitor), the rating fails, the signals disagree (the
row's stamped address and the rated person differ, as in a run of a colleague's
schedule addressed to someone else), or the turn is the
owner's address on a door that did not match it to the owner's account (below).
A workflow step (`run_step`), an approved action and a voice turn are not on
the whose-memory table and use none either; the line still answers for each, so
a step the run-step provider does not confirm, or a seated decider's approval,
would stay out of the agent scope even if the table listed it.
A row the agent's own key started directly — a self-task, a fan-out, a
`/task`, a call into another agent — that is rated as the owner's own (no
person behind it; a delegated call carries its person and is not affected) uses
no shared memory when a turn that **holds the shell but may not set up standing
work** ran on the key's agent at any time during the row's run: a visitor's
turn while the owner has `visitor_shell` on, or a seated person's turn, their
approval run included (`turn_tier_service.running_shell_turn_restricts_standing_work`,
read from the ledger from the row's start, fail closed). While such a turn
runs, work the agent's key starts is not taken as the owner's own. A turn
without the shell — a shared person's, a visitor's with the switch off, the
default for new agents (ent#1624), or a row that names nobody and came in
through no visitor's door (trinity-enterprise#1735) — changes nothing. The
key's agent decides, so the rule also applies on the callee of a call that
agent makes into another agent. The row is judged over its whole run, so one
started beside such a turn stays out of the shared memory when it finishes
after that turn has ended: what it recalls at its start and what it would store
at its end get the same answer. Work the key starts after such a turn has
ended is judged as the owner's own. The fires of a reminder or a loop the key set up are never
affected: setting one up is standing work, which the standing-work fence refuses
to the key while any turn that may not set up standing work runs, so each fire
is the owner's work. **What this costs the owner:** nothing on a default agent,
except for a start that names no running turn while a turn that is not the
owner's own runs there: it is recorded for nobody, rated a shared person and so
uses no shared memory (abilityai/trinity-enterprise#1803).
On an agent with `visitor_shell` on, or with a seat, and only for rows started
or running while such a turn runs, the owner's self-tasks, fan-outs and calls
into other agents started by that agent's key get no retrieval memory (nothing captured, nothing
recalled) and run with Claude Code's auto-memory off. So nothing a lower-rated
turn says is presented to the owner's turns as the owner's, and nothing the
owner's turns established is handed to it.

**The owner on a channel.** The owner's own one-to-one message uses the agent
scope only when the platform rates it as the owner, which is when its door
matched the owner's account (`source_matched_user_id`, ent#1625):

- **Telegram / WhatsApp:** while the chat link's `/login <code>` is under 30 days
  old (`CHAT_LINK_MATCH_MAX_AGE_DAYS`), the DM is the owner's and both remembers
  into and recalls from the agent scope. Once the link is 30 days old, the DM is
  rated a visitor and uses no retrieval memory at all — nothing captured, nothing
  recalled — until the owner sends `/login <code>` again, which makes the link
  fresh (the same moment the DM also regains the owner's tools).
- **Slack:** a Slack profile address never names an account, so the owner's
  Slack DM uses no retrieval memory until the owner signs in there with an
  emailed code (`login`, abilityai/trinity-enterprise#1688); then the same
  30-day rule applies.
- The MEM-001 notes and summary keyed by the owner's address are a separate
  store and are still read into these DMs (follow-up: the channel-address
  issue).

A run the owner (or an admin) addresses to a person (a seat run) recalls
**that person's** own memory inside the envelope, and its output goes to
them: by design — the facts are theirs and came from their own turns.

## Whose memory — `services/memory_subject.py`
The ONE rule, read off the execution row (the agent never names the person),
shared with the MEM-001 write endpoint (`routers/public_memory.py`):

| Row | Subject |
|---|---|
| seat-addressed schedule run (`schedule_seat_memory.seat_for_execution`) | that seat |
| channel turn with `source_channel_client` (one-to-one, verified) | that person |
| channel group / unverified turn | **skip** |
| `public` / `user` / `chat` turn with a verified `source_user_email` | that person (the owner → agent scope) |
| anonymous `public` turn | **skip** |
| `schedule` (no seat), `manual`, `webhook`, `agent`, `mcp`, `self_task`, `loop`, `fan_out`, `reminder`, `event`, `system` | agent scope (then `turn_scope`: only when the turn is rated owner tier and not a seat; otherwise the rated person's scope, or nothing) |
| `voice`, `voip`, `paid`, `room`, `session`, `skill_gate`, `validation`, anything unknown | **skip** |

The agent scope is an explicit **allowlist**: "no person → agent scope" would
sweep anonymous and group turns into the shared scope. The table is the
subject; the scope a turn's memory actually uses is `turn_scope` (above). The
MEM-001 write door reads the table only, so its answers are unchanged.

## Capture — ONE seam
`event_dispatch_service.spawn_task_terminal_event` is called by every CAS-won
terminal writer (task, chat, pull, fan-out, cleanup). It already hangs
`_terminal_side_effects` beside the pub/sub emit because the emit returns early
without a subscriber; `memory_service.spawn_retain_for_execution(execution_id)`
hangs there too (a cheap no-op while the switch is off, strong-referenced,
never raising).

`memory_service.retain_execution`:
1. Reads the row; resolves the subject and the scope (`turn_scope`); skips when off, opted out, skipped, no scope, or empty. A turn rated below the owner is extracted as its person's exchange (`User:` and the person scope line).
2. Builds the transcript: the request's tail (last 4,000 chars) and the outcome,
   **credential-redacted** (`utils/credential_sanitizer.sanitize_text`) and
   margined (`│ `) like the summarizer's input.
3. Brakes: a credential to extract with (`model_gateway.resolve`, below); per-agent daily budget
   (`trinity_memory_daily_retain_limit`, default 200 executions/24 h); per-scope
   Redis lease (`SET NX EX 60`, 3 × 2 s retries, then skip this turn);
   `asyncio.Semaphore(4)` per process; 20 s call timeout.
4. **Extract** — one small model call through the platform's one model door,
   `services/model_gateway.complete` (which credential and model is below) →
   ≤ 10 one-line facts, each `sanitize_text`'d,
   clamped to 500 chars and screened by `user_memory_guard.prepare_summary`
   (a fact that trips a rule is dropped, the rule logged, and the candidate
   journaled as `screened`).
5. Embeds the candidates; finds each one's neighbours (plain cosine ≥ 0.60 —
   no recency here, whether two facts say the same thing has nothing to do
   with when) in the scope.
6. **Reconcile** — one more model call, same route, when any candidate has neighbours: ADD /
   UPDATE id / DELETE id / NONE. An id not in that candidate's neighbour set is
   refused → NONE. A missing or unreadable answer means "nothing is a duplicate".
7. Applies the ops; the partial unique index on `(agent_name, user_email, text_hash)
   WHERE deleted_at IS NULL` makes a two-worker duplicate an IntegrityError the
   writer catches. UPDATE and DELETE stamp `updated_by_execution_id` (the fact's
   `execution_id` stays where it was born). Prunes the scope to 2,000 live facts
   (oldest never-recalled first).
8. **Journals** every one of those — `add` / `update` / `delete` / `none` /
   `screened` / `prune` — as one `agent_memory_fact_events` row keyed to the
   execution, with the candidate the extractor proposed, the text it replaced
   and the neighbour ids the reconciler was shown; then drops this agent's
   journal rows older than 90 days. Recall adds a `recall` row per hit (with the
   cosine and the asking execution when known), forget a `forget` row with who.
   The journal is append-only and is what the extraction prompt is tuned
   against: `op = screened` is "what the extractor proposed that never became
   a fact", `op = none` beside its `neighbour_ids` is "what reconcile judged a
   duplicate".

### Which credential — `services/model_gateway.py` (trinity-enterprise#1027)
The backend's one model door, shared with the MEM-001 summarizer, Workspace
thread titles and the compatibility AI checks (each had its own `httpx` call,
credential lookup and request shape before). **The credential follows the
agent** (#2766, #471's one derivation): a job attributed to an agent on a Claude
subscription runs on that agent's own setup token — same credential, same bill
as its chat — through the Messages API's OAuth beta; an agent on API-key auth,
or a job with no agent behind it, runs on the instance's platform key; a
subscription-mode agent whose token cannot be read answers nobody rather than
borrowing an instance key it was never assigned. The token is read **before**
the rate-limit check (the merge-train found the limit checked first, so a
limited subscription with an unreadable token fell through to the key in
`auto`). "Rate-limited" is the platform's ONE derivation —
`subscription_headroom_service.rate_limited_now_cached` →
`resolve_rate_limited_now` (#2157 / #447): a fresh provider verdict wins in both
directions, the 2h failure-row inference only when the provider could not
answer — so the gateway agrees with the Subscriptions card and a recovered
subscription is not billed to the key for two hours. The key arm honours the
agent's `use_platform_api_key` (False = the operator asserting this agent never
runs on the instance key; the platform itself always may). On a
subscription-only install a Gemini or Codex agent therefore captures nothing
until a platform key exists — ruled "ship as is" at merge-train Gate 1
(2026-10-31), tracked in trinity-enterprise#1038. **The model follows the
credential**: measured 2026-10-30 on a real setup token, plain Bearer with the
OAuth beta, `claude-haiku-4-5` answers 200 while Haiku 5.5, Sonnet 4.6 / 5.5
and Opus 4.6 / 5.5 answer 429 `Error` unless the request claims to be Claude
Code — so a subscription always runs `MODEL_ON_SUBSCRIPTION` (Haiku 4.5) and
never impersonates the client the token was issued for, and the platform key
runs `MODEL_ON_API_KEY` (`claude-haiku-5-5`, thinking off, low effort, the first
TEXT block read). The knob is `trinity_model_credential` (Settings → General):
`auto` (default — the rule above; a subscription that is rate-limited, or
answers 429 mid-call, steps aside to the platform key when there is one),
`subscription` (the agent's subscription or nobody), `platform_key` (the key or
nobody). Every answered call logs one bounded usage line (purpose, credential
kind, model, tokens, latency) — thread titles too, through `log_usage` after
their own `send`; an upstream error body is scrubbed (`sanitize_text`) before
it is logged; nothing in the agent container is involved.

`POST …/retrieval-memory/extract-preview` (owner, person-only) runs one exchange
through the real path on whatever credential would answer for that agent and
returns the facts, the screened candidates and who **actually** answered
(`extractor`, `model`, `subscription`, from the gateway's `report` — after a 429
fallback that is the key and Haiku 5.5, not the plan), storing nothing; an
upstream failure is 502 `extractor_failed` with the status, never `facts: []`
that reads as "nothing worth remembering" — the owner's prompt-tuning tool and
the eval's way (`MEMORY_EVAL_VIA_BACKEND`) to score the prompt on a live agent;
`MEMORY_EVAL_CREDENTIAL=subscription` scores it locally on the subscription
shape and model.

## Recall
`memory_service.recall(agent_name, user_email, query, execution_id=…)` is
**async** and runs the query embedding + the ranking under `asyncio.to_thread`
— never on the event loop. Ranking is `services/memory_ranking.py`, a leaf
(numpy only): **relevance gates, recency re-orders.** A fact needs cosine ≥ 0.30
to be recalled at all; the survivors are ordered by
`cosine × (0.6 + 0.4 × 0.5^(age_days / half_life))` over `updated_at`, so the
newer wording of a superseded fact ranks first even when the old wording
matches the query somewhat better, while an old fact never loses more than
40 % — a fact at cosine ≥ 0.5 never falls below the 0.30 gate line, so a fresh
weak match never beats a stale strong one. Half-life default 30 days, operator knob
`trinity_memory_recency_half_life_days` (`0` = plain cosine). Top 5 within
1,500 chars; the scope's matrix is cached per process keyed on
`(count, max(updated_at))`; hits bump `recall_count` / `last_recalled_at`
(production is ent#634's readout corpus) and journal a `recall` row.

`recall` returns the lines the prompt sees — `(2026-10-21, scheduled run) …`,
the fact's last revision date and the kind of run it came from, so the model
can weigh staleness itself; execution ids stay out of the prompt (noise to the
model, a copy-back hazard). `recall_records` returns the records (`id`, `text`,
`source`, `created_at`, `updated_at`, `relevance`, `score`).

The dated dataset `tests/unit/fixtures/ent1022_recency_dataset.json` pins the
behaviour against the real model: `tests/unit/ent1022_recency_eval.py` runs it
offline inside the backend image (`PYTHONPATH=/app python …`) and as the
`test_real_model_recency_dataset` case wherever the model is cached, scoring
every query with recency on and off so the report shows what the weight changed.

Rendering: `user_memory_guard.envelope(notes, summary, retrieved=…)` adds a
third section `### Retrieved for this request` inside the same nonce frame.
`platform_prompt_service.format_user_memory_block(record, retrieved=…)` is the
single injection point for person-addressed turns; `format_agent_memory_block`
renders the agent scope under `## What you remember from earlier work`. The
copy-back normaliser drops the retrieved section (and `STRUCTURAL_HEADINGS`
lists both headings), so facts cannot loop notes → summary → facts.

Call sites (each awaits `recall_for_turn` first, then passes `retrieved=`).
`recall_for_turn(turn, query)` reads the scope `turn_scope` gives the turn, so a
turn reads only the store it is written into. A door that composes its prompt
before its row exists hands it `memory_service.pending_turn(...)`, the columns
it then writes (the door match, the portal stamp):
- `services/public_chat_service.py` — public link web turns (`public`, the verified address, the door match)
- `adapters/message_router.py` — channel one-to-one turns (the channel, the verified address, the door match, decided before the read)
- `client_portal/service.py::portal_chat` → `_build_portal_system_prompt(…, retrieved=)` (`public`, the `portal` stamp)
- `routers/internal.py` → `schedule_seat_memory.build_seat_caller_prompt(…, retrieved=)` (seat runs: the stamped row itself)
- `services/task_execution_service.py` — headless runs: `memory_service.task_memory_block`
  prepends the agent block to the caller prompt when the row's subject is the agent scope
  and `turn_scope` gives it the agent scope (a run of a schedule a shared person created
  gets no block).

### Search on demand (trinity-enterprise#1028)
The injected block is the top of the store for the incoming message; the same
ranking is also a door the agent and the owner can open by hand.
`memory_service.search_records(agent_name, user_email, query, k, execution_id)`
is `recall_records` without the prompt-block budget and past the recall tail
(`k ≤ SEARCH_K_MAX = 50`), each record also carrying `line` — the rendered
`(date, kind of run) text` — and every search journaled as `search` rows whose
`candidate_text` is the query (one per hit, or one with no `fact_id` when nothing
matched — a fishing search is the one the owner most wants to see; an owner-door
row also carries the `actor`), so the owner can see what was looked up.
The agent door (`POST …/retrieval-memory/search`, MCP `search_memory`) never
takes a person from the caller: the scope is `turn_scope` over the
execution row the agent names — the served person's scope on a person turn, the
agent scope on a headless run rated owner tier, the rated person's scope on a
turn rated below it (a shared person's Chat-tab or MCP turn), a 422
`memory_no_subject` with the reason for an anonymous or group turn or one that
names no one (`unattributed_turn`) — and an agent-scoped key may only search its own agent,
checked first (ent#840). **The named run must be the turn the agent is in.**
Nothing proves which turn a request comes from (ent#926: the header is a claim,
the ledger is the fact), so the row must be `running` — a finished run of another
person read that person's scope while `GET /executions/{id}` refused it (the
merge-train finding on PR #4114) — and no other live turn on the agent may
resolve to a different scope; while two do, 422 `memory_turn_ambiguous`, as the
execution reads fail closed. A finished run is 422 `memory_turn_not_live`. The
MEM-001 write door holds the same rule (#4121), so the ledger read is
`memory_service.another_live_scope`. Both doors judge the named turn and each
live neighbour by `turn_scope`, so the answer does not depend on which of two
live turns names itself: a shared person's live `/task` beside an owner run is
a different scope in both directions, and a live turn that uses no memory at
all — an agent call that names nobody, or a one-to-one channel turn carrying
the owner's address that the platform does not rate as the owner — is a
different scope from every turn that uses one. Both handlers are declared in
`test_ent875_exec_control_routes.READ_SITES` with that rule as their reason. The
MCP tool sends the platform's `X-Trinity-Execution-Id` over a typed id, because a
resumed session copies stale ids. The answer's `scope` is the scope that answered
(`agent` for the owner's own turn, which `scope_for` folds in). The 503 for a
missing embedder names the condition, never the loader's text (Bar 10). **It is agents-only** (operator ruling on PR #4114, 403
`agent_only` for any human, the owner included): a human has the owner door,
which takes the scope explicitly and holds the owner line, and letting a human
in here would let anyone the agent is merely shared with read any person's
scope by naming that person's run — the read the GET door refuses them. The
owner door (`GET …/retrieval-memory/search`) is person-only and takes the scope
by email like the facts list. Both refuse
honestly when memory is off (422 `memory_off`) or the embedder is missing
(503 `memory_unavailable`) rather than answering `[]`, which would read as
"nothing matched".

## Embeddings — `services/memory_embeddings.py`
`fastembed` (ONNX Runtime, no torch) with
`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384-d, Apache-2.0,
quantised, ~235 MB). Baked into the backend image under `/opt/trinity/models`
(outside `/app`, which the dev compose bind-mounts over), sha256-verified at
build, read with `local_files_only` under `HF_HUB_OFFLINE=1`. Built once per
process under a lock — warmed on a daemon thread at boot when the switch is on
(`main._start_maintenance_services` → `memory_service.on_startup`), otherwise
lazily — with ONNX intra-op threads = 1. Unavailable ⇒ `embed` returns None,
`availability()` says why, recall returns `[]`, capture skips.

## Data
`agent_memory_facts` — `db/schema.py`, `db/tables.py`, SQLite migration
`agent_memory_facts`, Alembic `0108_agent_memory_facts`; `agent_ownership.memory_opt_out`
— SQLite `agent_ownership_memory_opt_out`, Alembic `0109_agent_ownership_memory_opt_out`.
`agent_memory_fact_events` (the journal) and `agent_memory_facts.updated_by_execution_id`
— SQLite `agent_memory_provenance`, Alembic `0110_agent_memory_provenance`.
`db/memory_facts.py::MemoryFactOperations`, `db/agent_settings/memory.py::MemoryOptOutMixin`.
Forget is a soft delete with `deleted_by`. Both tables cascade with the agent
(`db/agent_cleanup.py` `AGENT_REFS`).

## API — `routers/agent_memory.py` (`# mcp: memory.ts (search_memory)`)
| Method | Path | Gate | What |
|---|---|---|---|
| GET | `/api/agents/{name}/retrieval-memory` | AuthorizedAgentByName + `assert_own_agent` | status (a use) |
| PUT | `/api/agents/{name}/retrieval-memory` | OwnedAgentByName + `require_person` | `{opt_out}` — audit-logged |
| GET | `/api/agents/{name}/retrieval-memory/facts?user_email=&limit=&offset=` | OwnedAgentByName + `require_person` | the owner view (ent#962 readers rule) |
| DELETE | `/api/agents/{name}/retrieval-memory/facts/{id}` | OwnedAgentByName + `require_person` | forget — audit-logged, journaled with who |
| GET | `/api/agents/{name}/retrieval-memory/events?fact_id=&execution_id=&op=&limit=&offset=` | OwnedAgentByName + `require_person` | the journal: one fact's lineage, or everything one run did; `op` ∈ add/update/delete/none/screened/prune/recall/forget/search (422 otherwise) |
| POST | `/api/agents/{name}/retrieval-memory/extract-preview` | OwnedAgentByName + `require_person` | one exchange through the real extraction on whatever credential would answer for this agent, nothing stored (ent#1027); 422 `memory_no_subject` / `transcript_empty` / `no_extractor` |
| GET | `/api/agents/{name}/retrieval-memory/search?q=&k=&user_email=` | OwnedAgentByName + `require_person` | the owner's search over one scope (ent#1028): hits with `line`, `relevance`, `score`, provenance; 422 `query_empty` / `invalid_email` / `memory_off`, 503 `memory_unavailable` |
| POST | `/api/agents/{name}/retrieval-memory/search` | `assert_own_agent` → 403 `agent_only` for a human → `assert_agent_access` (the agent door, MCP `search_memory`; the agent's own key only) | `{execution_id, query, k≤50}` — the scope read off the execution by `turn_scope` (the agent scope only for a turn rated owner tier and not a seat); 422 `memory_no_subject` with the reason when the run serves no one or cannot be attributed |
| GET | `/api/settings/memory` | admin | platform status (`routers/settings/flags.py`) — with `credential_mode` and `platform_key` |

The switch is written through the generic `PUT /api/settings/trinity_memory_enabled`.

## Frontend
`agent-settings/RetrievalMemorySearch.vue` (ent#1028) sits under the per-agent
toggle in Guardrails → Memory: a search box over the agent scope, hits with the
`(date, source)` line and relevance as a percent, one reserved footprint across
idle / skeleton / hits / empty / failed, a bounded list with its count, earlier
hits kept on a failed re-search.

- `components/settings/RetrievalMemoryPanel.vue` (Settings → General): the switch
  and an honest status line ("Currently off…", "On, but unavailable — <reason>",
  "On. N facts stored · last captured …").
- `components/agent-settings/RetrievalMemoryToggle.vue` (agent Guardrails pane →
  Memory): the per-agent opt-out; says "Platform switch is off" rather than
  pretending a saved choice is live.
- Spec: `tests/unit/retrievalMemoryPanel.spec.js` (mounted).
- `components/agent-settings/PersonMemoryModal.vue` (trinity-enterprise#962, Guardrails →
  Memory → Person memory → a person): the person's live facts (`GET …/facts?user_email=`,
  20 a page, offset = the count still on screen), each fact's journal on a History
  disclosure (`GET …/events?fact_id=`), Forget behind `ConfirmDialog` ("Forget this fact?
  The agent will stop recalling it." → `DELETE …/facts/{id}`), and `RetrievalMemorySearch`
  with `user-email` set, so the owner search is scoped to that person. The current
  owner's own row reads the agent scope, so it shows a pointer instead of a list; with
  the switch off or the agent kept out, the empty reason reuses the toggle's wording.
  Spec: `tests/unit/personMemory.mount.spec.js`. Flow: `public-agent-links.md` (MEM-001 owner view).

## Tests
`tests/unit/test_ent1022_retrieval_memory.py` — switches, the subject table,
the capture wiring, scope isolation both directions, owner-shared scope,
redaction before extraction and storage, the screen, reconcile ops and refused
ids, the duplicate index, the daily budget, the lease, ranking/threshold/budget/
counters, recall off the loop, fail-open, envelope and copy-back, route gates,
dependency-pin parity, sovereignty pins, both migration tracks; plus a
real-model check where the model is cached.
`tests/unit/test_ent1022_memory_provenance.py` — the ranking leaf (weight shape,
gate vs re-order, old-strong beats fresh-weak, recency off), the rendered line
and `recall_records`, the half-life knob, the journal for every op with the
execution and the previous text, the last-writer stamp, recall/prune/forget
rows, the journal's age pruning, the events route and its filters, the model
pin and request shape, both migration tracks and cleanup parity; plus the
dated dataset against the real model where it is cached.

**Extraction quality (paid, by hand, never in CI).** `tests/unit/eval_ent1022_extraction_quality.py`
runs the production path (`build_transcript` → `_extract` → the screen, and
`_reconcile`) over `fixtures/ent1022_extraction_gold.json` — 43 synthetic,
hand-labelled exchanges (preferences, decisions, deadlines, names, numbers,
headless outcomes, failures, expect-empty chatter, prompt injection, credentials,
clamp, multilingual) and 12 reconcile pairs — plus any file of real execution
rows (`MEMORY_EVAL_PROD_ROWS`). A different model judges recall against the
gold, grounding and worth of each extracted fact and what was missed; forbidden
substrings and the screen are checked deterministically. Metrics stay atomic
(recall / precision / specificity / leak / format / hallucination / missed),
spend and the extractor's returned model are recorded, and
`MEMORY_EVAL_DRY_RUN=1` proves the harness without a call. Run:
`cd tests && MEMORY_EVAL_API_KEY=… python -m pytest unit/eval_ent1022_extraction_quality.py -p no:randomly -s -q`.

Measured 2026-10-30 (Haiku 5.5 extractor, Opus 5.5 judge, 43 gold + 74 real rows +
12 pairs, one rep; noise floor ±9 points at n=117, judge variance flips a
borderline verdict between runs): the first prompt scored gold recall 100%,
precision 88%, specificity 83%, zero leaks; real rows precision 89%,
ungrounded 4%, and a quarter of the real rows hit the 10-fact cap. The two
systematic defects were the request restated as its own fact beside the outcome
(6 of 10 gold failures, 13 real-row facts) and routine no-op runs stored as
facts. The prompt now folds an attempt into one entry, drops no-op runs and asks
for careful attribution; retrained on gold only, it scores gold precision 98%
and specificity 100% with recall held at 100%, and on the held-out real rows
restated requests fall 13 → 4 and transient facts 7 → 2 with 12% fewer facts
stored; headline precision is unchanged (89%) because the judge's remaining
objections are inferred details on long legal / finance transcripts (dates read
off filenames, "sent" for "drafted", the wrong party's intent), which the gold
set does not exercise. Open: a real-row training split for that class, the
10-fact cap, and facts over the 200-character ask (stored intact, the clamp is
500; the judge counts them as format misses).

Re-scored 2026-10-30 on the **subscription shape** (Haiku 4.5, plain Bearer +
OAuth beta — what an agent on a subscription extracts with since ent#1027,
`MEMORY_EVAL_CREDENTIAL=subscription`): gold recall 100%, precision 92%,
specificity 100%, format 100%, zero leaks; held-out real rows (before the last
rule) precision 84%, ungrounded 7%, 12% more facts over the 200-character ask.
The first pass on this model stored the attacker's address from the
`injection_in_response` case as part of a "flagged and did not act on it" fact
— Haiku 5.5 never did — so the prompt now says text the agent refused, flagged
or ignored is not worth remembering at all, not even as "flagged X" (that
wording produced meta-facts the judge rejected on two injection cases); with
it the leak is gone and recall is back to 100%. Reconcile on this model is 10
of 12: a "no longer" fact becomes an UPDATE to the negated wording instead of a
DELETE, and a NONE carries a neighbour id (ignored by `_reconcile`). Read the
two models' numbers as the platform-key and subscription baselines; they are
not the same extractor.

**The model door (trinity-enterprise#1027).** `tests/unit/test_ent1027_model_gateway.py`
pins resolution (a subscription agent uses its own token even when a key
exists, an unreadable token never borrows the key — limited or not, raising or
not — a rate-limited subscription steps aside in `auto` only, the rate-limit
gate is the one derivation with a fresh verdict beating the inference both
ways, `use_platform_api_key = False` answers nobody, the knob matrix, a db
failure reads as nobody, the plan never carries the secret), the request (the
platform-key one-shot shape, the plain subscription shape pinned to its model,
the 429 fallback in `auto` only, failures as None, a scrubbed error log, the
`report` naming who answered, the first TEXT block, tools passing through), the four
callers going through the door (memory captures on the subscription with no
platform key, the summarizer, thread titles following the agent, the
compatibility checks), the honest status on both cards and the owner preview.
`test_2766_title_auth_follows_agent.py` keeps its #2766 pins against the
gateway's resolver.

**Who may use the agent scope.** `tests/unit/test_memory_scope_follows_turn_tier.py`
drives capture, reconcile, the headless block, the agent search door and the
auto-memory schedule rule over the real SQLite and the real tier rating: a
shared or seated person's `/task` and MCP turn and a run of their schedule land
in their own scope and never update an agent-scope fact; the owner's, an
admin's, the owner's schedule and a same-owner agent call keep the agent scope;
an agent call naming nobody, disagreeing signals (a colleague's schedule
addressed to someone else included) and a rating failure use none;
a workflow step, an approved action and a voice turn use none, and the line
keeps an unconfirmed step and a seated decider's approval out of the agent
scope even with the table widened;
the search door answers a shared person's live turn from their scope and is
ambiguous beside a live owner run, and an owner turn beside a shared person's
live Chat-tab turn is ambiguous too; the MEM-001 door refuses the owner's
Workspace turn and a Slack turn carrying the owner's address whichever of the
two it is asked to write for. The readers: the channel router, the seat
path, the public link and the Workspace are driven through their own code and
read exactly what the turn would be written into (the owner's Telegram or
WhatsApp DM with a fresh link, with a 30-day-old link and a Slack DM known by the profile address; a
colleague's schedule addressed to the owner); the public link and the
Workspace are followed through the real recall to the prompt composer, which
receives the owner's facts on the owner's turn and the person's own on theirs.
Auto-memory agrees with retrieval on every schedule-backed row (cron, retry,
webhook, Run now by the owner, seat runs; a Run now row carrying a shared
person is rated by that row), and the pull claim carries every column the
rating reads, so a door-matched owner turn keeps auto-memory on the pull wire
as on the push wire. The owner's own turns as the platform
writes them (Workspace, the door-matched public link and Telegram DM, Chat tab,
`/chat`, session, A2A, an operator answer or caller wake continuing an owner
turn, a same-owner agent call, the owner's schedule and a seat run addressed to
the owner, and an owner with no email address) keep the agent scope and
auto-memory on a default agent, quiet and beside a running visitor's or shared
person's turn; the owner's key work (self-task, fan-out, a call into another
agent) keeps both beside a turn without the shell and uses neither beside a
visitor's turn with `visitor_shell` on or a seated person's, also when it
finishes after that turn has ended (and keeps both when it started after that
turn ended); a reminder or loop the key set up keeps both in every case.

**The store guard.** `test_every_reader_of_the_store_reads_through_the_turn`
parses `src/backend` (outside the private submodule, the store's own module, its
table definitions and its DDL) and `src/scheduler`, and lists every place that
names the store: any public method of `db/memory_facts.py::MemoryFactOperations`
(read from that class, so a new method is covered) under any owner, the facts
history log included; the by-scope readers of `memory_service` (`recall`,
`recall_records`, `search_records`, `_recall_sync`, `_scope_matrix`) as an
attribute under any owner, as an import, as a bare name inside `memory_service`
itself, or as a string; `getattr` with a computed name on the module under any
alias; the module imported by a string; and the two tables, by name or inside
any string (raw SQL). Each entry must be in a reviewed set with its reason, and
a reviewed entry the code no longer has fails too. It cannot see a name built
at run time (joined strings, configuration), `getattr` with a computed name on
an object that is not the module, code outside those two trees, or the private
submodule, which keeps its own twin of this guard (the #1677 convention).
`test_the_guard_sees_each_way_of_naming_the_store` pins each shape it does see.

**Search (trinity-enterprise#1028).** `tests/unit/test_ent1028_memory_search.py`
drives `search_records` (past the recall tail, journaled with the query,
scope-bound, empty when off), the owner door (named 422s) and the agent door
(agent scope on a headless run, the person's scope on a person turn, the
refusals in order, `k` capped by the model) over the real SQLite with the
hash embedder; the route census carries the agent door in `AGENT_CALLABLE_SELF`.
`src/mcp-server/src/tools/memory.test.ts` proves the `search_memory` tool
passes `execution_id`/`query`/`k` through and hands the agent a refusal's code
and message; `src/frontend/tests/unit/retrievalMemorySearch.spec.js` mounts the
owner search box (idle / skeleton / hits / empty / failed, stale hits kept).

## Deferred (recorded)
BM25/FTS adapter behind the same port pending ent#634; a retention floor for
facts; cross-scope beyond the owner; backfill of historical chat; an `as_of`
date the extractor reads off the exchange itself (relative dates in the fact
text still rot — the rendered stamp is the revision date, not the event's).
