## Code Health Report — 2026-12-12 (ef47d6d1d)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20188 | → |
| Files > 300 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 28 | 721 | 20188 | 5324 |
| 2 | src/backend/client_portal/service.py | 66 | 288 | 19008 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 60 | 273 | 16380 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` overtook
`client_portal/service.py` as the top hotspot this run — its complexity score (721) is
roughly 2.5x the #2 and #3 files, even though its 90-day churn (28) is lower than theirs,
meaning its cost comes from sheer cyclomatic density rather than change frequency.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split by domain (per Invariant #14 scope — router models only; db_models already a separate layer, consider sub-grouping by feature area) |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract sub-services (asks, delegate, portal-session concerns already partially split under `client_portal/`) |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected — append-only versioned migration log (Invariant #3); not a refactor candidate, monitor growth only |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the app wiring entrypoint that registers ~72 routers; not a refactor candidate |
| src/backend/database.py | 73 | High fan-out — the DB facade importing every `XOperations` mixin class (Invariant #2); expected shape |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — consider whether all 49 imports are load-bearing or some are leftover from past refactors |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10 (3 are substring matches on `XXXXXX`/`XXXX-XXXX` mktemp templates and AAuth example strings, not real markers; 7 are genuine)
- Top smell-dense files: `src/backend/services/monitoring_service.py` (2 real TODOs — alerts table not yet implemented), `src/backend/routers/ops.py` (2 real TODOs — same alerts-table gap surfaced at the router layer), `src/backend/db/migrations.py` (1 — thread-cleanup job)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** (complexity 721, the single highest file-level complexity score in the codebase — nearly 2x the #2 file `ask_service.py` at 310). Per the Three-Layer invariant (#1), a service module that has outgrown one file should become a package (`services/system_service/`) split by the distinct concerns it currently bundles (system lifecycle vs. manifest/template resolution vs. health/status reporting), mirroring the `agent_service/`, `git_service/`, and `routers/settings/` precedents. Estimated reduction: splitting into 3–4 cohesive submodules would likely cut the largest single file's complexity by more than half.

2. **`src/backend/client_portal/service.py`** (6845 lines, complexity 288, churn 66 — the highest 90-day churn of any file outside `models.py`/`database.py`/the migration files). This file is already the repo's top hotspot by score in the previous baseline and remains #2 here. It owns the Workspace/portal domain (per `architecture/workspace.md`); further splitting portal-session, delegate-access, and roster concerns into `client_portal/service/` submodules (continuing the pattern already started with `client_portal/asks/`) would directly reduce both files touched per change and per-file complexity.

3. **`src/backend/services/task_execution_service.py`** (complexity 273, churn 60 — the busiest file in the `execution.md` area, per the Architecture Map). Per that area's documented invariant (every terminal side effect gated on the status CAS, each CAS winner closing its own dispatch activity), this file's complexity is largely load-bearing state-machine logic — any split must preserve the CAS-then-close pairing per terminal path rather than separating gating from closing into different modules, which is exactly the shape that produced #1804's class of bug historically.
