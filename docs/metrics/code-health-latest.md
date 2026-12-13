## Code Health Report — 2026-12-07 (f98346264)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 21024 | → |
| Files > 300 lines (size violations) | 308 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

Methodology: hotspot score = churn (90-day commit count) × complexity (sum of per-function
cyclomatic complexity, grade C/6+ and worse, via `radon cc -n C`). Comparisons are against
`docs/metrics/code-health-baseline.json` from the 2026-11-30 run (commit `547deefe5`); trend
is ↑ if > baseline×1.1, ↓ if < baseline×0.9, → otherwise.

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | `src/backend/client_portal/service.py` | 73 | 288 | 21024 | 6845 |
| 2 | `src/backend/services/system_service.py` | 28 | 721 | 20188 | 5324 |
| 3 | `src/backend/services/task_execution_service.py` | 61 | 273 | 16653 | 3976 |

**Interpretation**: These files are both frequently changed and cognitively expensive.
Refactoring them reduces ongoing maintenance cost the most. `client_portal/service.py`
retakes #1 from `system_service.py` this run — both sit within ~5% of last week's scores,
consistent with steady background churn rather than a step change (hence the `→` trend
on the top-hotspot metric despite the rank swap).

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|-------|---------------------|-------------------|
| `src/backend/models.py` | 6914 | critical (>800) | Pydantic models only — not a hotspot (cc≈1, low churn-weighted risk) but the single largest file in the tree; candidate for splitting by domain (agents/, schedules/, settings/, …) if edit friction becomes a problem |
| `src/backend/client_portal/service.py` | 6845 | critical (>800) | Also the #1 hotspot — extract into a package (`client_portal/service/`) per Invariant #1, mirroring `services/git_service/` |
| `src/backend/db/migrations.py` | 6616 | critical (>800) | Expected to keep growing until SQLite end-of-support (2026-09-01 per Invariant #9/#3 — already past; track removal via #746) |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|---------------|-------|
| `src/backend/main.py` | 154 | Expected — app wiring/router registration hub (Invariant #4); not a split candidate |
| `src/backend/database.py` | 73 | Facade re-exporting all `db/` operations classes; fan-out is structural to the facade pattern |
| `src/backend/services/agent_service/crud.py` | 49 | Also a top-5 hotspot — high fan-out *and* high churn×complexity is the stronger signal here than fan-out alone |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK/XXX markers**: 10 (unchanged vs baseline)
- Smell-dense files (2 markers each): `services/skill_gate_service.py`, `services/monitoring_service.py`, `routers/ops.py`
- Single-marker files: `services/agent_service/read_only.py`, `services/aauth/requirement.py`, `routers/monitoring.py`, `db/migrations.py`

### Suggested Refactorings (Top 3 Hotspots)

1. **`client_portal/service.py`** (21024, #1) — At 6845 lines this is well past the "layer that
   outgrows one file becomes a package" line (Invariant #1). Split along the workspace area's
   existing seams (`workspace.md`: portal roster, delegation, per-agent capability fields) into
   a `client_portal/service/` package composing onto the same public name, the way
   `services/git_service/` and `routers/settings/` already do — public-surface-only re-export,
   sibling calls through the module object, not from-import aliases. Estimated reduction: the
   file drops to a thin composition point (~100–200 lines) with 4–6 concern-scoped modules.

2. **`system_service.py`** (20188, #2) — Highest raw complexity score in the repo (721) at 5324
   lines, but lower churn (28) than #1 and #3, so it's a slower-burning hotspot. Candidate split:
   separate manifest/system-registry resolution from system lifecycle (deploy/teardown/restart)
   and health-check orchestration, following the three-layer pattern (Invariant #1) rather than
   growing one file further.

3. **`task_execution_service.py`** (16653, #3) — Owned by `architecture/execution.md`, which
   documents the load-bearing invariant that every terminal side effect gates on winning the
   status CAS and the CAS winner must close its own dispatch activity (#1804 class). Any split
   here must keep that invariant intact — the safest extraction is pulling idempotency-key
   orchestration and reminder/loop scheduling glue into sibling modules, leaving the CAS-win +
   terminal-write path in the main file so the 2026-era bug class stays easy to audit in one
   place.

### Notes on This Run

- `radon` was not preinstalled in this worktree; it was available via `tests/.venv` (version
  6.0.1) and used from there rather than reinstalling into the system interpreter.
- Complexity is computed by summing `radon cc -n C` (grade C/6+ only) per-function scores per
  file — matching the magnitude of the 2026-11-30 baseline (e.g. `database.py` cc=13,
  `models.py` cc≈1/no C+ functions) rather than summing *all* function grades, which would
  inflate every score by 10-700x and break trend comparability.
