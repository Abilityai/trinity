## Code Health Report — 2027-01-02 (acc0140d9)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 23777 (`system_service.py`) | → (+1.4% vs 23456) |
| Files > 300 lines | 335 | → (+3.1% vs 325) |
| Stale TODOs | 11 | → (+10% vs 10, at threshold) |
| High fan-out files (>20 imports) | 28 | ↑ (+40% vs 20) |
| Circular imports | 0 | → (unchanged) |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | `src/backend/services/system_service.py` | 31 | 767 | 23777 | 5499 |
| 2 | `src/backend/services/agent_service/crud.py` | 53 | 342 | 18126 | 5315 |
| 3 | `src/backend/services/chat_execution_service.py` | 51 | 349 | 17799 | 4374 |

**Interpretation**: The ranking is essentially unchanged from the 2026-12-22 baseline — same top 3
files, same order, scores within ±4%. These three remain the highest-ROI refactor targets; none
has been addressed since the last run. Notably `skill_gate_service.py` (17496) and
`task_execution_service.py` (16646) are close behind and also churn-heavy.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| `src/backend/models.py` | 7166 | critical (>800) | Centralized Pydantic models file (Invariant #14) — size is structural, not a smell; split only if a natural domain boundary emerges |
| `src/backend/client_portal/service.py` | 6969 | critical (>800) | Extract sub-services by client-portal concern (asks/service.py already split out) |
| `src/backend/db/migrations.py` | 6550 | critical (>800) | Expected growth — append-only versioned migration log (Invariant #3); not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| `src/backend/main.py` | 159 | Expected — central FastAPI app registering ~500 endpoints across 72 routers |
| `src/backend/database.py` | 73 | High fan-out — facade re-exporting many `*Operations` mixins (Invariant #2); structural |
| `src/backend/services/agent_service/crud.py` | 54 | Also a top-3 hotspot — coupling compounds the refactor case |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 6 real markers (11 raw grep hits; 5 are false positives —
  `XXXXXX`/`XXXX` mktemp templates and format-string placeholders in
  `skill_gate_service.py`, `agent_service/read_only.py`, `mcp_connect_service.py`,
  `aauth/requirement.py`)
- Top smell-dense files: `src/backend/services/monitoring_service.py` (2), `src/backend/routers/ops.py` (2)

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** — extract system-manifest/deploy orchestration into a dedicated
   `services/system_deploy_service.py`, leaving `system_service.py` as the thinner CRUD/status
   layer. Estimated reduction: ~1500–2000 lines. Supports Invariant #1 (layer-per-file before a
   file becomes unreviewable).
2. **`agent_service/crud.py`** — the highest-churn file in the codebase (53 commits/90d); likely
   candidate for splitting create/update/delete paths into sibling modules under the existing
   `agent_service/` package (mirroring the `lifecycle.py`/`helpers.py` split already in place).
   Supports Invariant #1.
3. **`chat_execution_service.py`** — separate the idempotency/dispatch-CAS bookkeeping (Invariant
   #18 territory) from turn-content assembly; the file currently conflates both. Supports
   Invariant #1 and reduces blast radius around the dispatch-activity-close contract documented
   in `architecture/execution.md`.

### Notes

- `radon` was not on `PATH` in this run's container (only under `~/.local/bin`); installed via
  `pip install --user radon` and invoked with an adjusted `PATH`. No fallback proxy was needed.
- Baseline comparison window: 2026-12-22 → 2027-01-02 (11 days; this run was triggered because
  the prior baseline exceeded the 7-day auto-refresh threshold).
