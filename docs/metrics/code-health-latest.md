# Code Health Report — 2026-12-08 (f1ff2161e)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20188 | → |
| Files > 300 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 25 | ↑ |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 28 | 721 | 20188 | 5324 |
| 2 | src/backend/client_portal/service.py | 69 | 288 | 19872 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 61 | 273 | 16653 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` moved into
the #1 slot this run on complexity alone (CC 721, the highest of any file in the backend)
despite the lowest churn of the three — it is the most expensive file to touch, not the most
frequently touched. `client_portal/service.py` (last run's #1) dropped to #2 as its hotspot
score eased from 22348 to 19872. `task_execution_service.py` holds steady at #3.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split request/response models by domain into submodules under a `models/` package (Invariant #14 scope is routers; this is the centralized home growing past reviewable size) |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract portal sub-concerns (asks, delegation, roster) into the existing `client_portal/` package siblings |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected to grow — append-only versioned migration history (Invariant #3); not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the FastAPI app wiring every router; not a refactor candidate |
| src/backend/database.py | 73 | High fan-out — the DB facade importing every `XOperations` mixin; consider whether all 73 are still needed |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — consider splitting responsibilities |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** — extract the system-manifest/deploy orchestration logic into a
   dedicated `services/system_manifest_service.py`, moving pure manifest parsing out of the
   service layer. Estimated reduction: ~1500-2000 lines. Supports Invariant #1
   (Router → Service → DB, service layer should not also own manifest-format parsing).
2. **`client_portal/service.py`** — split into `client_portal/service/` package mirroring the
   `asks/` sibling split already in place, grouping by portal concern (roster, delegation,
   session). Estimated reduction: ~2000 lines per extracted concern. Supports Invariant #1's
   package-over-second-module pattern already used for `routers/settings/`.
3. **`task_execution_service.py`** — the CAS-gated terminal-write logic (execution.md's
   documented invariant) is tightly coupled to dispatch-activity bookkeeping; extracting the
   CAS/terminal-write helpers into a focused module would shrink the review surface for the
   file execution.md calls out as safety-critical. Estimated reduction: ~800-1000 lines.
