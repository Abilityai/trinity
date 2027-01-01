# Agent Custom Metrics - Feature Flow

> **Status (ent#476 epic, complete as of ent#479)**: a declared metric now has
> exactly one declaration path, one write path and one read path.
> `template.yaml metrics:` is parsed into a **per-agent registry** (ent#477),
> points are recorded through **`record_metrics`** (ent#478), and
> `GET /api/agents/{name}/metrics` **reads them back from the point store** with
> one staleness rule (ent#479). The `metrics.json` file is **retired as a
> source**: it is no longer read by anything, is never served as a current
> number, and an agent still writing one gets the **D-010** compatibility
> finding. `MetricsPanel.vue` was deleted as unreferenced in #2492; the renderer
> is now `DeclaredMetricsTiles.vue` (ent#479).

> **Updated**: 2026-01-23 - Verified line numbers and added Dashboard Widget system documentation (dashboard.yaml).

**Feature ID**: 9.9
**Status**: Implemented
**Date**: 2025-12-10
**Last Updated**: 2026-10-28 (ent#1006 — declare, edit and retire from the UI)

## The declared metric registry (ent#477)

The block an author writes is now read by the **backend**, validated, and
persisted per agent. That is what gives ent#478 a schema to validate recorded
points against and ent#479 definitions to render with.

```
template.yaml `metrics:`
  │
  ├─ create (github: / local: / snapshot import)
  │     crud.py resolver → tr.declared_metrics = metric_registry
  │                          .declared_metrics_from_template(...)
  │     crud._materialize_agent_files → reconcile_declared_metrics(source="create")
  │                                     (non-fatal, ghost-skipped, inside the
  │                                      destructive rollback fence)
  │
  ├─ git pull ✓ / reset-to-main ✓ / sync strategy=pull_first ✓
  │     routers/git.py::_refresh_metric_registry  (non-fatal; the summary goes
  │       to the log + the existing _audit_git details, NOT the response body)
  │
  ├─ container start  (T1)
  │     lifecycle.start_agent_internal → metric_registry
  │       .spawn_refresh_from_running_agent(source="start")   fire-and-forget
  │
  ├─ POST /api/agents/{name}/metrics/definitions/refresh
  │     routers/agent_files.py  (AuthorizedAgentByName, running agent only)
  │
  └─ UI form write (ent#1006)  → refresh_from_running_agent(source="ui")
        after the form's own template.yaml write — see below

  every live path ───► metric_registry.refresh_from_running_agent
                          docker exec `timeout N head -c 256K template.yaml`
                          → utils.safe_yaml.load_template_yaml
                          → services/template_metrics.normalize_declared_metrics
                          → db.metric_definitions.reconcile()
                                insert · update · revive · retire
                                (UNIQUE(agent_name, name), one transaction)
                  ▲
  GET /api/agents/{name}/metrics/definitions ── AuthorizedAgentByName ──┘
  services/compatibility/static_checks.c_d009 ── metric_shape_errors (no DB)
```

**Key properties**

| Property | Why |
|---|---|
| The reader (`services/template_metrics.py`) is a stdlib-only leaf and **never raises** | The creation path sits inside the destructive rollback fence; `template_service` imports the sibling leaves, so an import back would close a cycle |
| An entry with **any** error is dropped and named | The registry must never hold a half-valid definition — ent#478 validates points against these rows |
| An **unreadable** template changes nothing | A failed exec is absence of evidence, not "the author removed the block" (#2196). Only a template that *parsed* and carries no `metrics:` retires rows |
| A **`type` change is refused** | Points are stored by name; a shape flip makes prior points uninterpretable. `type_conflict` records the refusal; the definitions and metrics reads carry it, the refresh and form write responses name it in `message`, the declarations read shows `stored_type` beside the file's type, and the tile shows "Type change refused" (#4585) |
| Rows are retired, never deleted | Points recorded under a name still need a definition to interpret them |
| The live read uses `execute_command_in_container`, never the volume path | The stopped-agent read spawns a throwaway container, and no request-triggered route may create one as a side effect of a read (409 instead) |

**Files**

| Layer | File |
|---|---|
| Reader (leaf) | `src/backend/services/template_metrics.py` |
| Store | `src/backend/db/metric_definitions.py` (+ `schema.py`, `tables.py`, `migrations.py`, `migrations/versions/0069_metric_definitions.py`, `agent_cleanup.py`, `database.py` facade) |
| Service | `src/backend/services/metric_registry.py` |
| Hooks | `services/agent_service/crud.py`, `routers/git.py`, `services/agent_service/lifecycle.py` |
| Routes | `src/backend/routers/agent_files.py` |
| Compatibility | `services/compatibility/{spec,static_checks}.py` — `D-009` |

**Known gap**: an agent that runs `git pull` itself without restarting is
covered by no hook. The remedy is the refresh route, reachable by the agent as
the `refresh_metric_definitions` MCP tool (ent#478) — which is what the
undeclared-metric 422's hint names.

Requirement: `docs/memory/requirements/lifecycle-observability.md` §47.

---

## Declaring from the UI (ent#1006)

A second door onto the SAME block. The form never writes the registry: it
edits `template.yaml` and lets the reconcile above read the file back, so a
UI declaration and a hand edit are indistinguishable afterwards (and git
auto-sync carries either to the repo).

```
DeclaredMetricsTiles.vue  (canManage = agent.can_share && !is_system)
  "Declare metric" / tile "Edit" ─► MetricDeclarationModal.vue
  tile "Retire…"                 ─► RetireMetricDialog.vue
        │  stores/agents.js: getMetricDeclarations · declareMetric ·
        │  updateMetricDeclaration · getMetricReferences · retireMetricDeclaration
        ▼
routers/agent_files.py  /api/agents/{name}/metrics/declarations[/{metric}]
  OwnedAgentByName + require_person_or_capability("instructions.manage")
        ▼
services/metric_declaration_service.py
  read  ── metric_registry.read_template_text   (agent_not_running 409 /
                                                 template_unreadable 503)
  CAS   ── template_hash(raw) == base_hash ?     (template_changed 409)
  edit  ── metric_declaration_editor.validate   (metric_invalid 422 + per-field errors)
           metric_declaration_editor.apply      (line edit + re-parse verify;
                                                 template_not_editable 409)
  retire── find_references: points · objectives · dashboard.yaml widgets ·
           metric_references providers          (metric_in_use 409 unless
                                                 acknowledge_references=true;
                                                 an unchecked source counts)
  CAS   ── re-read, must still equal raw
  write ── agent_service.update_agent_file_logic("template.yaml")
           (Files tier: template.yaml is an INSTRUCTIONS-class file, ent#820;
            writes the file_write audit row)
  then  ── metric_registry.refresh_from_running_agent(source="ui")
```

| Property | Why |
|---|---|
| Only the target item's lines change | A re-dump would drop comments and the author's key order; the verify step refuses any result that changed another key |
| Name and type are immutable on edit | Points are stored by name and read in the type's units — the same reason the registry refuses a type change |
| A revive under another type is refused before anything is written | The registry would bring the row back with its stored type, so writing the new type would leave the file, the repo and any agent created from it disagreeing with the platform (#4585) |
| Cadence is required in the form | Every metric declared from the UI is stale-checkable from day one; a hand edit may still omit it |
| `template.yaml` is an instruction file | Without it, a share holder or an agent key without `instructions.manage` could write the same block through the generic Files route |
| No MCP tool | An agent edits its own template in-container and calls `refresh_metric_definitions` |

## Recording points against those declarations (ent#478)

The registry says which metrics exist; this is how their values get in. There
is exactly one write path — the `record_metrics` MCP tool — and no second one.

```
agent turn (execution_id is in the Execution Context block)
  │ record_metrics(points[], idempotency_key?, execution_id?)
  ▼
mcp-server/src/tools/metrics.ts      agent-scoped key only; never throws
  │ client.recordMetrics(agent, body)
  ▼
POST /api/agents/{name}/metrics/points        routers/metric_points.py
  ├─ AuthorizedAgent + self-gate       an agent key records only as itself
  ├─ rate limit (agent_metrics:{name}) · size guard (2 MiB, post-parse)
  ├─ execution provenance              backend-confirmed, else NULL
  ├─ idempotency begin(scope, key)     key BOUND to sha256(canonical points)
  ├─ db.list_metric_definitions(name, include_retired=True)     ← the registry
  ├─ metric_points_service.validate_batch(defs, points, now)    ← pure leaf
  │     → rows[] | errors[]   422 all-or-nothing, one reason code per point
  ├─ daily write cap → 429 daily_point_cap_exceeded + Retry-After
  ├─ db.insert_metric_points(name, rows)   ON CONFLICT DO UPDATE on identity
  │     WHERE the value IS DISTINCT FROM the stored one (ent#729); RETURNING
  │     revision → 0 = recorded, ≥1 = corrected, absent = deduplicated
  └─ 201 {recorded, deduplicated, corrected, replayed, points[{index, ts, key}]}

cleanup cycle (300 s)  →  _sweep_metric_points  →  guarded ts-range prune
```

**What the agent has to understand, and where it learns it.** The tool
description carries four rules, because each is one an author can get wrong in
a way the platform cannot detect afterwards: declare the metric first (the
`metric_undeclared` hint names `refresh_metric_definitions`, which ships in the
same module so the remedy is reachable from where the error is read); values
are not coerced; identity is `(metric, ts, dims)` and **excludes the value**, so
the same value again is a duplicate and a different value at the same identity
**corrects** the stored row in place, `ts` unchanged (ent#729, R45); and
passing `execution_id` is what makes a re-delivered turn replay instead of
recording twice.

**Two idempotency layers, for two different failures.** The row key
(`sha256(metric \0 ts \0 canonical_dims)`, which is also the tail of the primary
key) holds with no client key, no Redis and no execution id — it is the
invariant. The batch key gives Invariant #18's "returns the first result" for a
re-delivered turn; where no client key is supplied but `execution_id` resolves
to the calling agent, it is derived from that execution, which is what dedups a
batch of `ts`-less points whose timestamps would otherwise be freshly assigned
on the retry. With neither, a retry is a new observation — stated in the tool
description rather than papered over with a body hash, because the same numbers
an hour later are usually a genuine new observation.

**The batch key is bound to the body.** `idempotency_keys` stores no request
fingerprint, so a claim on the client key alone would make the key identify the
*caller* rather than the batch: an agent stamping a constant `idempotency_key`
on every turn gets the first batch's snapshot for 24 hours, with `replayed:
true` and no 4xx — silent metric loss, where the equivalent on `/chat` is only
a stale answer. Both branches therefore fold the canonical points payload into
the claim, so the same batch replays and a different one is recorded.

**The size guard bounds storage, not parse cost.** Starlette has buffered and
Pydantic has validated the body before the handler runs; the 2 MiB cap is
honest about being a storage bound, and the per-field
`METRIC_VALUE_TEXT_MAX_LEN` (1024) is what stops one text `value` from being
the whole batch.

**Failure is classified, not blanket.** A store outage is a 503 the tool
reports as `retryable`; a batch the database rejects on its content is a 500
the tool reports as explicitly not retryable, because an agent told to retry
that would retry forever. A refusal never ends the turn.

**The two knobs on the Settings page (trinity-enterprise#671).** Settings →
Retention shows `metrics_retention_days` as **Metric points** (days) and
`metrics_daily_point_cap` as **Metric point quota** (points / agent / day,
"0 = unlimited") beside the sibling windows, in an edition whose managed
retention endpoint can save them; in Community the rows are absent and
`PUT /api/settings/ops/config` remains the write path. The panel reads the
window from `GET /api/settings/retention` → `windows`/`sources` and the quota
from its `quotas` block (`{value, source}`). A knob whose source is `env` is
read-only with an `env` badge naming its variable, and is never sent: the
panel's Save carries only the fields the operator changed
(`src/frontend/src/utils/retentionFields.js`), so saving one window never
freezes a code default or an env value into a row.

**A correction restates the point (trinity-enterprise#729, R45).** Derived
numbers (a weekly total, CAC, a funnel end to end) are restated as late data
lands. The agent re-sends the new value at the **same** `(metric, ts, dims)`;
the store's upsert updates that one row — value, `revision` (+1), `recorded_at`
and `execution_id` follow the correcting write, while `ts` (the period),
`created_at` (the first write) and dims never move. An identical value is still
a duplicate and writes nothing. Before this a correction was silently dropped
as `deduplicated: 1`, and the documented workaround (restate at a new `ts`)
plotted the figure at the restatement's x-position.

```
insert_points(agent, rows)                         db/metric_points.py
  ├─ refuse two rows with one identity (ValueError)  — PG/SQLite would disagree
  ├─ stamp agent_name, revision=0, recorded_at=created_at; sort by (ts, key)
  ├─ INSERT … ON CONFLICT (agent_name, ts, idempotency_key)
  │    DO UPDATE SET value_*, execution_id, recorded_at, revision = revision + 1
  │    WHERE value_numeric IS DISTINCT FROM excluded.value_numeric
  │       OR value_text    IS DISTINCT FROM excluded.value_text
  └─ RETURNING revision → PointWriteCounts(recorded = rev 0,
                                            corrected = rev ≥ 1,
                                            deduplicated = not returned)
route  → 201 {…, corrected}  + one INFO line per correcting batch (count only)
MCP    → record_metrics result {recorded, deduplicated, corrected ?? 0}
```

What does **not** change: freshness (`last_point_at` is the newest `ts`, and a
correction keeps its `ts`, so a restated W39 cannot look freshly measured), the
daily cap ("used today" counts rows *created* today; the pre-check still counts
every incoming point), and every read — `get_metrics`, the tiles and the
objective join select explicit columns and read a corrected store exactly as a
born-correct one (pinned by a parity test). `revision` / `recorded_at` are
write-side only; `recorded_at` is NULL on rows written before ent#729 (read it
as `created_at`).

Stated limits: last write wins by arrival order; the replaced value is not
kept; and a batch identical to an earlier one in the same turn (or under the
same client key within 24 h) replays and writes nothing, so `A → B → A` ends on
`B` with `replayed: true`.

Migrations: SQLite `metric_points_restatement` + Alembic
`0086_metric_points_restatement` (both additive; `revision BIGINT NOT NULL
DEFAULT 0`, `recorded_at TEXT`, no backfill). Tests:
`tests/unit/test_ent729_metric_restatement.py` (real rows on SQLite and, under
`requires_postgres`, PostgreSQL — incl. the Alembic upgrade from 0085 over an
existing row) and the route/MCP receipt tests in
`tests/unit/test_ent478_record_route.py` and
`src/mcp-server/src/tools/metrics.test.ts`.

Requirement: `docs/memory/requirements/lifecycle-observability.md` §48
(restatement: §48.9).

---

## Overview

An agent declares its domain KPIs in `template.yaml`, records observations
against those declarations with `record_metrics`, and Trinity reads them back
through one route. That is the whole loop, and each arrow has exactly one
implementation — the point of the ent#476 epic.

## Flow Diagram

```
┌──────────────────────┐   ┌──────────────────────┐   ┌──────────────────────┐
│  template.yaml       │   │  the agent calls     │   │  an operator opens   │
│  metrics:            │   │  record_metrics(...) │   │  the Dashboard tab   │
│  name/type/label/    │   │  one or many points  │   │                      │
│  cadence/direction   │   │                      │   │                      │
└──────────┬───────────┘   └──────────┬───────────┘   └──────────┬───────────┘
           │ reconcile (ent#477)      │ validate (ent#478)       │
           ▼                          ▼                          ▼
   metric_definitions  ◀── join ──▶  metric_points     GET /api/agents/{n}/metrics
   (the declaration)                 (the values)      services/metric_read_service
                                                                 │
                                       ┌─────────────────────────┼───────────────┐
                                       ▼                         ▼               ▼
                              DeclaredMetricsTiles      MCP get_metrics    get_agent_health
                              (+ bound dashboard.yaml   (agent-scoped)     .metrics block
                                 widgets)                                  (informational)
```

**No container is contacted on the read.** The store answers, so a *stopped*
agent returns exactly what a running one would — the legacy proxy replied
"Agent must be running to read metrics", which made every number vanish at the
moment an operator most wanted to know what it had been.

## Metric Types

| Type | Description | Display | Example |
|------|-------------|---------|---------|
| `counter` | Monotonically increasing | Large number | "42 Messages" |
| `gauge` | Current value (up/down) | Number + unit | "12.5 Avg Words" |
| `percentage` | 0-100 value | Progress bar | "75% Success Rate" |
| `status` | Enum/state | Colored badge | "ACTIVE", "IDLE" |
| `duration` | Time in seconds | Formatted | "2h 15m" |
| `bytes` | Size in bytes | Formatted | "1.2 MB" |

## Template Schema

```yaml
# template.yaml
metrics:
  - name: messages_processed     # Internal identifier (snake_case, the join key)
    type: counter                # counter|gauge|percentage|status|duration|bytes
    label: "Messages"            # Display label
    description: "Total messages"  # Tooltip text
    cadence: 1h                  # How often you intend to record it — this is
                                 # what makes staleness answerable (ent#479)
    direction: up_good           # up_good|down_good|neutral — whose trend is good
    aggregation: last            # last|sum|avg — how dimension series fold

  - name: success_rate
    type: percentage
    label: "Success Rate"
    warning_threshold: 80        # Yellow if below (read in the declared direction)
    critical_threshold: 50       # Red if below

  - name: current_state
    type: status
    label: "State"
    values:                      # Required for status type; `color` is reused
      - value: "active"          # by a bound dashboard widget
        color: "green"
        label: "Active"
      - value: "error"
        color: "red"
        label: "Error"
```

## Recording values

There is **one** write path, `record_metrics` (ent#478) — see
[Recording points against those declarations](#recording-points-against-those-declarations-ent478)
above.

### `metrics.json` is retired (ent#479)

Writing `~/metrics.json` no longer does anything. The backend does not read it,
the read route does not fall back to it when the store is empty, and the agent
server's own `GET /api/metrics` no longer parses it either — that route is
retired in place, answering `410` with
`{has_metrics: false, superseded_by: "record_metrics / GET /api/agents/{name}/metrics", finding: "D-010"}`
rather than being deleted (§49.7). Two sources for one number is the condition this epic exists to remove,
and "serve the file when we have nothing better" is precisely how two sources
drift apart unnoticed.

Instead, the file is a **named finding**. Compatibility check **D-010** (SOFT,
static) reports it, lists its keys, and separately lists the keys that have no
`template.yaml metrics:` entry — "you still write this file" is advice, "these
numbers are declared nowhere" is a fix. The read route echoes the persisted
finding into `findings[]`, with `findings_evaluated_at` so an empty list before
the first compatibility run reads as *not evaluated* rather than *clean*.

To migrate: declare each key in `template.yaml metrics:`, call
`refresh_metric_definitions`, replace the file write with `record_metrics`, and
delete the file.

## Reading them back (ent#479)

### `GET /api/agents/{name}/metrics`

| Aspect | Contract |
|---|---|
| Gate | `AuthorizedAgentByName` (uniform 404 — Invariant #8/#186), **then** the metric-read gate (`_metric_read_gate` → `metric_access_service.can_read_agent_metrics`): an agent-scoped key reads its own numbers, or another agent's while it holds an `agent_permissions` grant on it (ent#727 — the edge `chat_with_agent` uses); otherwise 403. `/metrics/definitions` carries the same gate. |
| Rate limit | 240/min per agent — clears N tabs at a 30 s poll, stops a loop. A cross-agent read is charged to the **reader** (`agent_metrics_read_by:{reader}`), so a fan-out never spends the target's budget |
| Audit | A cross-agent read (metrics, definitions, or an objective row served elsewhere) writes one `authorization`/`metrics_cross_agent_read` row per (reader, target, route, actor) per hour; marker set only after the row is written |
| Window | `auto` (default) · `24h` · `7d` · `30d` · `90d`, or `since`/`until`. `auto` = `max(24h, 12 × cadence)` capped at 90 d, because a cadence ranges 60 s–1 y and a fixed 24 h shows a weekly metric four points |
| Filters | `metric=<declared name>` · `include_retired` · `series_limit` (≤ 2000, single-metric path) |
| Errors | 422 `window_invalid` · 422 `metric_undeclared` (retired names get "retired at T — pass `include_retired=true`") · 503 `metric_store_unavailable` + `Retry-After: 30` |
| Series | Bucketed (≤ 120/series) by default; raw `points` only on the `metric=` path, truncation keeps the **newest**. A bucket covers the **window**: a point outside `[since, until]` is dropped before indexing, never clamped into bucket 0 |
| Dimensions | Grouped by `canonical_dims`, folded by the declared `aggregation`, with `latest_by_series[]` carrying each series' own freshness |
| Chart | `chart` is the one bucket list the sparkline, `stats` and a bound widget's `history` all read, so they describe the same thing as `latest.value`: `basis: "folded"` (the cross-series fold, for `sum`/`avg`) or `basis: "series"` + `dims` (for `last`, where a cross-series fold is undefined — the UI labels it). A `dims:`-bound widget (ent#730) draws its own series' buckets from `series`, not `chart` |

### The one staleness rule

```
stale  ⟺  cadence declared  AND  now − last_point_at > 2 × cadence
```

`metric_read_service.freshness()` is pure, exported and the ONLY implementation.
The tiles, the bound widgets and the health block all import it, and the role
card reaches it through the objective join (ent#676);
a second copy is a defect whether or not it currently agrees.

| `freshness` | `stale` | Meaning |
|---|---|---|
| `fresh` | `false` | a point arrived within 2× cadence |
| `stale` | `true` | it did not; `stale_after` says when it tipped |
| `no_cadence` | `null` | no `cadence:` declared — **never stale**; `null`, not `false`, because "not stale" and "unanswerable" are different claims |
| `no_points` | `false` | declared, never recorded — not *late*, not started |

Exactly `2 × cadence` is not stale (strict `>`), and a point in the future
(≤ 300 s of tolerated clock skew) clamps to fresh rather than going negative.

### Consumers

| Consumer | What it gets |
|---|---|
| `DeclaredMetricsTiles.vue` | The default agent dashboard — tiles with **no `dashboard.yaml` needed**, rendering for a **stopped** agent. Every tile shows its point time; a stale tile keeps its value under a warning chip and is never rendered as current |
| `dashboard.yaml` widgets | A `metric`/`status`/`progress` widget carrying `metric: <name>` is filled from the registry — see [agent-dashboard.md](agent-dashboard.md) |
| MCP `get_metrics` | Agent-scoped, never throws, maps `metric_undeclared` to a hint naming `refresh_metric_definitions` |
| `get_agent_health` | An **informational** `metrics` block. It never touches `aggregate_status` or `issues`: a business metric going stale is a fact about the agent's work, not its health |
| **The objective join (ent#666)** | `latest_by_metric` — the same folded tile value, with no series work — joined to the targets the agent's objective files set. See [the section below](#objectives-the-join-ent666) |

### Empty states name the next action

Zero declarations → "no metrics: block in template.yaml — declare one and pull,
restart the agent, or POST .../metrics/definitions/refresh". A declared metric
with no points → "declared, no points yet — record points with `record_metrics`
(or schedule `/update-dashboard` if the agent has that playbook)". The **route**
composes the sentence, so no surface can offer an action the agent cannot take;
it names both actions rather than branching, because a store-only read cannot
learn which playbooks a container holds (the catalog is a container probe, and
`agent_skills` knows only *library* assignments while the bundled templates
carry `/update-dashboard` in `.claude/commands/`). The earlier conditional took
a flag no caller could compute, which made half the sentence unreachable.

## Objectives: the join (ent#666)

A metric with no objective is fine — nobody set a target for it. A metric WITH
one is the question this section answers: **target vs actual, with freshness,
computed in exactly one place.**

Full contract: [requirements §50](../requirements/lifecycle-observability.md#50-objective--metric-join--one-read-of-target-vs-actual-with-freshness-trinity-enterprise666).

```
objectives/<id>.yaml  ──┐                    (Tandem §3.4, in the agent's canon)
  metrics: [{name,      │   agent door
            direction,  │   (AgentClient, <=2 in flight, abort on transport death)
            target, by}]│
                        ▼
      services/objective_join_service.py  ── the ONE join
                        │
        ┌───────────────┼────────────────────────────┐
        ▼               ▼                            ▼
  db.list_metric_   metric_read_service        metric_read_service
  definitions       .latest_by_metric          .freshness   (§49.1)
  (identity,        (actual — the SAME              (stale / fresh /
   direction)        fold as the tile)               no_cadence / no_points)
                        │
        ┌───────────────┴───────────────────────────────────────┐
        ▼                        ▼                              ▼
 GET /api/agents/          MCP get_objectives          role card (ent#527) /
   {name}/objectives         (agent-scoped)            project view (ent#661 v3) /
                                                       proactivity (ent#605)
                                                       — in process, no second join
```

| Aspect | Contract |
|---|---|
| Gate | `AuthorizedAgentByName` (uniform 404) → agent self-gate (403) → limiter on the **validated** name — the `/metrics` order, verbatim |
| Rate limit | `OBJECTIVES_READ_RATE_LIMIT`, default **60**/min per agent — its own knob, a quarter of `/metrics`, because this read touches the **container**. One bucket for every door to the fan-out (`services/objectives_read_budget.py`): this route answers 429, the Workspace role card degrades to "no objectives" instead (ent#676) |
| Store-only? | **No.** Files are truth and they live in the container (E7/E13), so a stopped agent answers `unavailable: agent_stopped` with copy naming the fix — never a cached number |
| `actual` | the tile's folded latest via `latest_by_metric` — one number on every surface, parity-tested on a dimensioned `sum` metric |
| `gap.status` | `behind` · `on_target` · `ahead` · `off_target` (the `hold` arm) · `not_computable` — **position, never pace**. `by` and `horizon` ride the row so a consumer can judge pace itself |
| Stale | orthogonal: a stale metric keeps its gap and carries `stale: true`. The join reports; the consumer decides |
| Direction | registry first; `neutral` (the column default — no bundled template declares one) falls through to the objective's `up`/`down`/`hold` with `direction_source: objective`. The wire value stays inside the **registry's** three (`up_good`/`down_good`/`neutral`), so a declared `hold` is `neutral` and a direction-aware formatter needs no fourth case; the author's word rides along as `objective_direction`. Two *declared* directions that disagree are a `direction_mismatch` finding |
| Guards (ent#731) | an objective's `guard_metrics:` join as rows with `role: guard` in the same `metrics` list (so they are fetched and served through a grant like any row), always judged as a hold (`neutral` / `direction_source: objective`, no mismatch), counted in `summary.guards` and kept out of every other bucket. `guard_target_unset` / `guard_direction_invalid` / `guard_metrics_invalid` name the defects |
| Never a blank | an undeclared metric is a `metric_undeclared` finding with the fix; a **supporting-only** agent gets `metric_not_declared_here` instead, because "declare it and refresh" is advice it cannot take |
| Bounds | scan 100 files → filter → cap the **output** at 20; 12 metrics/objective; ≤ 2 reads in flight; 5 s per read and a 30 s budget for the whole fan-out (a *slow* agent raises no typed error, so the abort alone does not bound it) |
| Findings | belong to the objectives returned — another role's or a finished objective's parse defect never lands on this agent's read, since a shared fleet canon would otherwise put every role's mistakes on every card. File-level (`objective_invalid`, `objective_unreadable`, `objective_file_skipped`, `objectives_read_timeout`) are unconditional: nothing there says whose they are |
| Errors | 503 `metric_store_unavailable` + `Retry-After: 30`. Everything below transport is a **named field on a 200** |

### The role card consumes this join (ent#676 — landed)

The role card (ent#527, #2927) shipped the first version of this join — and a
second staleness rule with it (a 30-day bound over `metrics.json`'s
`last_updated`) — because it merged on 2026-09-22 ahead of the metrics stack.
**trinity-enterprise#676** cut it over; the join is now spelled once:

* `client_portal/role_card.py` no longer has `_read_metrics`, `metric_row`,
  `objective_concerns`, `canon_root`, an objectives loop or its own objective
  bounds. `is_stale` / `STALE_AFTER_DAYS` remain **only** for the role file's
  `review_by` (framework §3.5 governs files, not metrics). After the role read
  it calls `objective_join_service.read_objective_join(agent_name,
  template=template, client=client)` — function-locally, so no portal suite
  drags the metrics stack in.
* **A slim portal projection** (TD-4). The card exposes
  `name, type, unit, target, actual, last_point_at, stale, freshness,
  gap.status, finding.code` — **not** `ObjectiveMetricRead` whole — and the
  Workspace renders its own sentence per finding code. The findings here are
  operator-facing remediation ("call `refresh_metric_definitions`") and
  `owner: role:<id>` names a canon an external client does not own (#78
  auth-path invariant). `summary` is not projected; the flat findings cross as
  `finding_codes`, codes only.
* **One budget, two doors.** `services/objectives_read_budget.py` spells the
  `agent_objectives_read:{name}` key, the limit and the window once. This
  route calls `enforce` (429); the portal route calls `admit`, which never
  raises — an exhausted budget leaves the objectives off the card
  (`objectives_error: objectives_rate_limited`) and the role, readiness and the
  owner's flip still answer. The agent's own `get_objectives` draws on this
  bucket, so a whole-card refusal would let an agent hide its owner's control.
  The portal door also spends a per-viewer cap first
  (`portal_role_objectives:{email}:{name}`, a third of the limit, 20/min at
  the default). Which door calls which
  function stays in the routers — it is transport (Invariant #1).

Flow: [workspace-role-card.md](workspace-role-card.md).

**Alembic.** The two Alembic orders the original note carried are obsolete:
#2924 / #2927 / #2936 landed `0066_public_user_memory_writes` →
`0067_agent_role_readiness` → `0068_agent_shared_files_audience` first, and the
merge train re-chained the metrics revisions behind them as
`0069_metric_definitions` → `0070_metric_points`. The procedure still holds for
the next fork: SQLite entries in `db/migrations.py` are appended in **landing
order** (that runner keys by name, not by number); `rm -rf
src/backend/migrations/versions/__pycache__` after any rename, or a stale
`.pyc` keeps serving the old `down_revision`; then
`scripts/ci/check_alembic_heads.py` and `scripts/ci/check_alembic_parity.py`
locally before pushing — the first must report exactly **one** head.

## Key Files

| Component | File | Purpose |
|-----------|------|---------|
| Registry | `src/backend/services/metric_registry.py`, `db/metric_definitions.py` | Declarations (ent#477) |
| Write | `src/backend/services/metric_points_service.py`, `db/metric_points.py` | `record_metrics` validation + store (ent#478); the restating upsert + `PointWriteCounts` (ent#729) |
| **Read** | `src/backend/services/metric_read_service.py` | `freshness`, `read_agent_metrics`, `latest_by_metric`, `freshness_summary`, `bind_dashboard_widgets` (ent#479, ent#666) |
| **Join** | `src/backend/services/objective_join_service.py` | `gap`, `join_objectives`, `read_objective_files`, `read_objective_join` (ent#666) — the one objective ↔ metric join |
| Budget | `src/backend/services/objectives_read_budget.py` | The per-agent bucket on the objective fan-out — `enforce` for the operator route, `admit` for the Workspace role card (ent#676) |
| Route | `src/backend/routers/agent_files.py` | `GET/POST .../metrics*`, `GET .../objectives` |
| Health | `src/backend/routers/monitoring.py`, `db_models.AgentHealthDetail` | The informational block |
| Compat | `src/backend/services/compatibility/static_checks.py` | D-009 (shape), D-010 (`metrics.json` superseded), X-009 (`dashboard.yaml` `metric:`/`dims:` bindings that can never resolve, ent#730) |
| MCP | `src/mcp-server/src/tools/metrics.ts` | `record_metrics`, `get_metrics`, `get_objectives` |
| Frontend | `src/frontend/src/components/DeclaredMetricsTiles.vue` | The tiles |
| Frontend | `src/frontend/src/components/BoundMetricMark.vue` | A bound widget's point time / stale mark / binding error / which series (ent#730 caption) / threshold verdict badge |
| Frontend | `src/frontend/src/utils/metricFormat.js` | Type- and direction-aware formatting, shared by both surfaces |
| Frontend | `src/frontend/src/utils/agentTabs.js` | `buildTabs({hasDashboardFlag, hasDeclaredMetrics})` |
| Store | `src/frontend/src/stores/agents.js` | `getAgentMetrics`, the two-flag `checkDashboardExists` |

---

## Dashboard Widget System (dashboard.yaml)

In addition to template-defined metrics, agents can create a `dashboard.yaml` file for richer, widget-based dashboards.

### Dashboard Flow

```
┌─────────────────────┐     ┌─────────────────────┐
│   Agent writes      │     │   User opens        │
│   dashboard.yaml    │     │   Dashboard tab     │
│   with widgets      │     │                     │
└─────────────────────┘     └─────────────────────┘
          │                           │
          ▼                           ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                       Agent Server (/api/dashboard)                          │
│   1. Read dashboard.yaml                                                     │
│   2. Validate widget types and required fields                               │
│   3. Return { has_dashboard, config, last_modified, error }                  │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                   Backend (/api/agent-dashboard/{name})                      │
│   1. Access control check                                                    │
│   2. Check agent is running                                                  │
│   3. Proxy to agent server                                                   │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                       Frontend (DashboardPanel.vue)                          │
│   1. Load dashboard when tab activated                                       │
│   2. Render sections with layout (grid/list)                                 │
│   3. Render widget types: metric, status, progress, text, markdown,          │
│      table, list, link, image, divider, spacer                               │
│   4. Auto-refresh based on config.refresh (default 30s, min 5s)              │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Widget Types

| Type | Required Fields | Description |
|------|-----------------|-------------|
| `metric` | label, value | Single numeric value with optional trend/unit |
| `status` | label, value, color | Colored status badge |
| `progress` | label, value | Progress bar (0-100) |
| `text` | content | Simple text with optional size/color/align |
| `markdown` | content | Rich text with markdown rendering |
| `table` | columns, rows | Tabular data |
| `list` | items | Bullet or numbered list |
| `link` | label, url | Clickable link or button |
| `image` | src, alt | Image display |
| `divider` | (none) | Horizontal separator |
| `spacer` | (none) | Vertical space (sm/md/lg) |

### Dashboard Schema

```yaml
# dashboard.yaml
title: "Agent Dashboard"
description: "Real-time status overview"
refresh: 30  # Auto-refresh interval in seconds (min 5)

sections:
  - title: "Key Metrics"
    layout: grid  # grid or list
    columns: 3    # 1-4 columns (for grid layout)
    widgets:
      - type: metric
        label: "Messages"
        value: 42
        unit: "total"
        trend: "up"
        trend_value: "+5"

      - type: status
        label: "Status"
        value: "Running"
        color: green

      - type: progress
        label: "Completion"
        value: 75
        color: blue

  - title: "Details"
    layout: list
    widgets:
      - type: markdown
        content: |
          ## Notes
          - Item 1
          - Item 2

      - type: table
        title: "Recent Activity"
        columns:
          - key: time
            label: "Time"
          - key: event
            label: "Event"
        rows:
          - time: "10:30"
            event: "Started"
          - time: "10:35"
            event: "Completed"
```

### Dashboard Key Files

| Component | File | Purpose |
|-----------|------|---------|
| Agent Server | `docker/base-image/agent_server/routers/dashboard.py:150-229` | GET /api/dashboard endpoint |
| Validation | `docker/base-image/agent_server/routers/dashboard.py:23-119` | Widget validation logic |
| Router | `src/backend/routers/agent_dashboard.py:19-43` | GET /api/agent-dashboard/{name} |
| Service | `src/backend/services/agent_service/dashboard.py` (107 lines) | Dashboard proxy logic |
| Frontend | `src/frontend/src/components/DashboardPanel.vue` (510 lines) | Dashboard display component |
| Frontend | `src/frontend/src/views/AgentDetail.vue:88-91` | Dashboard tab integration |
| Store | `src/frontend/src/stores/agents.js:516-522` | getAgentDashboard action |

---

## Test Agents with Metrics

All test agents have metrics defined:

1. **test-echo**: messages_echoed, total_words, total_characters, avg_message_length
2. **test-counter**: counter_value, increment_count, decrement_count, reset_count, total_operations
3. **test-delegator**: delegations_sent, delegations_succeeded, delegations_failed, success_rate, unique_agents_contacted
4. **test-scheduler**: scheduled_executions, manual_executions, last_execution_status, total_log_entries, uptime_seconds
5. **test-queue**: requests_processed, total_delay_seconds, avg_delay, queue_depth, quick_requests
6. **test-files**: files_created, files_deleted, total_bytes_written, current_file_count, directories_created
7. **test-error**: normal_responses, intentional_failures, timeouts, error_rate, last_error_type

## Future Enhancements

Shipped since this list was written: time-series history (ent#478's
`metric_points` + ent#479's bucketed series), showing declared metrics as the
default dashboard (ent#479), and the objective join (ent#666 — see above).
Still open:

1. **Pace, as opposed to position** — `gap.status` is where the number sits
   relative to the target; judging whether the agent is *late* against `by` is
   ent#605's ramp maths, on top of the `by` / `horizon` this read already carries
2. **Fleet reads and arbitrary datasets** — a grant holder may read one other
   agent's declared series (ent#727); the wide permissioned read is ent#80/ent#94
3. **A `metrics_updated` WebSocket trigger** — the refetch route now exists, so
   a thin coalesced trigger is possible (ent#538)
4. **Alerting** on a breached threshold or a stale metric
5. **Export**: Prometheus/OpenTelemetry

## Related Documents

- [Agent Template Spec](../../docs/AGENT_TEMPLATE_SPEC.md)
- [Agent Custom Metrics Spec](../../docs/AGENT_CUSTOM_METRICS_SPEC.md)
- [Requirements 9.9](requirements.md#99-agent-custom-metrics)

---

## Revision History

| Date | Changes |
|------|---------|
| 2025-12-10 | Initial documentation |
| 2025-12-30 | Verified file paths, service layer refactor |
| 2026-01-23 | Updated line numbers (info.py:148-208, agents.py:688-695, agents.js:507-522), added Dashboard Widget system documentation (dashboard.yaml), added DashboardPanel.vue (510 lines), added revision history |
| 2026-09-22 | Added the write path (ent#478): `record_metrics`, the `metric_points` store, the two Settings knobs and the retention sweep |
| 2026-09-22 | Added the objective join (ent#666): `GET .../objectives`, MCP `get_objectives`, `latest_by_metric`, the gap semantics (position not pace, the `hold` arm) and the role-card follow-up note (ent#676) |
| 2026-09-22 | ent#666 review fixes: findings scoped to the objectives returned, a declared `hold` on the wire as the registry's `neutral`, a 30 s fan-out budget + 5 s per-read timeout, `objectives_skipped` / `objective_id_invalid` findings, and both Alembic rebase orders written out above |
| 2026-09-22 | Rewrote the READ half (ent#479): the re-backed route, the one `2 x cadence` staleness rule, the declared-metric tiles, MCP `get_metrics`, the health block — and retired `metrics.json` as a source, replacing it with the D-010 finding |
| 2026-09-29 | Settings → Retention rows for both knobs (ent#671): the `quotas` block on `GET /api/settings/retention`, env-sourced rows read-only, changed-fields-only Save |
| 2026-09-30 | ent#676: the role card cut over to the objective join — the rebase note became the landed section; one limiter bucket for both doors in `services/objectives_read_budget.py` (the card degrades, the route 429s) |
| 2026-10-01 | ent#729 (R45): a different value at an existing `(metric, ts, dims)` restates the row (`revision`, `recorded_at`, `execution_id` follow the write; `ts`, `created_at`, freshness unmoved); the receipt gains `corrected` on REST and MCP; dual-track migration `0086` |
| 2026-10-09 | ent#731: guard metrics in the join — `role` on every row, the always-hold rule, `summary.guards`, three guard findings; the MCP `get_objectives` description names them |
| 2026-10-28 | Declaring from the UI (ent#1006): `MetricDeclarationModal.vue` / `RetireMetricDialog.vue`, the `/metrics/declarations` routes, the line editor, CAS on the template hash, the reference check and the `metric_references` provider seam |
