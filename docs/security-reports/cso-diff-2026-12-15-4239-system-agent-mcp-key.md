# /cso --diff — #4239 system agent MCP key re-bake (2026-12-15)

**Mode:** diff, daily gate (8/10). **Scope:** branch `feature/4239-system-agent-empty-mcp-key` vs `origin/dev` merge-base. PARTIAL by rule 8 (no Docker pass); the diff touches no image, compose, dependency or workflow, so the image-internal phases have no overlap.

## Surface changed
- No new endpoint, router, MCP tool, WebSocket channel, dependency, workflow or Dockerfile.
- New service function `agent_mcp_key_service.rebake_system_agent_key` mints a `scope='system'` key for `trinity-system` and bakes it into the container env. Reached only from `start_agent_internal` on a cold start whose key predicate drifted.
- `db.create_agent_mcp_api_key` gains `scope=`; `list_active_agent_key_ids` / `delete_superseded_agent_keys` gain `scope=` (default `agent`, unchanged for existing callers).

## Checks
| Check | Result | Evidence |
|---|---|---|
| ASI03: who can cause a system-key mint | Same principals that could already cold-start/recreate `trinity-system`: admin `POST /api/system-agent/restart` (`reject_agent_principal` + `assert_admin`), boot, `POST /api/agents/trinity-system/start`. Agent keys are fenced by `enforce_agent_spawn_scope` (target must be spawned by the caller); `ops_write` is refused by `_refuse_ops_write_protected_target`. | `routers/system_agent.py:244-245`, `routers/agents.py:930`, `dependencies.py:2046-2050` |
| Plaintext exposure | Key goes only into `env_overrides`; never returned, logged or audited (audit: id + 20-char prefix, the #1854 precedent). Liveness compare is full-key `secrets.compare_digest`. | `agent_mcp_key_service.py` rebake, `_new_key_is_live` |
| Privilege downgrade window (#1816) | Closed: scope written in the INSERT; the post-insert `_set_system_scope` UPDATE is gone. | `db/mcp_keys.py` `scope=scope` |
| Prune blast radius | `scope='system' AND agent_name='trinity-system' AND id IN captured AND id != keep`. Cannot touch agent, user, connector or ops keys. Runs only when the winning container carries the new key. | `db/mcp_keys.py` delete, rebake liveness branch |
| AC2 (running system agent never recreated) | Unchanged; deferral runs before the mint. `allow_key_mint=False` refusal skipped only for a running system agent, where nothing is minted. | `lifecycle.py` start_agent_internal |
| A10 failure direction | Predicate: exception → no drift (stated, pre-existing). Re-bake: lock not held / mint error → no-op; recreate error → new row dropped, error propagates; post-recreate bookkeeping error → logged, start succeeds. All stated in docstring/comments. | rebake docstring |
| Concurrency (two uvicorn workers) | Capture→mint→recreate→liveness→prune under the shared regen lock; a lost race drops the new key and keeps the old. | tests `test_rebake_not_live_*`, `test_rebake_without_lock_*` |
| Secrets in diff | None (`git diff` grep for `sk-`, `ghp_`, `xox`, `AKIA`, emails, IPs). | — |

## Findings
None at the 8/10 gate.

## Hypotheses
None.

## Coverage gaps
- No Docker pass (rule 8): image-internal phases not run; no overlap with this diff.
- Phase 3 scanners not run: diff changes no dependency.

## Delta: status panel (`_system_agent_key_status`)
- Reached only through `GET /api/agents/{agent_name}/mcp-key`: `OwnedAgentByName` + `reject_non_interactive_principal` (`routers/agent_mcp_key.py:64-73`). No new route or principal.
- Response carries fixed health strings, `scope="system"` and `exists`; no key id, prefix, hash or plaintext (narrower than the regular-agent branch, which returns id + prefix).
- Container read is the existing Docker inspect (`_container_env_health`), fail-soft to no verdict; DB read fail-soft to "row exists" so a blind read never claims `missing` (stated in code).
- Findings: none.
