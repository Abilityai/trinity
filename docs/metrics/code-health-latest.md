# Code Health Report — 2026-12-14 (16f6f31a0)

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
| 2 | src/backend/client_portal/service.py | 61 | 288 | 17568 | 6845 |
| 3 | src/backend/services/task_execution_service.py | 58 | 273 | 15834 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` jumped to
rank 1 this run (previously rank 3 at 16261) on a complexity increase (707 → 721) while its
churn stayed comparatively low (23 → 28) — a sign the file is accreting logic rather than
being actively reworked. `client_portal/service.py` and `task_execution_service.py` both
dropped slightly (22348 → 17568, 16284 → 15834) as their churn eased this window; both stay
in the top 3 and are still the owning area files' standing hotspots per
`docs/memory/architecture.md`'s Architecture Map (`client_portal.md`-equivalent coverage is
`workspace.md`; `task_execution_service.py` is owned by `execution.md`).

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split per-domain into submodules (router models only, Invariant #14) rather than one monolith |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract service layer — same file is the #2 hotspot; highest ROI split candidate |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected growth for an append-only versioned migration log (Invariant #3) — not a refactor candidate, size is structural |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/main.py | 154 | High fan-out — expected for the FastAPI app wiring 72 routers (Invariant #1); not a split candidate on its own |
| src/backend/database.py | 73 | High fan-out — the DB facade aggregates every `XOperations` class (Invariant #2); structural, not a smell |
| src/backend/services/agent_service/crud.py | 49 | High fan-out — also a top-5 hotspot; a real split candidate given it combines high churn (51) and high complexity (291) |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10 (unchanged from last run)
- Top smell-dense files: `src/backend/services/skill_gate_service.py` (2), `src/backend/services/monitoring_service.py` (2), `src/backend/routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`src/backend/services/system_service.py`** (721 complexity, 5324 lines) — extract the
   largest cohesive method clusters into focused `services/system_service/*.py` submodules
   following the package-per-domain pattern already used for `routers/settings/` and
   `services/git_service/` (Invariant #1). Estimated reduction: 2000+ lines off the single
   file once 3-4 concern areas are split out, with the public `SystemService` surface
   re-exported unchanged.
2. **`src/backend/client_portal/service.py`** (288 complexity, 6845 lines, churn 61) —
   already the largest file in `src/backend/`; splitting by client-portal sub-feature
   (mirroring `client_portal/asks/service.py`'s existing separation) would cut both the
   hotspot score and the size-violation count in one move.
3. **`src/backend/services/task_execution_service.py`** (273 complexity, 3976 lines,
   churn 58) — owned by `architecture/execution.md`; any split here must preserve the
   documented CAS-then-close dispatch invariant exactly, so this is a candidate for careful,
   reviewed extraction rather than a quick mechanical split.
