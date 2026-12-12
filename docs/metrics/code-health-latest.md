## Code Health Report — 2026-12-12 (74533e4e9)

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

**Interpretation**: `system_service.py` overtook `client_portal/service.py` as the top hotspot
this run — its cyclomatic complexity (721, by far the highest in the backend) now outweighs
`client_portal/service.py`'s higher churn. Both remain the clearest refactoring-ROI targets;
`task_execution_service.py` stays a close third and is separately covered by Architectural
Invariant #0 (CAS-gated terminal writers) in `architecture/execution.md`.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Centralization is intentional (Invariant #14); if it keeps growing, split by domain within the file (request/response groups) rather than moving classes out of `models.py` |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract portal-feature sub-services (asks, delegation, roster) under `client_portal/` following the Layer-1 package pattern (Invariant #1) |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected to grow — it is the append-only SQLite migration ledger (Invariant #3); not a split candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | Very high fan-out — expected for the FastAPI app entrypoint wiring ~72 routers, but worth periodic review for routers that could self-register |
| src/backend/database.py | 73 | High fan-out — the DB facade importing every `XOperations` mixin; consistent with Invariant #2's class-per-domain design |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — also a top-5 hotspot; a refactor here would reduce both coupling and complexity at once |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10 (unchanged from last run)
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** (CC 721, the single highest function-complexity
   total in the backend) — extract cohesive sub-concerns (e.g. system manifest resolution,
   deploy/teardown orchestration, status aggregation) into a `services/system/` package
   following the composed-package pattern already used for `agent_client`/`git_service`
   (Invariant #1). Estimated reduction: 40–50% of the file's complexity if the three largest
   responsibilities are split out.

2. **`src/backend/client_portal/service.py`** (highest churn at 64 commits/90d) — the highest
   combined churn+size file in the backend; it is already a package root
   (`client_portal/`) so the next step is pulling remaining monolithic methods into the
   existing `asks/` sibling or a new `roster/` sibling module, mirroring the `db/schedules/`
   mixin-composition split (Invariant #2).

3. **`src/backend/services/task_execution_service.py`** — owned by `architecture/execution.md`;
   any split here must preserve the CAS-gate-then-close-activity invariant called out there
   (every terminal writer must close its own dispatch activity). Treat this one as
   read-the-area-file-first territory before touching it (Architecture Map, `architecture.md`).
