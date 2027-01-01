# Feature: OpenCode Runtime (#2981)

## Overview

**OpenCode** is the fourth `AgentRuntime`, alongside Claude Code (default),
Gemini CLI and Codex. An agent runs on OpenCode when its template declares
`runtime: { type: opencode, model: "<provider>/<model>" }`; the backend creates
the container with `AGENT_RUNTIME=opencode`, and
`agent_server/services/opencode_runtime.py` implements the ABC over
`opencode run --format json --auto`. The CLI is pinned to **v1.18.32**.

What OpenCode adds over the other three is the **model source**: one runtime
reaches any models.dev provider (OpenRouter, Anthropic, OpenAI), a local Ollama,
or any OpenAI-compatible endpoint, chosen by the `provider/` prefix of the model
id. Requirements: [runtimes.md §14.4 and RT-OPENCODE](../requirements/runtimes.md).
Architecture: [agent-runtime.md](../architecture/agent-runtime.md#agent-runtimes--multi-runtime--harness--runtime-1187).

## Flow: UI → API → Runtime → Side Effects

1. **Create.** Template `runtime.type: opencode` → `crud.py` sets
   `AGENT_RUNTIME=opencode` + the `trinity.agent-runtime` label, and
   `settings_service.apply_opencode_provider_env` injects the platform provider
   tier **into `runtime == opencode` agents only**: `OPENROUTER_API_KEY` from the
   `openrouter_api_key` setting and `OPENCODE_DEFAULT_PROVIDER_BASE_URL` from
   `opencode_default_provider_base_url`. OpenCode agents skip Claude-subscription
   auto-assign (`is_claude_runtime()` gate); `lifecycle.py` mirrors it on recreate.
   `runtime.model` is shape-checked by `helpers.validate_runtime_model` — not
   `provider/model` is a named 400.
2. **Startup** (`startup.sh`). `CLAUDE.md` is copied to `AGENTS.md` (Abilityai/lilu#627
   — a copy, refreshed per turn by `refresh_agents_md()`), the pre-seeded provider
   `node_modules` tree is copied from `/opt/trinity/opencode` into `OPENCODE_CONFIG_DIR`,
   and `OPENCODE_DISABLE_AUTOUPDATE` and the other OpenCode switches are exported.
3. **Dispatch** (backend). A turn with no explicit model gets
   `task_execution_service._default_model_for()`: for OpenCode that is
   `platform_default_model_opencode` (a `provider/model` id), never the fleet
   Claude default, which OpenCode refuses as "missing a provider prefix". Unset →
   `None`, and the agent's own `AGENT_RUNTIME_MODEL` / CLI default applies. The
   `/api/chat` and `/api/model` paths validate `provider/model` the same way
   (Abilityai/lilu#652).
4. **Turn** (`opencode_runtime.py`). Per turn, `_prepare_turn_config` writes a
   0600 `opencode.json` under a per-turn `XDG_CONFIG_HOME`:
   - the platform prompt in `instructions:` (there is no system-prompt flag),
     as the fixed path `/proc/self/fd/3`: a sealed memfd placed at fd 3 by a
     no-shell wrapper (`python3 -I -S`), so the path and the bytes are the same
     on every turn and the provider prompt cache can read them (#5156). The
     per-turn Execution Context block is not in it: it opens the stdin message
     inside `<trinity-turn-context>`. Off Linux the text is a file in the turn
     dir, and a turn whose memfd cannot be sealed is refused (500, turn dir
     removed);
   - `.mcp.json` translated onto the `mcp:` key (`opencode_mcp.py`);
   - the env-declared provider blocks (`opencode_provider.apply_provider_config`);
   - `.claude/commands/*` and `.claude/skills/*/SKILL.md` as `command.<name>`;
   - the tool policy: guardrail `disallowed_tools` and read-only denies.
   Before that, `check_sources` may refuse the turn (see **Turn authority** below).
   The child env then gets `OPENCODE_DISABLE_SHARE=1` and, in read-only mode,
   `OPENCODE_PERMISSION` (see **B1** below). The message is written to **stdin**
   and stdin closed (see **B2**). `/name args` runs as `--command name -- args`.
5. **Parse.** JSON lines; the response is the last step's concatenated `text`
   parts. Cost is native (`step_finish.cost`); `input_tokens` is the last step's
   (each step re-sends the session). A turn on the managed model source is given
   no price, so its reported 0 is stored as not reported (`cost_usd: null`) and
   the agent header shows "—" (trinity-enterprise#1350). An empty final text is a failed turn.
6. **Side effects.** Session id recorded for chat continuity (`--session`), the
   Session tab resumes via `resume_session_id`, and the #1083 async 202 path is
   open (`async_dispatch=True`).

## Container-start check (trinity-enterprise#1387)

1. **Start.** `main.py` calls `opencode_start_check.schedule_start_check(app)`;
   on OpenCode (and only when `runtime_available`) the startup handler sets
   `runtime_start_check: checking` and starts a task that waits out the orphan
   sweep's boot grace (`orphan_sweeper._startup_delay_seconds()`, 90 s) and
   then calls `run_check()`. The wait is there because the turn's cleanup
   sweeps the container (`utils/orphan_sweep`) while `startup.sh` may still be
   running boot steps.
2. **Stand-in.** `run_check` serves an endpoint on `127.0.0.1:<free port>`
   (`_StandIn`) that streams one word chosen for this check, behind a key
   chosen for this check (`Authorization: Bearer` or `x-api-key`): OpenAI-
   compatible chat completions, and Anthropic Messages on `/messages`. It calls
   `execute_headless(..., stand_in=(base URL, key))` with no execution id, so
   the ent#1384 turn-scope gate reads it as no platform turn and nothing
   outside the runtime reaches `_execute_opencode`.
   - Agent with its own provider: the model is `trinity_start_check/reply`,
     and the runtime declares that provider from the stand-in
     (`_stand_in_provider_env`), set after the agent's `.env`; the turn's own
     fixed names still win.
   - Agent on a managed model source (`model_source_marked()`): no model is
     sent, so the turn runs at the agent's own level on the `managed` provider,
     the only model such an agent may run. The runtime puts the stand-in's
     address in place of the source's, drops the source's headers, and sets the
     check's key as `TRINITY_MODEL_SOURCE_API_KEY` in that spawn's env. A turn
     sent afterwards reads the source from the container baseline as before.
3. **Turn.** `execute_headless` runs as for any task turn (`_execute_with_stall_retry`
   → `_execute_opencode`): the agent's workspace,
   state folder, `.mcp.json`, guardrails and read-only mode, the authority
   checks, platform instructions through the sealed descriptor and an
   Execution Context block, the image's provider seed copied into the turn's
   config folder and an existing `~/.opencode` settled
   (`_settle_plugin_install`), so OpenCode starts no plugin install during the
   turn (FR-8f), the pinned binary, the stall watchdog. The stall
   window is the one a real turn on this agent gets
   (`check_window_seconds()`: `OPENCODE_STALL_TIMEOUT_SEC`, 300 s, never more
   than the agent's turn timeout), plus `AFTER_FIRST_OUTPUT_SEC` (60 s) to
   finish, never more than the turn timeout.
   The check's time leaves less than `_MIN_RETRY_BUDGET_SEC` after a stall,
   so a stalled check turn is not relaunched.
4. **Verdict.** `ok` when the response is the stand-in's random word;
   `stalled` on a 504; `refused` on a 400 (a provider, model or source
   refusal before OpenCode starts) or the 500 for instructions that could not
   be sealed (`INSTRUCTIONS_UNAVAILABLE_DETAIL`); `failed` otherwise (a
   stand-in that cannot start included). Logged as
   `[OpenCode] start check: …`. One sample on the state folder `startup.sh`
   has just cleared; what it does not exercise is listed in
   [runtimes.md FR-8g](../requirements/runtimes.md).
5. **Health.** `/health` → `runtime_start_check` (OpenCode only).
   `monitoring_service.check_business_health` reads it into
   `BusinessHealthCheck.runtime_start_check`, and `aggregate_health` returns
   `unhealthy` with the fixed reason in `RUNTIME_START_CHECK_ISSUES` for
   `stalled`, `failed` and `refused`. The reason is the agent's health issue in
   `GET /api/monitoring/agents/{name}` (anyone who can see the agent), on the
   admin-only Health tab and in status-change alerts; the agent Overview shows
   the verdict only.

## Model sources

| Prefix | Configured by | Notes |
|---|---|---|
| `openrouter/…` | `OPENROUTER_API_KEY` in the agent `.env`, else the platform `openrouter_api_key` setting | Built-in provider, no block needed. No key anywhere → refused before the subprocess |
| `ollama/…` | `OPENCODE_PROVIDER_OLLAMA_BASE_URL` in the container env (the owner's own provider named `ollama`) > platform `opencode_default_provider_base_url` > the container's default gateway | `/v1` appended; the turn's model is always declared |
| `<id>/…` (any) | `OPENCODE_PROVIDER_<ID>_BASE_URL` in the container env, written from the owner's own provider setting; `_API_KEY`, `_MODELS` also from `.env` | `<ID>` is lower-cased into the provider id; only the pre-seeded `@ai-sdk/openai-compatible` driver is accepted |
| `anthropic/…`, `openai/…` | the provider's own key in `.env` | models.dev providers |
| `azure/…`, `amazon-bedrock/…`, `google-vertex/…`, … | the provider's own key in `.env`; its account, project, region or instance from the owner's setting or the container (below) | models.dev providers |

The provider block is computed **per turn** from the spawn env (the agent `.env`
over the container baseline, #1999), so a changed key or model list in `.env`
applies on the next turn with no restart. A provider's address and driver
(`_BASE_URL`, `_NPM`, `OPENCODE_OLLAMA_BASE_URL`) are refused from `.env`
(`execution_env.RUNTIME_ENV_ALLOW` keeps only the settings that are not an
address, trinity-enterprise#1385), so only the container env sets them, and a
provider declared in `.env` with no address the platform takes fails the turn
with a 400 that says so (`opencode_provider.ADDRESS_NOT_FROM_ENV`). So does a
turn on a provider whose only line in `.env` is the ignored address
(`require_provider_address`). `openrouter/…` has its own address: an ignored
`OPENCODE_PROVIDER_OPENROUTER_BASE_URL` leaves the turn on OpenRouter itself.

**The owner's own provider** (trinity-enterprise#1385):
`OwnProviderRow.vue` (Settings → General, OpenCode agents, owner or admin) →
`stores/agents.js::setOpenCodeProvider` → `PUT /api/agents/{name}/opencode-provider`
(`routers/agent_opencode_provider.py`, `OwnedAgentByName` + `require_person`) →
`services/agent_opencode_provider_service.py::validate` →
`db.set_agent_opencode_provider` (`agent_ownership.opencode_provider`, `{id, base_url}`,
no key). On the next create or recreate `settings_service.apply_opencode_provider_env`
replaces every address name in the container env with
`OPENCODE_PROVIDER_<ID>_BASE_URL`; `helpers.check_opencode_provider_env_matches`
makes a cold start recreate a container that does not match. In the container the
agent server takes that name from the baseline (`.env` cannot set it), and the
per-turn provider block points the turn there with the key from `.env`.

**A built-in provider's account** (trinity-enterprise#1914): the same row, route
and column take `{id, settings}` for a provider in
`agent_opencode_provider_service.ACCOUNT_PROVIDERS`; the row draws its fields
from the read's `builtin_providers`. The container gets one
`OPENCODE_PROVIDER_<ID>_<FIELD>` per value. In the agent server, on a turn whose
model is on a provider of `opencode_provider.BUILTIN_ACCOUNTS`:

1. `execution_env.hold_env_names` sets every variable OpenCode reads for that
   provider's account back to the container's value, or leaves it out, and
   records the ones `.env` had set for the owner's ignored-names list. On an
   Azure turn it leaves out `ANTHROPIC_API_KEY`, for the agent's tools too, and
   on any turn the address form's `_API_KEY` and `_MODELS` lines of a provider
   whose account the owner set (`address_form_lines`);
2. `apply_provider_account` writes the owner's value under all of a value's
   names, or refuses the turn with a 400 that names the variable and the setting
   when `.env` alone had it. `GOOGLE_VERTEX_API_KEY`, with which OpenCode calls
   Gemini at an address that names no project, is held the same way and refused
   when it was the only Google credential;
3. `check_sources` refuses the turn when `auth.json`'s entry for that provider
   names an account, or for `google-vertex` holds a key;
4. `apply_provider_config` puts the Azure key on an Azure provider, so all of
   its drivers are called with it.

A turn on any other provider keeps the names for the agent's own tools. A
provider the owner gave an address skips the refusals in 2 and 3.

An operator's own `provider.<id>` in `opencode.json` wins on
`npm`/`options`; model lists are unioned.

**Images** (Abilityai/lilu#660). The pinned binary accepts an image only on a
model whose capabilities include image input. Config-only providers (Ollama, any
URL-declared endpoint) therefore default to **no** images; models.dev providers
default to yes. `OPENCODE_PROVIDER_<ID>_IMAGES=true|false` overrides either, and
`capabilities().image_input` reports the configured model's provider.

## An agent on a managed model source (trinity-enterprise#1350)

A registered provider can pay for an agent's model use
([agent-lifecycle.md](../architecture/agent-lifecycle.md), Model Source Provider
Seam). The backend writes the source into the container baseline under generic
names (`TRINITY_MODEL_SOURCE=managed` and `TRINITY_MODEL_SOURCE_*`); the agent
server is their only reader and takes them from the baseline, never from `.env`.

- **One provider.** `opencode_provider.managed_source` reads the values and
  `build_managed_provider` builds `provider.managed` on `@ai-sdk/anthropic`. It
  is the whole provider map of the per-turn file and of the top layer, and
  `enabled_providers` is `["managed"]` and `disabled_providers` empty, so a
  workspace `model`, `small_model`, agent `model:` or provider list moves
  nothing. The address ends in exactly one `/v1`, however it was written. The
  key is written as OpenCode's
  reference `{env:TRINITY_MODEL_SOURCE_API_KEY}`, never its value; every other
  `{env:` in either layer stays escaped (`opencode_authority.env_reference`), so
  a layer must not be parsed and written again after `top_layer_content`: the
  reference would be escaped too, and sent as the key.
  Each level declares its window, output limit and image input, since the model
  catalog is off. A missing or unusable value refuses the turn (400) by name.
- **The level is the model.** The platform sends the bare level; the agent
  server adds the provider (`managed_turn_model`). A `provider/model` id, or a
  level the container does not list, is refused. An unmanaged agent keeps the
  `provider/model` rule. The provider lists only the agent's own level, its
  small one and the turn's, so a workspace agent that names a dearer level does
  not start.
- **One payer.** On such a container every payer key (`ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `OPENROUTER_API_KEY`), every
  `OPENCODE_PROVIDER_*` and Ollama name, and the source's own names are refused
  from `.env` and removed from every spawn, and the source's names are then put
  back from the baseline (`execution_env.is_source_fenced_key`). The owner is
  told which `.env` names were ignored. A marker this image cannot read keeps
  the fence and refuses every turn.
- **Its refusals.** An `error` event whose sentence ends in a code listed in
  `TRINITY_MODEL_SOURCE_CODES` is a 400 `model_source_refused` with the status,
  code and sentence, before the rate-limit and auth reading. An unlisted code
  reads as before.
- **Its key in output.** Removed from every event before it is stored or
  published, a field's name included, and from what a failed turn says.
- **Its image says so.** The base image carries the label
  `trinity.opencode-model-source`, the capability a provider reads before it
  puts an agent on the source: an image without it refuses every managed turn.
- **Tools.** The source denies none here: OpenCode's web tools run in the
  container. The owner's own guardrails apply as on any agent.

An agent on no source is unchanged, byte for byte: `test_ent1350_agent_unmanaged.py`
compares spawn env, argv, per-turn file, top layer and failure answers with a
golden captured before the change. The rest: `test_ent1350_agent_*.py`, and
`test_ent1350_opencode_real_binary.py` against the pinned binary.

## Controls delivered through env (review blockers B1, B2)

- **B1 — workspace config cannot re-enable share or edit/bash.** The per-turn
  global config is OpenCode's **lowest**-precedence layer: a workspace
  `opencode.json` or `.opencode/opencode.json` merges over it. So the controls
  are also delivered through env, which OpenCode applies after every file:
  `OPENCODE_DISABLE_SHARE=1` on every spawn, in read-only mode
  `OPENCODE_PERMISSION={"edit":"deny","bash":"deny"}` (popped otherwise), and the
  top layer below.
- **Turn authority (trinity-enterprise#1385, `opencode_authority.py`).** Every
  turn hands OpenCode `OPENCODE_CONFIG_CONTENT`, the layer that merges after
  every config file: sharing off, the providers the turn may load with their
  drivers and endpoints, the built-in model catalog
  (`OPENCODE_MODELS_PATH=/dev/null`, no catalog fetch), the running command's
  platform template, and a fresh `trinity-<random>` primary agent that carries
  the turn's denies (guardrail `disallowed_tools` and read-only), so a workspace
  agent or `permission` block cannot re-open a denied tool. A run that carries
  an allow list (trinity-enterprise#1396) also gets `"**": "deny"` after the
  guard's `"*"` gate and an `allow` per listed tool's OpenCode id ahead of
  those denies (`tool_allowlist.opencode_allow_ids`); the plugin lifts only the
  gate. `--agent` names that
  agent; if OpenCode falls back to another agent, the turn is stopped as soon as
  OpenCode reports the fallback. Before the spawn, `check_sources` refuses the
  turn, naming the file and the fix, when an agent-writable source holds what no
  later layer can take back (a workspace setting outside the kept set, a plugin
  or custom tool, an MCP server named `trinity`, front matter that is not YAML
  or JSON, a signed-in account, a resumed session that stores allow rules, and, on every turn, what OpenCode
  would run or read with no tool call and so no hook: a command's shell line,
  a file it names with `@` (from the worktree: the git repository's top
  folder, or `/` outside one; a folder is only listed and runs), a colon in its name, a workspace `instructions`
  entry other than `AGENTS.md` / `CLAUDE.md` / `CONTEXT.md`, a `{file:…}`
  substitution). The top layer also pins the shell program (`TURN_SHELL`,
  `/bin/bash`), so neither a workspace `shell` nor `$SHELL` picks the program
  a checked command runs in. It reads the workspace, OpenCode's auth and database, never the
  per-turn config folder, so the guard's own `plugin:` entry there is not a
  refusal. No turn takes OpenCode snapshots (trinity-enterprise#1387: a
  snapshot hashed and copied every untracked workspace file before the first
  model call, so the silent window before a turn's first output grew with the
  workspace), and none asks OpenCode for a session title: the top layer
  disables OpenCode's `title` agent, whose call ran on a model the owner did
  not choose and was missing from the turn's reported cost (FR-8e). On a turn
  that denies a tool, OpenCode installs no package from git, and while the shell is denied its git calls get
  no transport; its file search runs the image's `/usr/bin/rg`. The guard's
  `"*": "deny"` on the same agent (below) is not one of those denies: it is
  lifted on every turn whose guard loads. The programs OpenCode starts on its own are held only as far as
  they were checked (`PROGRAM_STARTS`, read by hand from the pinned source and
  not known to be complete). Refusals and kept settings are listed in
  `docs/user-docs/agents/agent-runtimes.md`.
- **The guardrail hooks run through the guard bridge (trinity-enterprise#1382).**
  The per-turn config's only `plugin:` entry is the root-owned
  `/opt/trinity/opencode-guard/index.js` (a `plugin:` in the shared
  `opencode.json` does not reach the turn, and one in a workspace config refuses
  it). Its `tool.execute.before`/`after`
  hooks and its messages transform pipe each call to
  `/opt/trinity/hooks/opencode-bridge.py`, which maps OpenCode's tool ids and
  argument names onto the Claude hook input and `exec`s the same root-owned
  hook Claude Code runs: `bash-guardrail.py`, `file-guardrail.py` (`edit`,
  `write`, every `apply_patch` target), `skill-gate.py` (`skill`) and
  `output-scanner.py` (after a call, and on a failed call's error text). A tool
  id the bridge has no row for is refused by name. Flow:
  [agent-guardrails.md](agent-guardrails.md#opencode-guard-bridge-trinity-enterprise1382).
  With any plugin configured, OpenCode installs `@opencode-ai/plugin` into the
  config directory unless it is declared and locked there, so the image's
  root-owned provider seed (`/opt/trinity/opencode`) carries it at the binary's
  version, and each turn's config folder is copied from that seed, so a turn on
  this image fetches nothing for it. An agent on an older image runs no bridge
  until it is recreated on this one.
- **No guard, no tools (liveness).** The turn agent's first rule is
  `"*": "deny"` (`top_layer`'s `gate`, ahead of the turn's own denies), so a turn
  starts with no tool offered. OpenCode 1.18.32 builds an agent's rules as its
  defaults, then the config `permission` (the workspace's, with `tools` turned
  into rules ahead of it), then the agent's own, and a tool is offered only when
  the last rule that matches it is not a `*` deny
  (`packages/opencode/src/agent/agent.ts`, `config/config.ts`,
  `permission/index.ts`); so no workspace `permission` or `tools` allow gets
  past the gate, which a config-level `"*"` did not hold (a workspace
  `{"*": "allow", "bash": "allow"}` re-opened bash; measured). Only the
  plugin's `config` hook lifts it: it reads the agent's name from
  `TRINITY_TURN_AGENT` (set after `.env` is read, like the nonce), requires a
  `trinity-` name whose agent carries the gate, needs every bridge file
  root-owned and unwritable, and then deletes that one rule from that agent.
  OpenCode runs plugin `config` hooks before anything reads the agents
  (`project/bootstrap.ts`), and the change reaches the turn (measured). The
  plugin touches no config `permission`, so an owner's own `"*": "deny"` in a
  workspace config still holds, and the read-only and guardrail denies stay.
  A plugin that does not find the agent or its gate lifts nothing and writes
  `turn_agent_missing`. A broken
  bridge refuses the turn before the spawn; after the child exits, a turn whose
  plugin did not write this attempt's `loaded` marker
  (`$XDG_CONFIG_HOME/trinity-guard-loaded`, matched against a fresh
  `TRINITY_GUARD_NONCE` set after `.env` is read) ends with a 500 whose
  `metadata.error_code` is `guardrails_not_loaded`, one `opencode_guard` event
  and `/health` `not_loaded`, once the turn started (a `step_start`) or
  OpenCode exited 0. A non-zero exit before the first step made no model
  request, so no tool was offered: it is classified as OpenCode's own failure,
  with its stderr in the detail and the log (a broken config file is one),
  and `/health` keeps what the last turn showed. A 500 is redelivered
  by no push, callback or pull path; the code rides in `metadata` because the
  pull boundary rejects an `error_code` outside its taxonomy. A started turn
  that the timeout or the turn limit ends keeps its 504 or 422, and a missing
  marker is still recorded: the same event and `/health` `not_loaded`.
- **A visitor's turn is refused (trinity-enterprise#1382).** The bridge runs
  the guardrail hooks but not `turn-tier-guard.py` (exempt on OpenCode), so
  nothing holds a turn's file tools to one person's paths. Both entry points
  (`execute`, `execute_headless`) call
  `turn_scope.require_owner_tier(RUNTIME_LABEL, execution_id, refuse_visitors=True)`
  before anything else: a share turn of kind `visitor` is refused with 403
  `turn_refused`, `reason: visitor_cannot_run_on_runtime`
  (`turn_scope.REFUSED_VISITOR_NOT_FENCED`), whatever the platform's `shell`
  answer (the agent's `visitor_shell` switch) says. The sentence keeps the
  phrase `public_chat_service._TURN_REFUSED_MARKERS` recognises, so a
  public-link visitor reads the usual *This agent isn't taking conversations
  from public links right now*. A shared person's turn, a seated person held
  back and a schedule run keep their own refusals; Gemini CLI and Codex do not
  pass the flag, so their visitors still follow the switch.
- **A skill OpenCode will refuse is named before it runs (trinity-enterprise#1382).**
  `opencode_authority.command_holds_shell_line(template, arguments)` is the one
  rule (over `holds_shell_line`, OpenCode's own pattern): `check_sources`
  refuses a run whose command text, arguments or built text hold a shell line,
  and `opencode_runtime.shell_line_commands()` lists the commands that rule
  refuses with empty arguments (so `!$ARGUMENTS` or `!$1` before a backtick,
  which closes into a shell line when empty, is listed), over the same
  `load_workspace_commands` map (a skill winning a
  name clash with a `.claude/commands` file). On OpenCode only,
  `routers/skills.py::_mark_run_refusals` sets `run_refusal: "shell_line"` on
  each listed skill whose folder is in that list (the Skills tab's card badge
  and stated total, [skills-tab.md](skills-tab.md)), and `/health` carries
  `shell_line_commands` (`opencode_runtime.shell_line_count()`: a count,
  `null` when it cannot be counted or past `SHELL_LINE_COUNT_MAX_FILES` /
  `SHELL_LINE_COUNT_MAX_BYTES`, read again only when a file's size, change time
  or inode changed; names stay off the unauthenticated endpoint). Run stays offered; the refusal at run
  time is the authority and also catches a shell line the arguments bring
  (arguments that fill such a placeholder leave none, and that run goes ahead).
- **B2 — the prompt never travels in argv.** The message is written to stdin and
  stdin closed (the #3838 class on dev); `--` is kept, so a >128 KiB message no
  longer makes `Popen` raise `E2BIG`. A failed handoff (`BrokenPipeError`, child
  died at startup) ends the child and unregisters it.

## Read-only signal and MCP-named denies (trinity-enterprise#1382)

- **Read-only is decided by the root-owned file.** `_is_read_only()` reads
  `/opt/trinity/read-only-config.json` (root-owned, 0444, written by the backend,
  trinity-enterprise#787) while it exists, and the agent-owned
  `~/.trinity/read-only-config.json` only while it is missing: the order
  `read-only-guard.py` and Codex use. Before, OpenCode read the home copy alone,
  so the decision rested on a file the agent owns (rewriting it took another
  route, since read-only already denies `edit`, `write` and `bash`). No file anywhere is a
  writable agent, silently; a corrupt file fails open and is logged (parity with
  the hook). The same function feeds the per-turn `permission` denies and
  `OPENCODE_PERMISSION`.
- **A denied MCP tool, written the Claude way, is denied here too.**
  `map_disallowed_to_opencode` (`_runtime_config.py`) turns `mcp__<server>__<tool>`
  into OpenCode's `<server>_<tool>` and `mcp__<server>` or `mcp__<server>__*`
  into `<server>_*`, each half with every character outside `[a-zA-Z0-9_-]`
  turned into `_` (OpenCode's own rule, `packages/opencode/src/mcp/catalog.ts`
  at v1.18.32). A name with `__` inside the server or tool name is ambiguous, so
  every split is denied. A name with no OpenCode spelling (an empty half, a `*`
  inside a name) stays in the logged unmapped list. Measured on 1.18.32 with a
  stub model and two local MCP servers: the mapped id takes the tool, or every
  tool of the server, out of the request, and a forced call to it comes back as
  "unavailable tool". `<server>_*` also matches a server whose own name starts
  with `<server>_`, which only ever removes more. So the Tool access profiles'
  Trinity send tools (`trinity_send_message`, …) leave an OpenCode turn's tool
  list, as they leave Claude's; the backend routes still refuse them on every
  runtime. Delivery is still the per-turn config only (trinity-enterprise#1385).
- Tests: `tests/unit/test_ent1382_opencode_read_only_signal.py` (patches both
  path constants), `tests/unit/test_ent1382_opencode_mcp_denies.py`.

## Error → HTTP mapping

| Condition | HTTP |
|---|---|
| CLI missing in the container | 503 |
| `-m` not `provider/model`, or a provider config / missing key (`OpenCodeProviderConfigError`, `OpenCodeProviderCredentialError`) | 400, named |
| An agent-writable source the turn cannot keep in check, or a skill too long for the env (`OpenCodeConfigAuthorityError`) | 400, named |
| A managed model source refused the call with a listed code | 400 `model_source_refused` |
| OpenCode ran another agent than the turn agent | 500, named |
| Provider auth failure | 503 |
| Model refused by the provider | 400 |
| Rate limit | 429 |
| The turn needs more model calls than `max_turns` (the step on the limit asks for another, or a step beyond it starts; the process group ends at once, before that call) | 422 `Task exceeded turn limit:` |
| Timeout, or a silent turn after `OPENCODE_STALL_RETRIES` relaunches | 504 |
| Pipe dropped | 502 |
| Empty response (`reasoning_only`, `empty_response`), generic | 500 |

## Core tools and the finder (trinity-enterprise#1859)

- **Why.** Every Trinity MCP tool was in every OpenCode request: on a first turn
  measured with OpenCode 1.18.32, 171 tool definitions were 268,307 of 329,504
  request characters (81%, about 97k of about 120k input tokens). The Trinity
  MCP server now shows an OpenCode agent's own key a core set in full plus a
  finder, and every other key exactly what it saw before.
- **Who.** The key check (`POST /api/mcp/validate`, `routers/mcp_keys.py`) adds
  `tool_list: "core"` and `denied_tools` for a key of scope `agent` whose agent
  runs OpenCode (the `trinity.agent-runtime` label, cached 60 s) while the ops
  switch `opencode_core_tool_list` is on (default; Settings → Access, beside the
  SSH toggle). `services/mcp_tool_list.py`. The answer is kept per agent for
  5 seconds and read in a worker thread (synchronous DB and Docker reads), so a
  tool denied, or the switch turned off, applies from the first request after
  at most 5 seconds. Claude Code, Codex and Gemini agents,
  people's keys, connector, portal and ops keys and outside clients get no mark.
  Any error answers no mark: the full list, where each tool is called by its own
  name and every name-based control applies as before.
- **The core set** (`CORE_TOOLS`, `src/mcp-server/src/tool-finder.ts`, 25 tools):
  every tool the platform prompt names, which is what agents are told to use
  (delegation, results, asks, reports, reminders, canvas, memory, files,
  credential asks, voice reply, events, git pull, metric definitions).
  Texts written outside the platform prompt (project wake messages, turn
  lines, task starts, tool descriptions) name other tools, so the OpenCode
  prompt carries one more sentence while the switch is on: a Trinity tool named
  to the agent that is not in its list still exists, run it with
  `trinity_call_tool` or look it up with `trinity_find_tools`
  (`OPENCODE_CORE_LIST_SENTENCE`; left out when the switch is off or cannot be
  read). `tests/unit/test_ent1859_core_tools.py` scans every string literal with
  whitespace in the backend, the private modules when checked out, the agent
  server, the scheduler and the MCP server's source, and fails when a tool
  named there is outside the core set while the sentence is missing, or when an
  `mcp__trinity__` name is no registered tool.
- **The finder.** `find_tools` answers a `query` with at most 15 names and
  one-line descriptions, and `describe` with full definitions (JSON Schema of
  the input); its description carries an index of tool groups (about 1,000
  characters). `call_tool` runs any tool by name with `arguments`, because
  OpenCode cannot be given a new tool in the middle of a turn. Both are shown
  only to a marked key.
- **Same checks as a direct call.** `call_tool` runs the target's own
  registered `execute` (the copy `server.ts` built with its permission-edge gate
  and audit wrapper, so the audit row names the real tool), after asking the
  target's own `canAccess` for this session (tools hidden from agent keys,
  person-only tools) and validating `arguments` with the target's own schema.
  Backend refusals (reach and grants, standing work, a shared person's or
  visitor's turn, gated skills, send tools) apply because the same backend
  route is called. A tool the finder would refuse is never listed or described.
- **Denied tools by name.** OpenCode's permissions match `trinity_<tool>`, so
  they cannot see the tool a `trinity_call_tool` call names. The MCP server
  refuses a tool named on either list, and every tool for `*` (the whole server
  denied): the backend's `denied_tools` (the stored guardrails with the model
  source's denied tools, `model_source_provider.container_guardrails`, the build
  the container's `AGENT_GUARDRAILS` comes from), and the
  `X-Trinity-Denied-Tools` header the agent server puts on the Trinity MCP entry
  of every turn's config (`opencode_mcp.apply_trinity_denied_header`, from the
  turn's own deny list). A marked key with no list from the backend is refused
  every tool. A workspace OpenCode config that declares a server named `trinity`
  refuses the turn (`check_sources`), and the backend's list applies whatever
  the header says. A refusal writes an audit row
  under the real tool's name with `denied: true`.
- **Records.** The agent server records a `trinity_call_tool` call as
  `trinity_<tool>` with its `arguments` as the input
  (`opencode_runtime._through_call_tool`), so the execution log, activity and
  tool summaries name the real tool. Only an exact registered name
  (`[A-Za-z0-9_-]+`, in the vendored `agent_server/services/trinity_tool_names.py`,
  which `src/mcp-server/src/tool-names-parity.test.ts` holds to the MCP
  server's registered tools) is used; anything else, and the `chat_with_<agent>`
  tools registered at run time, is recorded as the `trinity_call_tool` call it
  was.
- **The switch turned off mid-session.** FastMCP re-runs the key check on
  every request and re-filters the session's tools: the next request (within
  the 5-second cache) shows the full list and the finder is gone. OpenCode keeps
  the list it read at the start of the turn, so for the rest of that turn the
  core tools work and a finder call answers that the tool does not exist; the
  next turn reads the full list.
- **Measured** (OpenCode 1.18.32, stub model, the MCP server against a stub
  backend; tokens estimated from characters at the ratio of the measured 119.5k
  first call): full list 329,504 characters (about 119.6k tokens); core list
  136,965 characters (about 46.6k to 49.7k tokens). Tools 268,307 → 75,768
  characters (171 → 27).
- **First-call cache.** OpenCode marks the end of its single system block and
  the last message for caching, and no tool. Tools render first, so the
  definitions, identical across turns and agents, are cached only as part of
  the prefix up to the system block, which holds the per-turn Execution ID and
  date. Every session's first call therefore reads nothing from the cache; later
  calls of the same session read the prefix. A cache mark after the last tool
  (in OpenCode or in the model source) would let every first call read the tool
  definitions.
- Tests: `src/mcp-server/src/tool-finder.test.ts` (real transport: who is shown
  what, each refusal, audit rows, a non-agent key marked core, the switch off
  mid-session), `src/mcp-server/src/tool-names-parity.test.ts`, `tests/unit/test_ent1859_core_tools.py`,
  `src/frontend/tests/unit/openCodeCoreToolListSetting.spec.js`.

## Key files

| File | Role |
|---|---|
| `docker/base-image/agent_server/services/opencode_runtime.py` | The runtime: per-turn config, spawn, parse, errors |
| `docker/base-image/agent_server/services/opencode_authority.py` | The top layer (`OPENCODE_CONFIG_CONTENT`), `check_sources`, `PROGRAM_STARTS` |
| `docker/base-image/agent_server/services/opencode_provider.py` | Env → `provider:` blocks, OpenRouter key check, images |
| `docker/base-image/agent_server/services/opencode_mcp.py` | `.mcp.json` → `mcp:` translation, the denied-tools header |
| `src/mcp-server/src/tool-finder.ts` | The core set, `find_tools`, `call_tool` |
| `src/backend/services/mcp_tool_list.py` | Which key is shown the core list, and its denied tools |
| `docker/base-image/agent_server/services/_runtime_config.py` | Images defaults, disallowed-tool mapping |
| `docker/base-image/startup.sh` | `AGENTS.md`, provider tree, OpenCode env switches |
| `src/backend/services/settings_service.py` | `openrouter_api_key`, `opencode_default_provider_base_url`, `platform_default_model_opencode` |
| `src/backend/routers/settings/provider_keys.py` | `GET /api/settings/opencode-provider`, `PUT/DELETE /api/settings/api-keys/openrouter`, `PUT /api/settings/opencode-provider/base-url` |
| `src/backend/services/task_execution_service.py` | `_default_model_for()` |
| `src/backend/services/agent_service/helpers.py` | `validate_runtime_model` |

## Tests

- `tests/unit/test_lilu257_opencode_runtime.py` — parse, errors, stdin delivery, env-delivered controls
- `tests/unit/test_lilu257_opencode_provider.py` — provider grammar, OpenRouter refusal
- `tests/unit/test_ent1385_opencode_authority.py` — top layer, refusals, deny-turn settings, the program-start inventory
- `tests/unit/test_ent1914_provider_account.py`, `test_ent1914_owner_provider_account.py` — a built-in provider's account: held per turn, refused by name, the owner's setting; `test_ent1914_opencode_real_binary.py` — where a real turn on each provider goes, and the catalog's address names
- `tests/unit/test_ent1384_opencode_turn_scope.py` — a shared person's and a visitor's turn refused before the spawn, the visitor whatever `visitor_shell` says
- `tests/unit/test_ent1382_opencode_shell_line_warning.py` — the early warning names exactly what a run refuses (one rule), listing and `/health` on OpenCode only
- `tests/unit/test_ent1387_opencode_real_binary.py` — the pinned binary itself: a chat, a headless and a playbook turn with their reported tokens and cost, a model that never answers or stops half way (504 inside the budget), no snapshot store anywhere (with a control that finds one when snapshots are on), no session-title call; skipped without the binary, failed instead with `TRINITY_REQUIRE_OPENCODE_BIN=1`
- `tests/unit/test_lilu257_opencode_mcp_prompt.py` — MCP translation, platform prompt
- `tests/unit/test_lilu257_opencode_backend_registration.py`, `test_lilu257_runtime_seam_hygiene.py`
- `tests/unit/test_lilu659_opencode_part_and_images.py` — images capability
- `tests/unit/test_lilu652_opencode_platform_default.py` — `_default_model_for` and the settings resolution
- `tests/unit/test_runtime_capabilities_matrix.py`, `test_2796_dispatch_model_validation.py`

## Choosing OpenCode for a new agent (trinity-enterprise#1383)

A template's `runtime:` block is no longer the only way in. `services/runtime_catalog.py` answers, for every create path, which runtime a create gets and whether this instance can run it.

| Step | Where | What happens |
|------|-------|--------------|
| Request | `POST /api/agents` (`AgentConfig.runtime`, `runtime_model`), MCP `create_agent`, a system manifest member's `runtime` / `runtime_model` | The field is unset unless the caller chose |
| Template | `crud._apply_template_runtime` | A declared `runtime.type` overrides the request and marks the config as template-declared |
| Default | `crud._check_runtime` → `runtime_catalog.get_default_runtime()` | Still unset → the admin's `default_agent_runtime`, else `claude-code` |
| Readiness | `runtime_catalog.require_ready` | OpenCode not declared by the template, and no platform key for the model's provider → `400 runtime_not_configured`, before anything is reserved |

The catalog is read by `GET /api/agents/runtimes` (MCP `list_runtimes`) and by `GET /api/settings/opencode-provider` (`ready`, `reason`, `fix`, `effective_model`). The admin routes are `PUT /api/settings/agent-defaults/runtime`, `PUT /api/settings/opencode-provider/default-model` and `POST /api/settings/api-keys/openrouter/test`. `OPENCODE_IMAGE_DEFAULT_MODEL` copies the image's `DEFAULT_OPENCODE_MODEL`; a test holds the two equal.

The list agrees with the create on an instance whose managed model source would pay (trinity-enterprise#1350): `list_runtimes` asks `model_source_provider.would_manage` once, about a create naming only OpenCode, and the row reads available with no reason, no fix and no `model`. The dialog, the Settings default, the provider panel, the first-run step and MCP `list_runtimes` all read that row. `tests/unit/test_ent1350_true_screens.py`.

Frontend: `stores/runtimes.js` is the one reader of both routes. `components/settings/OpenCodeProviderPanel.vue` (Settings → Integrations) checks a key before it saves it and never shows a saved key back. `components/settings/DefaultRuntimePanel.vue` (Settings → Agents) sets the instance default. `CreateAgentModal.vue` offers the runtimes, names what the chosen one needs, and sends `runtime` only when the person picked one; the server's `runtime_not_configured` refusal is shown in the dialog.

### From first-run setup (trinity-enterprise#1388)

`onboarding/steps/OtherModelSource.vue` → `stores/runtimes.js::connectModelSource` → `PUT /api/settings/model-source` → `services/model_source_service.py`. The service checks the source (OpenRouter: the key endpoint, then the public model list; local: `GET {root}/v1/models`, no redirects, bounded read), then writes the key or address, the default model, and last the default runtime (`opencode`, only without Claude). `runtime_catalog.model_source()` is what the `model_source` feature flag and the step's "done" read.

## Out of scope / open

- The base image with the pinned binary is not yet built and published; agents need a base-image rebuild + recreate.
- The guardrail hooks run on OpenCode (above), and the agent's own OpenCode settings can no longer offer a tool past the guard's gate or re-allow a read-only or denied tool. What OpenCode runs or reads with no tool call is refused on every turn (a command's shell line, its `@` files, a colon-named command, workspace `instructions` and `{file:…}`; a `task` prompt's `@` file by the bridge) and the shell program is pinned; each is measured on 1.18.32 with the check off and as shipped (`tests/unit/test_ent1382_opencode_unhooked_paths.py`). `/health` `guardrail_controls` reports the bridge-carried controls as `hook` (read-only and denied tools as `config`). Stated limits: a workspace MCP server starts its own program, and the agent's `.env` sets where traces are exported. Not changed: the default instruction files and skill files are read as written, symbolic links included. A schedule's or skill's allowed tools read `config`: the turn's own agent denies every tool outside the list. The chat-path turn cap reads `not_enforced`.
- CI does not install the binary yet, so the real-binary tests are skipped there (abilityai/trinity-enterprise#1387).
