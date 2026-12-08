# Feature Flow: Amazon Bedrock Model Provider (RT-BEDROCK)

> Requirement: [runtimes.md › RT-BEDROCK](../requirements/runtimes.md#rt-bedrock--amazon-bedrock-as-the-platform-model-provider-for-claude-code-agents). Operator guide: [docs/user-docs/credentials/amazon-bedrock.md](../../user-docs/credentials/amazon-bedrock.md).

## Overview

An operator setting in the backend env moves every Claude Code agent from the Anthropic API (platform `ANTHROPIC_API_KEY` or a subscription's `CLAUDE_CODE_OAUTH_TOKEN`, SUB-002) onto Amazon Bedrock. The container env carries `CLAUDE_CODE_USE_BEDROCK=1`, `AWS_REGION` and, by mode, `ANTHROPIC_BEDROCK_BASE_URL` + `CLAUDE_CODE_SKIP_BEDROCK_AUTH=1` (a gateway that signs) or `AWS_BEARER_TOKEN_BEDROCK` (a Bedrock API key), and neither Anthropic credential. Gemini, Codex and OpenCode agents are untouched.

## User Story

As the operator of a Trinity deployment whose model access goes through AWS, I want every Claude Code agent to call Claude on Amazon Bedrock, ideally through a gateway that holds the AWS credentials, so that no Anthropic key or AWS secret has to sit in agent containers and the spend lands on the AWS account.

## Entry Points

- **Backend env** (read on every call, no cache): `TRINITY_MODEL_PROVIDER` (`""`/`anthropic` | `bedrock`), `TRINITY_BEDROCK_REGION` (required for `bedrock`), `TRINITY_BEDROCK_BASE_URL`, `TRINITY_BEDROCK_SKIP_AUTH`, `TRINITY_BEDROCK_BEARER_TOKEN`. Wired in `docker-compose.yml`, `docker-compose.prod.yml`, `docker-compose.hosted.yml`; documented in `.env.example`.
- **Boot**: `main.py::_log_startup_environment` → `model_provider.validate_model_provider_env()`.
- **Create**: `POST /api/agents` → `crud._stage_config_files` (gate) → `crud._build_env_vars`.
- **Start** (any start, running or not): `lifecycle.start_agent_internal` → `helpers.check_api_key_env_matches` → `recreate_container_with_updated_config`, or `recreate_missing_container` → `_apply_persisted_auth_env` when the container is gone.
- **Reads**: `GET /api/subscriptions/agents/{name}/auth`, `GET /api/agents/subscription-pressure`, `GET /api/ops/auth-report`.

## Frontend Layer

### Components

- `src/frontend/src/components/AgentHeader.vue`: the funding badge reads **Bedrock** (`neutral` variant, title "Using Amazon Bedrock (set by the platform operator)"); the overlaid subscription switcher is hidden for `auth_mode === 'bedrock'`.
- `src/frontend/src/components/agent-settings/GeneralPane.vue`: Funding shows **Amazon Bedrock** / "Set by the platform operator"; `canChangeFunding` is false for `bedrock`.

### State Management

No store change: both components read the existing `authStatus` prop (`AgentAuthStatus`). `utils/subscriptionPressure.js` keys on `auth_mode === 'subscription'` only, so a `bedrock` row draws no pressure chip.

## Backend Layer

### Business Logic

`src/backend/services/model_provider.py` (leaf: `os`/`re`/`urllib`, one lazy import of `is_claude_runtime`):

- `bedrock_config()` → `None` (Anthropic) or a frozen `BedrockConfig` (`bearer_token` excluded from `repr`). Raises `ModelProviderConfigError` naming the variable for: unknown provider; `bedrock` without a region; a region not shaped `xx-name-N`; a base URL that is not `http(s)://host`; a non-boolean skip flag; skip-auth without a base URL; skip-auth together with a bearer token.
- `apply_model_provider_env(env, runtime)`: **the one writer**, called after the key/subscription juggle at creation (`crud._build_env_vars`), system-agent creation (`system_agent_service._create_system_agent`), the drift recreate and the rebuild-from-nothing. Non-Claude runtime: no-op. Bedrock: pop `BEDROCK_ENV_KEYS` + `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN`, then set `container_env()`. Anthropic: pop `BEDROCK_ENV_KEYS` only when the marker `CLAUDE_CODE_USE_BEDROCK` is present, so an `AWS_REGION` some other path wrote survives.
- `model_provider_env_matches(env, runtime)`: the drift verdict `check_api_key_env_matches` consults first, with the runtime resolved exactly as the recreate resolves it (`AGENT_RUNTIME` env → `trinity.agent-runtime` label → `claude-code`). `None` = no opinion (non-Claude, or Anthropic on a never-Bedrock container) and SUB-002 decides; otherwise the writer's output is exactly what it accepts, so a recreate converges in one pass.

Subscription side (`subscription_service.py`): `derive_auth_mode(..., bedrock=True)` → `"bedrock"` (first); `get_agent_auth_mode` reads the runtime label (`docker_service.get_agent_runtime`, off-thread) only when Bedrock is on and blanks `subscription_name`/`subscription_id` for a Bedrock agent; `is_claude_auth_configured` is true under Bedrock; `credentialless_agent_names`, `no_credential_next_step` and `connect_agents_to_first_credential` stand aside (no #2572 adoption, no ent#582 connect). `crud._apply_subscription_env` skips the #74 auto-assign.

Routers: the pressure batch reads runtimes with one `agent_container_runtimes()` call when Bedrock is on (unreadable Docker → `claude-code`); `/api/ops/auth-report` adds `summary.using_bedrock` and `by_auth_mode.bedrock`.

### Agent image

`docker/base-image/agent_server/services/execution_env.py`: `RUNTIME_PROTECTED_KEYS["claude"]` = `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_SKIP_BEDROCK_AUTH`, `AWS_BEARER_TOKEN_BEDROCK`: refused from `.env` on a Claude agent, container baseline still applies. `ANTHROPIC_BEDROCK_BASE_URL` was already a routing name, pinned to the baseline value by `60-routing-env.json`. `AWS_REGION` is deliberately not protected. Mirrored in `src/backend/services/credential_ask_policy.py::_AGENT_RUNTIME_PROTECTED_KEYS`. `error_classifier._diagnose_exit_failure` no longer reports "No authentication configured" when `CLAUDE_CODE_USE_BEDROCK` is set.

## Side Effects

- Creating or recreating a Claude agent under Bedrock drops `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` from its container env. DB rows (`subscription_id`, `use_platform_api_key`) are not modified; switching back to Anthropic restores the SUB-002 env from them on the next start.
- Turning Bedrock on, off, or changing any of the five settings makes every Claude agent's next start a recreate (workspace volume kept).
- In bearer mode the Bedrock API key is in every Claude agent's container env.

## Error Handling

| Condition | Result |
|---|---|
| Broken config at boot | `ModelProviderConfigError` from the lifespan: the backend does not start; the message names the variable |
| Broken config at create | `503 Model provider misconfigured (ModelProviderConfigError — details in backend logs)` from `_stage_config_files`, before the MCP key, subscription or container; the reason is logged (#4284) |
| Broken config at recreate / rebuild | `ModelProviderConfigError` propagates (unreachable once boot has validated, since the env is fixed for the process) |
| Docker unreadable on an auth-mode read | Runtime falls back to `claude-code` (the documented `get_agent_runtime` default) |

## Security Considerations

- Gateway mode keeps every AWS credential out of agent containers; bearer mode does not, and the user guide says so.
- The bearer token never reaches a log line or a `repr`; the boot log names the mode only.
- The three Bedrock names cannot be set from an agent's `.env`, so the provider the platform reports is the one the spawn env carries. Claude Code's settings `env` (agent-writable `settings.json`) can still set the switch: with every base URL pinned that is a model-swap path with the agent's own credentials, not a credential redirect (the existing ent#1001 position for `CLAUDE_CODE_USE_*`).
- Trade-off: an agent can no longer enable Bedrock for itself from `.env` on an Anthropic-mode instance.

## Testing

- `tests/unit/test_bedrock_model_provider.py`: config parsing and every refusal; the writer (set, clear, idempotent, non-Claude untouched); creation through `crud._build_env_vars` (no subscription auto-assign); the create gate through `crud._stage_config_files`; the real `recreate_container_with_updated_config` and `_apply_persisted_auth_env`, each fed back into `check_api_key_env_matches` (no recreate loop); drift cases; subscription stand-aside; auth mode on the per-agent status and the pressure batch; the agent image's `build_execution_env` refusing the names on Claude and allowing them elsewhere; the credential-ask mirror; the error classifier.
- `tests/unit/test_ent1066_credential_ask_kind.py::TestReservedNamesMirrorTheAgentImage`: parity between the agent image and the backend mirror.

## Related Flows

- [subscription-management.md](subscription-management.md) (SUB-002, the env juggle this runs after)
- [credential-injection.md](credential-injection.md) (protected `.env` names, ent#1001 routing pins)
- [agent-lifecycle.md](agent-lifecycle.md) (start-path drift checks and recreate)
- [model-selection.md](model-selection.md) (the `--model` value Claude Code maps to a Bedrock id)
