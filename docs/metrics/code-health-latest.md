## Code Health Report — 2026-11-30 (547deefe5)

### Executive Summary

| Metric | Value | Trend |
|--------|-------|-------|
| Top hotspot score | 22348 (`client_portal/service.py`) | → |
| Files > 300 lines | 304 | → |
| Stale TODOs | 10 | → |
| High fan-out files (>20 imports) | 20 | → |
| Circular imports | 0 | → |

Trend baseline: `docs/metrics/code-health-baseline.json` @ 2026-11-24 (c62030cf9). No metric moved by more than 10% this week; the backend's debt profile is holding steady rather than trending up or down.

### Top 3 Hotspots (churn × complexity — highest refactoring ROI)

| Rank | File | Churn (90d) | CC Score | Hotspot Score | Lines |
|------|------|-------------|----------|---------------|-------|
| 1 | `src/backend/client_portal/service.py` | 74 | 302 | 22348 | 6839 |
| 2 | `src/backend/services/task_execution_service.py` | 59 | 276 | 16284 | 3900 |
| 3 | `src/backend/services/system_service.py` | 23 | 707 | 16261 | 5161 |

**Interpretation**: `client_portal/service.py` stays the single highest-ROI refactor target for the sixth consecutive baseline — both the most frequently touched file in the backend (74 commits/90d) and a top-3 complexity score. `task_execution_service.py` and `system_service.py` are effectively tied (16284 vs 16261, a 0.2% gap) and sit on opposite ends of the churn/complexity axis: `task_execution_service.py` is churn-driven (59 commits, moderate complexity), while `system_service.py` is complexity-driven (707 — the single highest complexity score in the backend — but only 23 commits). These are different refactoring shapes: the former benefits from stabilizing its change surface (it's already named in `architecture.md`'s execution invariant as the CAS-gated terminal-writer file), the latter from decomposition regardless of churn.

### Top 3 Size Violations

| File | Lines | Threshold Exceeded | Suggested Action |
|------|----|------|---------|
| `src/backend/models.py` | 6857 | critical (>800) | Split Pydantic models by domain (agent/chat/schedule/credential) — Invariant #14 centralizes router models here but offers no internal substructure |
| `src/backend/client_portal/service.py` | 6839 | critical (>800) | Extract service layer per client-portal sub-feature (asks, work, delegate) — it's already the top hotspot by churn×complexity |
| `src/backend/db/migrations.py` | 6595 | critical (>800) | Monotonically growing by design (append-only versioned migrations, Invariant #3) — not a refactor candidate; exclude from future "critical size" alerting or track separately from organically-grown files |

99 files now exceed the 800-line critical threshold (up from an unmeasured prior count — this is the first run tracking the >800 breakdown explicitly); 185 exceed 500 lines.

### Top 3 Coupling Issues

| File | Import Count | Issue |
|------|-------------|-------|
| `src/backend/main.py` | 154 | Very high fan-out — expected for an app-assembly entrypoint wiring ~72 routers, but worth confirming no business logic rides along with the wiring |
| `src/backend/database.py` | 73 | High fan-out — the DB facade importing every `XOperations` mixin module (Invariant #1/#2 composition pattern); structurally expected, not a smell |
| `src/backend/services/agent_service/crud.py` | 45 | High fan-out in a service module — candidate for checking whether all 45 imports are load-bearing or some are vestigial |

No circular imports detected across `src/backend/`.

### Stale Smell Inventory

- **Total TODO/FIXME/HACK markers**: 10 (unchanged from baseline)
- Top smell-dense files: `services/skill_gate_service.py` (2 — both false positives: `XXXX`/`XXXXXX` inside a unicode-escape comment and a `mktemp` template, not actual markers), `services/monitoring_service.py` (2 — real: unimplemented alert-fetch and error-rate-calculation TODOs), `routers/ops.py` (2 — real: deferred alerts-table work)

Note: of the 10 raw grep hits, 4 are `mktemp`/unicode-escape template strings containing literal `X`/`XXXX` sequences, not debt markers. The real backlog is ~6 TODOs, concentrated in alerting/monitoring (`monitoring_service.py`, `routers/ops.py`, `routers/monitoring.py`) around a not-yet-built alerts table.

### Suggested Refactorings (Top 3 Hotspots)

1. **`client_portal/service.py`** (6839 lines, churn 74, cc 302) — Extract per-sub-feature service modules (the file already has sibling packages `client_portal/asks/service.py` and `client_portal/work/service.py` showing the pattern works); moving portal-delegate and roster logic out would directly reduce both churn concentration and complexity in one file. Supports Invariant #1 (layer-outgrows-one-file → package, not a bigger module).

2. **`services/task_execution_service.py`** (3900 lines, churn 59, cc 276) — This is the CAS-gated terminal-writer file named in `architecture.md`'s execution invariant; its churn is structural (every new trigger/terminal-effect type touches it). Rather than splitting the file (risky given the CAS-winner-must-close-dispatch-activity invariant), consider whether newer terminal-effect handlers can be registered via a dispatch table instead of added inline, reducing the *rate* of future churn without touching the CAS-critical core.

3. **`services/system_service.py`** (5161 lines, churn 23, cc 707) — Lowest churn but highest complexity of the three; a good decomposition candidate precisely because low churn means a split is lower-risk (fewer concurrent in-flight changes to rebase). Candidate for `services/system_service/` package split (Invariant #1 pattern) by sub-domain (manifest handling, deploy orchestration, teardown) — would cut the single largest complexity score in the backend roughly in proportion to how many sub-domains are extracted.

---
*Generated by `/code-health`. Dashboard only — no GitHub issues filed. Debt-to-issue conversion happens in `/groom`'s Debt Health section.*
