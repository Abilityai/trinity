## Code Health Report — 2027-01-01 (acc0140d9)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 23777 | → |
| Files > 300 lines | 335 | ↑ |
| Stale TODOs | 11 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 31 | 767 | 23777 | 5499 |
| 2 | src/backend/services/agent_service/crud.py | 53 | 342 | 18126 | 5315 |
| 3 | src/backend/services/chat_execution_service.py | 51 | 349 | 17799 | 4374 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` remains
the top hotspot by a wide margin, essentially flat vs the prior run (23456 → 23777).

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 7166 | critical (>800) | Centralized Pydantic models file (Invariant #14) — size is by design, monitor growth rate rather than split |
| src/backend/client_portal/service.py | 6969 | critical (>800) | Extract sub-services (e.g. asks, delegation) into `client_portal/` submodules |
| src/backend/db/migrations.py | 6550 | critical (>800) | Append-only versioned migration log (Invariant #3) — growth is expected; not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 159 | High fan-out — expected for the app entrypoint wiring all routers; monitor for further growth |
| src/backend/database.py | 73 | High fan-out — the DB facade composing all `XOperations` mixins (Invariant #2); structural, not a smell |
| src/backend/services/agent_service/crud.py | 54 | High fan-out — also a top-3 hotspot; consider narrowing imports when next refactored |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK/XXX markers**: 11 (prev run: 10)
- Top smell-dense files: `src/backend/services/skill_gate_service.py` (2), `src/backend/services/monitoring_service.py` (2), `src/backend/routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** — extract the largest cohesive responsibility (system manifest / deploy orchestration) into a new `services/system_service/` package per Invariant #1 (package-per-domain when a layer outgrows one file), re-exporting the public surface only. Estimated reduction: 1500–2000 lines off the primary module.
2. **`agent_service/crud.py`** — already inside the `agent_service/` package; split the highest-churn CRUD paths (create/delete) into a sibling module within the package, keeping the public `from services.agent_service import ...` surface intact (Invariant #1).
3. **`chat_execution_service.py`** — isolate the idempotency/dispatch-CAS bookkeeping (Invariant #18, execution.md) into a dedicated helper module so the execution-status state machine is reviewable independent of message formatting logic.
