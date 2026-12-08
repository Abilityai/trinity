## Code Health Report — 2026-12-08 (62df93643)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 21140 | → |
| Files > 300 lines | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 25 | ↑ |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | src/backend/client_portal/service.py | 70 | 302 | 21140 | 6845 |
| 2 | src/backend/services/system_service.py | 28 | 735 | 20580 | 5324 |
| 3 | src/backend/services/task_execution_service.py | 61 | 273 | 16653 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `system_service.py` carries by
far the highest raw complexity score (735) in the backend despite lower churn than the other
two — it is the single biggest "hard to understand" file even before factoring in how often
it changes.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| src/backend/models.py | 6913 | critical (>800) | Split by domain (per Invariant #14's router-model scope, this file alone now holds the full request/response surface — consider topic-scoped submodules) |
| src/backend/client_portal/service.py | 6845 | critical (>800) | Extract service layer — top hotspot, prime candidate for decomposition |
| src/backend/db/migrations.py | 6616 | critical (>800) | Expected growth pattern for an append-only versioned migration runner (Invariant #3) — not a decomposition candidate, but worth confirming no dead/duplicate migrations have accumulated |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| src/backend/models.py | 145 | Extreme fan-out — every router pulls shared request/response models from here; expected for a centralized models file (Invariant #14) but worth periodic review for unused imports |
| src/backend/database.py | 129 | High fan-out — the DB facade importing every `XOperations` mixin module (Invariant #2); structurally expected, not a smell on its own |
| src/backend/db/migrations.py | 80 | High fan-out — versioned migration runner; also a size violation above |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`client_portal/service.py`** — Top hotspot by score and the single largest backend file (6845 lines). Candidate for splitting into narrower service modules by portal sub-domain (asks, roster, sessions) mirroring the existing `client_portal/asks/service.py` split, supporting Invariant #1 (Three-Layer Backend, package-per-domain when a layer outgrows one file).
2. **`services/system_service.py`** — Highest raw complexity in the backend (735) despite only moderate churn. A function-level radon pass would likely surface a handful of very large functions driving most of that score; extracting those into focused helpers would cut the file's complexity disproportionately to its size.
3. **`services/task_execution_service.py`** — Second-highest churn (61) among hotspots, meaning it is both actively evolving and complex. Per Invariant #1 (execution area), any split here must preserve the CAS-then-close dispatch-activity contract documented in `architecture/execution.md` — a refactor that moves side effects without preserving that pairing risks reintroducing the #1804 "phantom duration" class.

### Notes

- High fan-out count rose from 20 → 25 files since the last run (2026-11-30). No circular imports introduced.
- Size violations (308) and stale TODOs (10) are stable within normal variance.
- `radon` was available via `python3 -m radon` (not on `PATH` in this environment) — complexity computed from real AST-based cyclomatic complexity, not the keyword-count fallback.
