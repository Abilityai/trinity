## Code Health Report — 2026-12-08 (ff0c0c00a)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20188 | → |
| Files > 400 lines | 258 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 28 | 721 | 20188 | 5324 |
| 2 | src/backend/client_portal/service.py | 70 | 288 | 20160 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 61 | 273 | 16653 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` overtook
`client_portal/service.py` for the #1 spot this run — its complexity score (721) climbed
sharply (707 → 721) while churn held roughly flat (23 → 28), and the two files are now
within 0.1% of each other on hotspot score; either is a reasonable next target.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split per-domain request/response model modules (Invariant #14 already centralizes router models here; consider sub-grouping by router area) |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract per-concern services (asks, delegation, roster) under `client_portal/` |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected growth for an append-only versioned migration log (Invariant #3) — not a refactor target |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the FastAPI app entrypoint that wires every router; not independently actionable |
| src/backend/database.py | 73 | High fan-out — the DB facade importing every `XOperations` class (Invariant #2); structural, not a smell |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — consider narrowing imports to the specific symbols used from large modules |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK/XXX markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** (CC 721, churn 28) — the file-level complexity
   score is now the highest in the codebase by a wide margin over any other single file's
   complexity. Extract cohesive sub-areas (e.g. system manifest handling vs. deploy/teardown
   orchestration) into sibling modules under a `system_service/` package, following the
   Invariant #1 "package, never a second module beside it" pattern already used for
   `routers/settings/` and `services/git_service/`.
2. **`src/backend/client_portal/service.py`** (CC 288, churn 70 — highest churn of any file) —
   highest churn in the repo combined with high complexity makes every touch here expensive.
   `client_portal/asks/service.py` already shows the intended split pattern; continue peeling
   concerns (delegation, roster) out of the monolithic `service.py` into siblings under
   `client_portal/`.
3. **`src/backend/services/task_execution_service.py`** (CC 273, churn 61) — per
   `architecture/execution.md`, every terminal side effect here is gated on a status CAS;
   extracting the dispatch-activity bookkeeping into a focused helper module would shrink the
   file without touching the CAS-win contract that governs correctness.
