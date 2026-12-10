## Code Health Report — 2026-12-09 (777c5d37d)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 31781 | ↑ (prev 22348, `client_portal/service.py`) |
| Files > 300 lines | 308 | → (prev 304) |
| Stale TODOs | 10 | → (prev 10) |
| High fan-out files (>20 imports) | 20 | → (prev 20) |
| Circular imports | 0 | → (prev 0) |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | `src/backend/services/task_execution_service.py` | 61 | 521 | 31781 | 3976 |
| 2 | `src/backend/client_portal/service.py` | 69 | 302 | 20838 | 6845 |
| 3 | `src/backend/services/system_service.py` | 28 | 735 | 20580 | 5324 |

**Interpretation**: `task_execution_service.py` overtook `client_portal/service.py` as the
top hotspot this cycle — its complexity score roughly doubled (276 → 521) between runs while
churn held steady, consistent with the `execution.md` area's heavy recent CAS/dispatch-closure
work (Invariant #1 in `architecture.md`). `system_service.py` carries the highest raw
complexity (735) of any file in the tree against comparatively modest churn (28) — a stable
but cognitively expensive module; a churn spike there would be worth watching.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| `src/backend/models.py` | 6913 | critical (>800) | Split per-domain Pydantic model groups into submodules under a `models/` package (Invariant #14 governs router models only — a package split here would need its own ADR) |
| `src/backend/client_portal/service.py` | 6845 | critical (>800) | Already the #2 hotspot; extract portal sub-concerns (asks, delegation, roster) into `client_portal/service/` submodules, mirroring the `services/git_service/` package precedent (Invariant #1) |
| `src/backend/db/migrations.py` | 6616 | critical (>800) | Expected growth for an append-only versioned migration log (Invariant #3) — not a refactor candidate; flagging for visibility only |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| `src/backend/main.py` | 154 | Very high fan-out — expected for the FastAPI app entrypoint wiring ~72 routers + background services; not independently actionable |
| `src/backend/database.py` | 73 | High fan-out — the DB facade importing every `XOperations` mixin module (Invariant #2); structural, not a smell |
| `src/backend/services/agent_service/crud.py` | 49 | High fan-out — also the #5 hotspot; worth a coupling review alongside any future split of this file |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10 (unchanged from prior run)
- Top smell-dense files: `services/skill_gate_service.py` (2), `services/monitoring_service.py` (2), `routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`task_execution_service.py`** (new #1, score 31781): Its complexity nearly doubled since
   the last run. Candidate extraction: pull the terminal-write / dispatch-closure logic
   (Invariant #1, `execution.md`) into a dedicated helper module so the CAS-win-then-close
   invariant has one narrow surface to review, rather than being interleaved across a
   4000-line file.
2. **`client_portal/service.py`** (score 20838, unchanged #2→#2 by rank though score dropped
   slightly vs. the recomputed complexity this run): Extract delegation/asks sub-concerns into
   a `client_portal/service/` package (mirrors the Invariant #1 `services/git_service/`
   precedent) — this file is also the largest in the tree by line count.
3. **`system_service.py`** (score 20580, highest raw complexity in the tree at 735): Lower
   churn than the other two, so less urgent, but worth a complexity-focused look (not
   churn-driven) — likely several large conditional branches that could be table-driven or
   split by responsibility.

---
*Previous run: 2026-11-30 @ 547deefe5. Full metric history: `docs/metrics/code-health-baseline.json` (git-tracked).*
