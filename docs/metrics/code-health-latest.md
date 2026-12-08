## Code Health Report — 2026-12-08 (f0810c465)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20188 | → |
| Files > 300 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 25 | ↑ |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score |
|------|------|-------------|----------|---------------|
| 1 | src/backend/services/system_service.py | 28 | 721 | 20188 |
| 2 | src/backend/client_portal/service.py | 69 | 288 | 19872 |
| 3 | src/backend/services/task_execution_service.py | 61 | 273 | 16653 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` overtook
`client_portal/service.py` as the top hotspot this run — its complexity score (721) is far
above any other file in the backend, even though its 90-day churn (28) is comparatively
modest; `client_portal/service.py` stays close behind on churn (69, the highest in the repo)
despite much lower per-function complexity.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split by domain — Pydantic models have grown far past Invariant #14's single-file intent |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract sub-services (already the #2 hotspot by churn×complexity) |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected growth under Invariant #9 (append-only versioned migrations); not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | Very high fan-out — expected for the FastAPI app composition root, but worth periodic review |
| src/backend/database.py | 73 | High fan-out — facade pattern (Invariant #1/#2) pulls in every `db/` module |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — also a top-5 hotspot; coupling compounds the refactor cost |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** (complexity 721, by far the highest in the backend) — this file's cyclomatic complexity dwarfs every other service. Candidate for extracting system-manifest/deploy/teardown concerns into separate service modules under a `system_service/` package (Invariant #1's "layer that outgrows one file becomes a package" pattern, as already done for `agent_service/` and `git_service/`).
2. **`src/backend/client_portal/service.py`** (highest 90-day churn, 69 commits) — repeat top-3 hotspot. The churn signal suggests active feature work is landing directly in this file rather than in the already-split `client_portal/asks/` and `client_portal/router.py` siblings; consider whether new client-portal surfaces should get their own module from the start.
3. **`src/backend/services/task_execution_service.py`** (complexity 273, churn 61) — core execution-path file per `architecture/execution.md`. High combined score reflects its central role in dispatch/CAS logic; any extraction here must preserve the CAS-then-close invariant documented in the execution area file — read that file before touching this one.
