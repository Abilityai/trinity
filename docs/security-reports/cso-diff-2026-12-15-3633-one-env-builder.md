# /cso --diff — #3633 one container-env builder (2026-12-15)

**Mode**: diff, daily gate (8/10). **Scope**: uncommitted branch `feature/3633-one-env-builder` vs `origin/dev` (41 files + 5 new).

## Result
No findings at or above the gate. 0 CRITICAL, 0 HIGH, 0 MEDIUM.

## What changed, security-relevant
| Area | Change | Verdict |
|---|---|---|
| Git PAT gate (ent#162 / #211) | Moved into `container_env.git_inputs_from_db`; `per_agent_only` stated by `context_for_drift`, `effective` by `context_for_rebuild` | Preserved. `test_ent109_git_env_seam.py` pins one gate per adapter; parity test covers never-introduce and carried-PAT cases |
| Broker mode (ent#1278) | Decided once from the carried env through `wants_broker` | Preserved; `test_ent1278_git_token_broker.py` green |
| Subscription token (#1187 decision 7) | Claude-only gate moved to `_persisted_auth` and `crud._auto_assign_subscription` | Preserved; a non-Claude context never carries `subscription_id` |
| `ANTHROPIC_API_KEY` on non-Claude runtimes | Drift and rebuild now follow `use_platform_api_key` for every runtime | Not new exposure: creation on `dev` already bakes the platform key for every runtime (`crud._build_base_env`); recreate now matches creation and `check_api_key_env_matches` |
| `ENABLE_SSH` (ent#1168) | Set to `false` on every path, including drift | Tightening: a baked `true` no longer survives a recreate |
| `env_overrides` (#1854) | Restricted to `TRINITY_MCP_*`; other keys raise | Tightening |
| Error messages | `EnvContractError` names keys only, never values | Clean |
| Logging | One warning in `container_env.py` (Gemini key missing), carries no value | Clean |
| Migration | Nullable `agent_git_config.upstream_repo` (a repo name), both tracks, SQLAlchemy-parameterized writer | Clean; no credential column added (Invariant #12 unaffected) |

## Phases
- P0/P1: no new endpoint, WebSocket, MCP tool or agent-context ingress. Quicklist rows untouched by the diff.
- P2: working-tree diff scanned for key prefixes, private IPs, emails: none. No commits on the branch yet.
- P3/P4/P5: no dependency, lockfile, Dockerfile, compose or workflow change in the diff.
- P6: backend→agent auth unaffected; `TRINITY_AGENT_AUTH_TOKEN` still derived per agent and fail-closed (`derive_agent_token`).
- P7 ASI03: credential placement per site unchanged except G4 above. P8: no shipped skill/template change.
- P9 A10: builder fails closed on a missing verdict, a double owner, a non-string verdict and a disallowed override.

## Guards run (challenged controls)
`test_ent109_git_env_seam`, `test_ent1278_git_token_broker`, `test_github_pat_fallback`, `test_1574_gh_token_wiring`, `test_1168_agent_ssh_bind`, `test_ent123_tokenless_clone`, `test_1816_system_agent_convergence`, `test_2572_credentialless_adoption`, `test_292_cmdline_credential_leak`, `test_ent435_settings_sink_guard`, `test_3633_container_env_parity`, `test_3633_env_builder_guard`: 433 passed.

## Hypotheses
None.

## Coverage gaps
- No Docker pass (diff mode, no image change).
- No dependency scanner run (no dependency change in the diff).
- No independent verifier subagent: no finding reached the gate to verify.
