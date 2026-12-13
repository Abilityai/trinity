## Code Health Report — 2026-12-13 (2edf99735)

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
| 2 | src/backend/client_portal/service.py | 64 | 288 | 18432 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 60 | 273 | 16380 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` overtook
`client_portal/service.py` as the top hotspot this run — its churn dropped (28 vs the
previous run's 23→now distinct window) but its complexity score (721) is by far the
highest in the codebase, more than double the next file.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Centralized Pydantic models file (Invariant #14) — size is by design; split only if a natural sub-domain boundary emerges |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract service layer — also the #2 hotspot this run |
| src/backend/db/migrations.py | 6616 | critical (>800) | Append-only versioned migration log (Invariant #3) — growth is expected; not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the FastAPI app wiring ~72 routers; not a refactor candidate |
| src/backend/database.py | 73 | High fan-out — facade composing many `*Operations` mixins (Invariant #2); review for accidental coupling beyond composition |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — consider whether all imports are load-bearing or indicate scope creep |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`services/system_service.py`** (complexity 721, the highest in the codebase) — extract
   cohesive sub-responsibilities into dedicated service modules under `services/`, following
   the package-per-domain pattern used for `agent_service/` and `git_service/` (Invariant #1).
   Target: reduce the single-file complexity score below 400 by splitting the largest
   high-branching functions out first.
2. **`client_portal/service.py`** (complexity 288, churn 64 — the most frequently changed file
   in the window) — its high churn combined with sustained size suggests feature growth
   without corresponding decomposition; split along the existing `client_portal/asks/`
   sub-package precedent.
3. **`services/task_execution_service.py`** (complexity 273, churn 60) — owned by
   `architecture/execution.md`; any extraction here must preserve the CAS-win / dispatch-close
   invariant documented there before moving code.

### Notes

- Baseline comparison is against the 2026-11-30 run (13 days prior — this run's own trigger
  was the dashboard skill's "auto-refresh if baseline >7 days old" rule).
- `radon` required `python3 -m radon` invocation in this environment (bare `radon` on PATH
  produced no output); complexity scores otherwise computed as designed (grade-weighted
  cyclomatic complexity, summed per file).
- No circular imports detected.
