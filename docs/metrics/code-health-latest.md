## Code Health Report — 2026-12-13 (4a5e6000b)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20580 | → |
| Files > 300 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 28 | 735 | 20580 | 5324 |
| 2 | src/backend/client_portal/service.py | 64 | 302 | 19328 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 60 | 273 | 16380 | 3976 |

**Interpretation**: `system_service.py` swapped to #1 this run — its churn fell (45→28) but its
cyclomatic complexity (735, by far the highest in the backend) now dominates the score.
`client_portal/service.py` and `task_execution_service.py` stay frequently-changed AND
cognitively expensive; refactoring effort there keeps paying off the most.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split Pydantic models by domain into submodules under a `models/` package (Invariant #14 scope permitting) |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract per-concern service modules (asks, delegation, roster) following the `client_portal/asks/` precedent |
| src/backend/db/migrations.py | 6616 | critical (>800) | Historically append-only (versioned migrations); not a refactor candidate — flag for awareness only |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the FastAPI app entrypoint wiring all routers |
| src/backend/database.py | 73 | High fan-out — the DB facade importing every `XOperations` mixin; consider a registry pattern if it keeps growing |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — consider narrowing imports to the specific helpers used |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** — at 5324 lines and CC score 735 (highest in
   the backend), this is the single biggest complexity concentration. Extract cohesive
   sub-responsibilities into a `services/system_service/` package (mirroring the
   `services/git_service/` / `services/agent_client/` precedent, Invariant #1) — likely
   candidates: health/status reporting, version/manifest handling, and restart/teardown
   orchestration. Supports Invariant #1 (package-not-second-module) and reduces the
   single-file blast radius for future changes.
2. **`src/backend/client_portal/service.py`** — 6845 lines, churn 64 (highest churn in the
   codebase), already has sibling packages (`client_portal/asks/`). Continue the same
   extraction pattern for roster/delegation logic still living in the monolith file; this is
   the most actively-changed file in the backend, so splitting it reduces merge-conflict
   surface area as much as cognitive load.
3. **`src/backend/services/task_execution_service.py`** — 3976 lines, churn 60, CC 273; owned
   by `architecture/execution.md`, which documents the CAS-win/dispatch-close invariant this
   file enforces. Any extraction must preserve that every terminal writer still closes its own
   dispatch activity — read that area file first before moving code out of this file.
