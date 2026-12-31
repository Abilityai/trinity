## Code Health Report — 2026-12-31 (585daaf40)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 22410 | → |
| Files > 400 lines | 255 | NEW* |
| Stale TODOs | 11 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

\* Files > 400 lines wasn't tracked as a discrete baseline field before; the >300-line
size-violations count (335 this run vs 325 baseline) is the tracked trend and reads →.

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|----------------|-------|
| 1 | src/backend/services/system_service.py | 30 | 747 | 22410 | 5417 |
| 2 | src/backend/services/chat_execution_service.py | 52 | 349 | 18148 | — |
| 3 | src/backend/services/agent_service/crud.py | 53 | 341 | 18073 | 5300 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. All three have appeared in the
top hotspots across multiple runs — they are chronic, not newly emerging.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|------|------|---------|
| src/backend/models.py | 7166 | critical (>800) | Split by domain (request/response groups) into sub-modules re-exported from `models.py`, per Invariant #1's package pattern |
| src/backend/client_portal/service.py | 6969 | critical (>800) | Extract concern-scoped service modules under `client_portal/` (mirrors the mixin-composition pattern already used for `db/schedules/`) |
| src/backend/db/migrations.py | 6550 | critical (>800) | Expected growth for an append-only versioned migration log (Invariant #3) — not a refactor candidate; monitor only |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 159 | High fan-out — expected for the FastAPI app entrypoint wiring ~72 routers; monitor only |
| src/backend/database.py | 73 | High fan-out — the database facade aggregates every `db/` operations class; consider confirming all imports are still used |
| src/backend/services/agent_service/crud.py | 53 | High fan-out — also a top-3 hotspot; a coupling reduction here would pay down both metrics at once |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 11
- Top smell-dense files: `src/backend/services/skill_gate_service.py` (2), `src/backend/services/monitoring_service.py` (2), `src/backend/routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** (score 22410, cc 747, churn 30/90d) — Highest cyclomatic
   complexity in the backend by a wide margin. Extract system-manifest/system-lifecycle
   concerns into a `services/system_service/` package (mixin-per-concern, following the
   `ScheduleOperations` precedent in Invariant #2) to bring individual function complexity
   down without touching the public `system_service` import path.
2. **`chat_execution_service.py`** (score 18148, cc 349, churn 52/90d) — Highest churn in
   the top 3; frequent changes to a complex file are the riskiest combination. Candidate for
   isolating the retry/CAS-winner closing logic (Invariant #Execution area) into a narrower
   helper so future changes touch less surface.
3. **`agent_service/crud.py`** (score 18073, cc 341, churn 53/90d) — Already inside the
   `agent_service/` package; consider a further mixin split (create/read/update/delete) the
   way `lifecycle.py`/`helpers.py` already separate out other concerns in the same package.

### Trend Notes

- Top hotspot held `system_service.py` for consecutive runs — score moved 23456 → 22410
  (within the ±10% → band), churn dropped slightly (32 → 30/90d).
- `agent_service/crud.py` and `chat_execution_service.py` also persisted in the top 3,
  confirming these are chronic hotspots rather than one-off churn spikes.
- No circular imports detected, consistent with the prior run.
