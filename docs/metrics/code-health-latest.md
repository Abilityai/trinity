## Code Health Report — 2026-12-22 (eaafc9581)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 23456 | ↑ (was 20188) |
| Files > 300 lines | 325 | → (was 308) |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | `src/backend/services/system_service.py` | 32 | 733 | 23456 | 5417 |
| 2 | `src/backend/services/agent_service/crud.py` | 64 | 340 | 21760 | 5292 |
| 3 | `src/backend/services/chat_execution_service.py` | 51 | 353 | 18003 | 4251 |

**Interpretation**: `system_service.py` overtook `client_portal/service.py` as the top
hotspot this run — its complexity score (733) is now by far the highest of any backend
file (next is `command_allow_list.py` at 543), while still seeing regular churn (32
commits/90d). `agent_service/crud.py` and `chat_execution_service.py` round out the top 3,
both combining high churn (64 and 51 commits respectively) with substantial complexity —
consistent with their roles as the agent-lifecycle and chat-execution entry points named in
the Architecture Map (`architecture/agent-lifecycle.md`, `architecture/execution.md`).

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| `src/backend/models.py` | 7017 | critical (>800) | Centralized Pydantic models file (Invariant #14) — size is expected by design; split by domain area if it keeps growing |
| `src/backend/client_portal/service.py` | 6883 | critical (>800) | Extract sub-services by portal concern (asks, delegate, roster) |
| `src/backend/db/migrations.py` | 6459 | critical (>800) | Append-only versioned migration history (Invariant #3) — size is expected by design, not a refactor candidate |

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| `src/backend/main.py` | 157 | Very high fan-out — expected for the FastAPI app wiring every router (#1028 package pattern already applies to the largest domains) |
| `src/backend/database.py` | 73 | High fan-out — facade importing every `XOperations` mixin class (Invariant #2); size matches its role as the DB facade |
| `src/backend/services/agent_service/crud.py` | 51 | High fan-out — also a top-3 hotspot; worth checking for responsibilities that could move to sibling modules in the package |

### Stale Smell Inventory

- **Total TODO/FIXME/HACK/XXX markers**: 10
- Top smell-dense files: `skill_gate_service.py` (2), `monitoring_service.py` (2), `routers/ops.py` (2)
- Caveat: several matches are `mktemp`/placeholder template literals containing the literal
  string `XXXX`, not real markers (e.g. `skill_gate_service.py:1411`, `read_only.py:71`,
  `aauth/requirement.py:13`). Real actionable TODOs: `migrations.py:1102` (thread cleanup
  job), `monitoring_service.py:566,951` and `routers/monitoring.py:511` (alert-rate / recent
  alerts not yet wired), `routers/ops.py:410,433` (dedicated alerts table not yet implemented).

### Suggested Refactorings (Top 3 Hotspots)

1. **`system_service.py`** (complexity 733, now the single most complex backend file) —
   candidate for splitting by sub-domain (fleet health / manifest / system lifecycle) into a
   `services/system/` package, following the Invariant #1 "package, never a second module"
   pattern already used for `routers/settings/` and `services/git_service/`.
2. **`agent_service/crud.py`** (churn 64, the highest of any file this run) — already lives
   inside the `agent_service/` package (Invariant #1); the high churn suggests this is where
   most agent-lifecycle feature work lands, so it's a good candidate for closer per-PR review
   rather than a structural split.
3. **`chat_execution_service.py`** (complexity 353, churn 51) — owns the `/chat` execution
   path (`architecture/execution.md`); consider whether idempotency/CAS-transition logic
   (Invariant #18, #1804's dispatch-activity-close class) can be factored into a shared helper
   used by both this file and `task_execution_service.py`, which shares a similar shape.
