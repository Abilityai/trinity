## Code Health Report — 2026-12-30 (fdf3af8c0)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 22410 | → |
| Files > 300 lines | 335 | → |
| Stale TODOs | 11 | → |
| High fan-out files (>20 imports) | 28 | ↑ |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 30 | 747 | 22410 | 5417 |
| 2 | src/backend/services/agent_service/crud.py | 54 | 341 | 18414 | 5300 |
| 3 | src/backend/services/chat_execution_service.py | 52 | 349 | 18148 | 4374 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. All three remain the same
top-3 set as the 2026-12-22 baseline (system_service.py, agent_service/crud.py,
chat_execution_service.py), now measured with the real `radon` complexity scanner
(via `python3 -m radon`, since the bare `radon` CLI entrypoint is not on PATH in this
environment) rather than the keyword-count fallback — scores shifted slightly but
ranking and composition are unchanged.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 7166 | critical (>800) | Split Pydantic models by domain area (router-facing schema groups) |
| src/backend/client_portal/service.py | 6969 | critical (>800) | Extract into a `client_portal/service/` package by sub-concern, following the Invariant #1 mixin/package pattern |
| src/backend/db/migrations.py | 6550 | critical (>800) | Expected growth for an append-only versioned migration log; not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 159 | High fan-out — expected for the FastAPI app entrypoint registering all routers; not a refactor candidate |
| src/backend/database.py | 73 | High fan-out — the DB facade importing every `XOperations` mixin (Invariant #2); structural, not a smell |
| src/backend/services/agent_service/crud.py | 53 | High fan-out — also a top-2 hotspot; the combination of high churn, high complexity, and high fan-out makes this the most actionable coupling finding this run |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK/XXX markers**: 11 (↑ from 10 at 2026-12-22)
- Top smell-dense files: `src/backend/services/skill_gate_service.py` (2), `src/backend/services/monitoring_service.py` (2), `src/backend/routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** (score 22410, unchanged rank #1) — split system-manifest/provisioning logic from day-to-day system-agent operational calls into two services; the manifest/deploy path changes far less often than the operational path, so separating them would let churn concentrate in a smaller, lower-complexity file. Supports Invariant #1 (router → service → db, one file per cohesive responsibility).

2. **`src/backend/services/agent_service/crud.py`** (score 18414, unchanged rank #2) — already inside the `agent_service/` package (Invariant #1); the next step is extracting agent-creation validation/defaulting logic into its own module within the package, since that is the sub-area carrying most of the recent churn.

3. **`src/backend/services/chat_execution_service.py`** (score 18148, unchanged rank #3) — candidate to extract the idempotency/dedup wiring (Invariant #18) into a thin helper shared with `task_execution_service.py`, reducing duplicated complexity across the two execution services.

### Methodology Note

`radon` CLI entrypoint was not on `PATH` this run (`pip install radon` succeeded but the
console script was unreachable); measured via `python3 -m radon cc ... --json` instead,
which produced equivalent per-function complexity data. Recorded here in case a future run
hits the same gap and wants to skip the retry.
