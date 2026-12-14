## Code Health Report — 2026-12-14 (2eb9384da)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 20188 | → |
| Files > 400 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

Baseline comparison is against the 2026-11-30 run (`547deefe5`). No metric moved more than
10% in either direction, but the **top hotspot changed identity**: `system_service.py`
overtook `client_portal/service.py` for the #1 spot — its churn held steady (28 commits in
90d) while its complexity score stayed the highest in the backend (721), and
`client_portal/service.py`'s churn-driven score dropped from 22348 to 17568 as its 90-day
churn window rolled past its last big edit wave.

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/services/system_service.py | 28 | 721 | 20188 | 5324 |
| 2 | src/backend/client_portal/service.py | 61 | 288 | 17568 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 58 | 273 | 15834 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` has the
highest single-file cyclomatic complexity in the backend (721) despite relatively modest
churn — a sign it's accreted branches rather than being actively iterated on, which makes
each future change riskier rather than cheaper.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Centralized Pydantic models file (Invariant #14) — size is structural, not a smell; split by domain only if it starts blocking review |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract sub-services under `client_portal/` by concern (asks, delegation, portal CRUD) |
| src/backend/db/migrations.py | 6616 | critical (>800) | Append-only versioned migration log (Invariant #3) — size is expected and not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the FastAPI app entrypoint wiring ~72 routers; not a refactor candidate |
| src/backend/database.py | 73 | High fan-out — facade composes many `*Operations` mixins (Invariant #2); structural |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — also a top-5 hotspot; worth checking for responsibilities beyond CRUD |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** — extract the system-manifest/dependency-resolution logic into a
   dedicated `services/system_manifest_service.py`; it's the single highest-complexity file
   in the backend (721) with churn concentrated in manifest validation. Moving manifest
   parsing out would let the remaining orchestration code shed several hundred complexity
   points without touching the manifest format itself. Supports Invariant #1 (service layer
   should stay single-purpose).
2. **`client_portal/service.py`** — continues to be the largest file under `client_portal/`;
   the `asks/` sub-package split (already underway per `client_portal/asks/service.py`
   appearing as its own hotspot) should be extended to delegation and portal-CRUD concerns.
   Supports Invariant #1.
3. **`task_execution_service.py`** — high churn (58) reflects ongoing reliability work
   (Invariant #16, CAS/dispatch-activity closing). Complexity is concentrated in status
   transition branches; consider extracting the terminal-write/CAS-closing logic into a
   narrow helper so each transition path is independently testable. Supports Invariant #16's
   reliability pattern directly.
