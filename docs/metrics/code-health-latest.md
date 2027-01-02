## Code Health Report — 2026-12-28 (7327d05a1)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 21,990 | → |
| Files > 300 lines | 329 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 28 | ↑ |
| Circular imports | 0 | → |

Previous run: 2026-12-22 @ `eaafc9581`.

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | `src/backend/services/system_service.py` | 30 | 733 | 21,990 | 5,417 |
| 2 | `src/backend/services/agent_service/crud.py` | 55 | 341 | 18,755 | 5,300 |
| 3 | `src/backend/services/chat_execution_service.py` | 52 | 349 | 18,148 | 4,374 |

**Interpretation**: Same top-3 ranking and ordering as the 2026-12-22 run — these three files
remain the most frequently-changed, cognitively-expensive code in the backend. All three
hotspot scores drifted down slightly (system_service.py 23,456→21,990; crud.py
21,760→18,755; chat_execution_service.py 18,003→18,148, roughly flat) because recent churn
on them cooled a little over the trailing 90-day window, not because complexity dropped —
each file's cyclomatic complexity (733 / 341 / 349) is unchanged or grew versus last run.
Refactoring effort on these three still has the highest expected payoff in the codebase.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| `src/backend/models.py` | 7,127 | critical (>800) | Centralized Pydantic models file (Invariant #14) growing unbounded — consider splitting by domain submodule while keeping the `models` import path, mirroring the `routers/settings/` package precedent (Invariant #1) |
| `src/backend/client_portal/service.py` | 6,969 | critical (>800) | Already a top-4 hotspot; extract workspace-portal sub-concerns into `client_portal/service/` following the mixin-composition pattern (Invariant #2) |
| `src/backend/db/migrations.py` | 6,531 | critical (>800) | Append-only versioned migration log — size growth here is expected/by-design (Invariant #3), not a refactor candidate; flagged for completeness only |

108 files now exceed 800 lines (critical) and 329 total exceed 300 lines — both numbers track
Invariant #1/#2's "split into a package, never grow a single file" guidance when a given file
is also a hotspot (see Top 3 Hotspots above); size alone isn't actionable without churn.

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| `src/backend/main.py` | 157 | Expected for the FastAPI app entrypoint (router registration, Invariant #4) — not a split candidate |
| `src/backend/database.py` | 73 | Central DB facade (Invariant #2) — high fan-in by design; monitor for growth beyond current mixin composition |
| `src/backend/services/agent_service/crud.py` | 53 | Already the #2 hotspot — high fan-out here compounds refactor risk; prioritize alongside the hotspot work above |

High-fan-out file count rose from 20 → 28 (↑) since the 2026-12-22 baseline. No new files
crossed the 800-line "critical" threshold in a way that changed ranking order, and no
circular imports were detected (holds at 0, same as last run).

### Stale Smell Inventory

- **Total TODO/FIXME/HACK/XXX marker lines**: 10 (unchanged vs. last run)
- Of these, 6 are genuine deferred-work markers (actionable TODOs): `db/migrations.py:1102`,
  `services/monitoring_service.py:580,976`, `routers/monitoring.py:512`, `routers/ops.py:410,433`
- The other 4 are false-positive grep matches on `XXXX`/`XXXX-XXXX` placeholder tokens inside
  mktemp templates and AAuth challenge-code docstrings (`skill_gate_service.py`,
  `agent_service/read_only.py`, `aauth/requirement.py`) — not debt markers
- Top smell-dense files (raw grep-count, including false positives):
  `skill_gate_service.py` (2), `monitoring_service.py` (2), `ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`services/system_service.py`** (5,417 lines, CC 733, churn 30) — extract the
   system-deployment and manifest-resolution concerns into dedicated service modules
   (`services/system_service/` package), following the mixin/package-composition pattern
   already used for `routers/settings/` and `services/git_service/` (Invariant #1). This file
   carries by far the highest single-file complexity in the backend; even a moderate
   extraction would meaningfully cut future-churn risk since it is also the #1 hotspot three
   runs running.

2. **`services/agent_service/crud.py`** (5,300 lines, CC 341, churn 55 — highest churn of the
   top 3) — this is the busiest file in the backend by 90-day commit touches. Candidate split:
   separate create/update/delete concerns into sibling modules under the existing
   `agent_service/` package (which already composes `lifecycle.py`, `deploy.py`, `helpers.py`,
   etc.) — reduces the blast radius of routine CRUD changes and lowers merge-conflict surface
   for the team's highest-traffic file.

3. **`services/chat_execution_service.py`** (4,374 lines, CC 349, churn 52) — owned by
   `architecture/execution.md` (Invariant on terminal side-effect / dispatch-activity closing).
   Consider extracting turn-lifecycle bookkeeping (status CAS + dispatch-activity close) into a
   narrower helper module so the execution-gating logic central to that invariant has a smaller,
   more reviewable surface — this file sees near-weekly churn and any edit here risks the
   known #1804-class defect (terminal writer skipping dispatch-activity close).

All three suggestions move toward the package/mixin-composition direction already established
for other backend domains (Invariants #1, #2) rather than introducing a new pattern.
