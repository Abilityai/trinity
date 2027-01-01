# CSO diff audit — #1408 confined-rail settle gate (PARTIAL)

- Date: 2026-12-15
- Mode: daily, `--diff` against `origin/dev`.
- PARTIAL: no Docker pass. Image-internal checks were out of scope because the diff touches no image, dependency or compose file.
- Scope: 26 files. They cover:
  - `services/settle_outcome.py` (new) and `nevermined_payment_service.py`.
  - `paid_turn_service.py`, `platform_alerts.py` and `operator_queue_service/__init__.py`.
  - `db/nevermined.py`, `db_models.py`, and the text of the 501 `routers/nevermined.py` endpoint.
  - One badge entry in `NeverminedPanel.vue`, one sentence in the MCP description, docs, and tests.

## Findings

None. No finding met the 8/10 gate.

## Controls challenged

| Area | Check | Result |
|---|---|---|
| Secrets (P2) | Grep of every added line for credential prefixes, JWT shapes, emails and private IPs | No hits. Test tokens are minted at runtime. |
| Supply chain (P3) | Diff touches no `requirements`, lockfile or Dockerfile | Not applicable |
| CI/CD (P4) | No workflow changes | Not applicable |
| Attack surface (P1) | No new route, WebSocket channel, MCP tool or ingress | Unchanged |
| A01 / ASI03 | `settle-unknown-` added to `_RESERVED_ID_PREFIXES`, so an agent cannot pre-create the row and suppress it through `create_item`'s ON CONFLICT | Pinned by `test_1408_settle_outcome.py` and `test_3246_platform_alerts_registry.py` |
| ASI09 | The alert text is platform-authored. Its only interpolation is the agent name, which is validated at creation. The kind is `CLEARS_PERSON`. | OK |
| LLM02 / A09 | SDK settle errors (`facilitator_api.py`) carry the backend code and message or the `requests` error text. The access token travels in the body and headers, never in the URL or the message. | No token in logs or stored errors |
| Capability confinement | The payer token never reaches the paid or A2A execution bridges. Agent-side code never names the NVM key. Only the payment service calls `settle_permissions`. | Pinned by `test_1408_confined_rail_guard.py`, which has a positive control |
| A10 failure direction | `_report_settle_unknown` fails open, as documented ("Never raises"). `is_single_use_token` fails open to v2, as documented. The worst case is a re-drive after a refusal returning `0059`, which reads as unknown and files a false alert. No double charge. Settle classification fails toward `unknown`: a missing HTTP status and any unrecognized 4xx both read as unknown. | Stated and safe |

## Hypotheses

None.

## Coverage gaps

- Docker pass: not run. The diff changes no image.
- Stack CVE quicklist: none of its pins are in the diff, so it was not re-verified.
- Full-history secrets scan and zizmor: out of `--diff` scope.
