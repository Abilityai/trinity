## Code Health Report — 2026-12-12 (4eeb1f2e5)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20188 | → |
| Files > 300 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 25 | ↑ |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Trend vs prior |
|------|------|-------------|----------|---------------|------|
| 1 | `src/backend/services/system_service.py` | 28 | 721 | 20188 | ↑ (was #3 @ 16261) |
| 2 | `src/backend/client_portal/service.py` | 66 | 288 | 19008 | ↓ (was #1 @ 22348) |
| 3 | `src/backend/services/task_execution_service.py` | 60 | 273 | 16380 | → (was #2 @ 16284) |

**Interpretation**: `system_service.py` overtook `client_portal/service.py` as the top hotspot
this run — its complexity score (721) is now by far the highest of any backend file,
nearly 2.5x the next-highest hotspot's complexity, while its churn (28 commits/90d) is lower
than the other two. That combination — very high complexity, moderate churn — means each
touch is costly even though it changes less often than the top-3 neighbors. `client_portal/service.py`
and `task_execution_service.py` remain close behind with higher churn (66 and 60 commits/90d
respectively) and lower complexity; their risk comes from change frequency rather than raw
cognitive load.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| `src/backend/models.py` | 6913 | critical (>800) | Pydantic models — if genuinely request/response contracts, split by domain area; audit for drift from Invariant #14's centralization intent |
| `src/backend/client_portal/service.py` | 6845 | critical (>800) | Already the #2 hotspot; extract into domain-scoped submodules (asks, delegate, roster) following the `db/schedules/` mixin-composition pattern |
| `src/backend/db/migrations.py` | 6616 | critical (>800) | Expected growth pattern for an append-only versioned migration runner (Invariant #3) — not a refactor candidate; size growth here is by design |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| `src/backend/main.py` | 154 | Expected — `main.py` wires all ~72 routers; high fan-out is structural, not a smell |
| `src/backend/database.py` | 73 | Facade pattern aggregates every `XOperations` class (Invariant #2) — structural, not a smell |
| `src/backend/services/agent_service/crud.py` | 49 | Also a top-5 hotspot (churn=53, score=15423) — genuine candidate for fan-out reduction alongside its complexity |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `src/backend/services/skill_gate_service.py` (2 — both are `XXXX` placeholder tokens in comments/scripts, not deferred-work markers), `src/backend/services/monitoring_service.py` (2 — real deferred work: error-rate calc, alerts fetch), `src/backend/routers/ops.py` (2 — real deferred work: alerts table)

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** (complexity 721, the single highest in the backend): extract system-manifest resolution and system lifecycle orchestration into separate service modules under a `services/system/` package, following the Invariant #1 package-composition pattern used for `routers/settings/` and `services/git_service/`. Estimated reduction: 40-50% of current file, moved into 3-4 focused modules.
2. **`client_portal/service.py`** (hotspot score 19008, down from #1 last run but still critical at 6845 lines): continue the decomposition already underway in the `client_portal/` package (it already has `asks/service.py` split out) — pull roster/delegate concerns into sibling modules the same way.
3. **`task_execution_service.py`** (churn 60/90d, the most frequently touched top-3 file): the Invariant #1 "Three-Layer Backend" guidance for `execution.md` area owners suggests this file is dispatch-critical and highly watched; a targeted extraction of retry/backoff logic into a dedicated module would reduce the blast radius of future dispatch-breaker changes without touching the CAS-win/close contract.

---
*Churn window: 90 days · Complexity: radon cyclomatic complexity (file-level sum) · Hotspot score = churn × complexity*
