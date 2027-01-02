# Agent Runtimes

Trinity is model-agnostic: each agent runs on a pluggable runtime — the CLI harness that executes the agent inside its container. Trinity supports four runtimes: Claude Code (the default), Gemini CLI, OpenAI Codex, and OpenCode.

## Concepts

**Runtime** -- The execution engine inside the agent container. Each runtime is a different coding-agent CLI with its own auth model, system-prompt file, and capabilities. A template picks one; if none is declared, the agent uses Claude Code.

**Harness** -- Another name for the runtime. The harness reads the agent's system prompt, calls tools and MCP servers, and produces responses, which Trinity treats identically regardless of which runtime ran them.

## How It Works

A template selects the runtime in `template.yaml`:

```yaml
runtime:
  type: codex          # claude-code (default) | gemini-cli | codex | opencode
  model: gpt-5.6-sol   # optional model override
```

You can also pick the runtime when you create an agent: the **Runtime** field in the New agent dialog lists each runtime and says what it needs. The same choice is available as `runtime` and `runtime_model` on `POST /api/agents`, on the MCP `create_agent` tool, and on a system manifest member. An admin sets the runtime new agents get when nothing names one under **Settings → Agents → Default runtime for new agents**, and sets the OpenCode provider (OpenRouter key, default model, Ollama address) under **Settings → Integrations → OpenCode provider**. A saved key is never shown again. The order is: the template's own block, then the request, then the instance default, then Claude Code. `GET /api/agents/runtimes` (MCP `list_runtimes`) lists each runtime, what it needs, and whether this instance has it.

An OpenCode agent chosen this way is refused when the instance has no key for the provider of the model it would run; the answer names what is missing and where an admin adds it. It is never created on Claude Code instead. A template that declares OpenCode itself is created as before, since it carries its own credentials.

This applies to a template from GitHub (`github:owner/repo`) and to a bundled one alike. An unknown runtime is refused with a 400. The runtime is fixed when the agent is created. To change it, recreate the agent from a template that declares a different runtime — there is no post-creation switch.

On the Agent Detail page, a runtime badge shows which runtime the agent is using. Chat works on every runtime, and each continues its **own** chat session from turn to turn. Claude Code and OpenCode resume a session in the [Workspace](../sharing-and-access/workspace.md): a Codex agent's Workspace turns replay the visible history as text instead, and Gemini's headless turns never resume (see Limitations).

### Runtime Comparison

| | Claude Code (default) | Gemini CLI | OpenAI Codex | OpenCode |
|---|---|---|---|---|
| Auth model | Claude subscription / OAuth, or platform API key | The platform Gemini key (Settings, or `GEMINI_API_KEY` / `GOOGLE_API_KEY` on the backend) | `OPENAI_API_KEY` in `.env` (or a ChatGPT-plan login; Codex skips Claude-subscription auto-assign) | The key of the model's provider: `OPENROUTER_API_KEY` or `OPENCODE_PROVIDER_<ID>_*` in `.env`, or the platform OpenRouter key (no Claude-subscription auto-assign) |
| System-prompt file | `CLAUDE.md` | `CLAUDE.md` | `AGENTS.md` | `AGENTS.md` |
| Chat continuity (own session) | Yes | Yes | Yes | Yes |
| Workspace session resume | Yes | No (headless turns never resume) | No (history replayed as text) | Yes |
| MCP support | Yes | Yes | Yes | Yes (tools named `trinity_<tool>`) |
| Cost reporting | Reported by the CLI | Estimated from tokens | Estimated from tokens | Reported by the CLI |
| Template and platform [plugins](#plugins-on-opencode) | Yes | No | No | Skills only, picked by the model |
| CLI version | Pinned in the base image | Pinned in the base image | Pinned in the base image | Pinned in the base image |

Safety controls are not the same on every runtime. Platform controls (which credentials the agent holds, which agents and platform calls its key may reach) apply to every runtime, and so does credential redaction of stored results: the backend scrubs execution output whichever CLI produced it. The in-container controls differ:

| In-container control | Claude Code | OpenAI Codex | Gemini CLI | OpenCode |
|---|---|---|---|---|
| [Guardrail](agent-guardrails.md) hooks (Bash deny-list, credential-file protection, leak scan) | Yes | No | No | Yes, the same hooks through a Trinity plugin |
| Read-only mode | Yes, through a hook | Yes, through Codex's own read-only sandbox (`--sandbox read-only`) | No | Yes, through OpenCode's own permissions (the edit and shell tools are denied) |
| Credential redaction of output | Yes, inside the container | Yes, inside the container | No; only the platform's pattern-based scrub when results are stored | Yes, inside the container |
| Turn limit | Yes | No; the execution timeout bounds the run | No; the execution timeout bounds the run | Tasks only; a chat turn is bounded by the execution timeout |
| Per-agent disallowed tools | Yes | No | No | Yes, for tool names OpenCode has an equivalent for; any other name is logged and not enforced |

See [How Trinity Keeps Agents in Bounds](../guides/keeping-agents-in-bounds.md#coverage-by-runtime) for where the boundary sits.

### Endpoints and proxies

Every runtime talks to its provider's own API. The endpoint, proxy and TLS trust come from the platform or the container, never from the agent's files:

- The agent's `.env` cannot set proxy or TLS-trust variables on any runtime, or the endpoint variables its own runtime reads. The agent log names each ignored variable.
- Claude Code's endpoint and proxy variables are pinned in its managed settings, so a `settings.json` `env` block cannot change them.
- Every Codex turn runs with the built-in `openai` provider and its default URLs, whatever `config.toml` says, and Trinity removes proxy, TLS and other protected lines from Codex's own `.env` before each turn.
- A Gemini turn starts with those variables already set, so the `.env` the Gemini CLI loads itself cannot set them.

A proxy or CA configured on the container (for example by Docker's proxy settings) still applies to every runtime. Behind such a proxy, list the platform's internal hosts (`mcp-server`, `backend`, `localhost`) in the container's `NO_PROXY`, or Trinity MCP calls go through the proxy too. Using a self-hosted model or an alternative endpoint is not supported.

Claude Code's usage telemetry, error reporting and update and feedback checks are off. Trinity sets `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY` and `DISABLE_ERROR_REPORTING` to `1` in Claude Code's managed settings in the agent image, so Claude Code sends no usage events or error reports to Anthropic or its third-party log intake, and makes no update, release-notes or feedback checks. An agent's `settings.json` `env` block and its `.env` cannot turn them back on; like the endpoint pins above, this protects against the agent's own files, not against an agent that uses its passwordless `sudo`. Two side effects: features that Claude Code's documentation lists as depending on its feature-flag fetch are unavailable (for example Remote Control, and claude.ai skills and plugins synced to the CLI), and Claude Code no longer updates plugins in the background, so a plugin from the official marketplace stays at its installed version until it is reinstalled. Trinity's own plugin is installed by the platform and is not affected. Still on: the model API calls, Claude Code's own settings and policy-limit reads, the WebFetch domain check, the official marketplace auto-install, and the OpenTelemetry metrics Trinity's own cost and token reporting reads, which go to your Trinity's collector, not to Anthropic. An existing agent picks this up when its container is recreated on the new base image: restart it (a stop and start, not just a start) after upgrading. A new ephemeral agent is created on the current image anyway, and a running system agent is recreated the next time it is stopped and started.

### Codex authentication

A Codex agent authenticates in one of two ways, and Trinity handles the file the CLI reads its credential from:

- **API key** — inject `OPENAI_API_KEY` (or `CODEX_API_KEY`) as a credential. Trinity logs the CLI in with that key before the agent's first turn, so an API-key Codex agent works out of the box. If you rotate the key in `.env`, the next turn re-logs in with the new one.
- **ChatGPT plan** — log in yourself from a shell in the agent ([SSH](agent-terminal.md): off by default, and only an admin can get the key). Device-code login must first be enabled in your ChatGPT security settings, or by a workspace admin in the workspace's permissions. Trinity never overwrites a plan login with an API key.

  ```bash
  codex login --device-auth
  ```

Codex keeps its login and MCP configuration in `~/.tmp/codex/`, and the agent's turns read them from there. An SSH or terminal session in a Codex agent has `CODEX_HOME` set to that folder. If `echo $CODEX_HOME` prints nothing there, the agent's SSH server was started before you upgraded Trinity: restart the agent, or put `CODEX_HOME=~/.tmp/codex` in front of the command. With `docker exec` from the host, always put it in front. A `CODEX_HOME` in the agent's `.env` does not reach these sessions, so do not set it there. The session and the agent share that folder: `codex login`, `codex logout` and `codex mcp add` in a session change what the agent's next turns use. The Files tab cannot edit or delete the files in that folder, nor the `.tmp` folder that holds it; to change the login, log in again.

A Codex agent does not use login files in `~/.codex/`: `auth.json` (the Codex login) and `.credentials.json` (the sign-ins of MCP servers, from `codex mcp login`). Trinity's managed rules in the repository's top-level `.gitignore` cover both, and only the agent's owner or an admin can open them. `codex mcp login` takes the same `CODEX_HOME` as the login above.

### Gemini authentication

A Gemini agent uses the platform's Gemini key. Trinity reads the key saved in **Settings** first, then `GEMINI_API_KEY` or `GOOGLE_API_KEY` on the backend, and passes it to the container as `GEMINI_API_KEY` when the container is created. Settings accepts Google AI Studio keys that start with `AIza` or `AQ.` — see [Platform Keys](../credentials/platform-keys.md). With no key configured, the agent is still created, but its turns fail with "GEMINI_API_KEY not configured".

### Gemini CLI turns

Trinity pins `gemini-cli` in the base image, and the image build checks that the pinned CLI accepts every argument Trinity passes. A new CLI release that drops a flag therefore fails the image build instead of every turn. Gemini CLI has no system-prompt flag, so Trinity puts the platform instructions in front of each turn's input. The execution log still shows only your message as the user turn.

Gemini CLI sends Google usage statistics by default. Trinity turns them off: it writes `privacy.usageStatisticsEnabled: false` to the agent's `~/.gemini/settings.json` at startup and again before every turn, keeping the rest of the file. An agent's own setting cannot turn them back on. The settings file holds the agent's Trinity MCP key, so it is never committed by Git sync, like `.mcp.json`.

Trinity also turns off the Gemini CLI's own session cleanup, the same way (`general.sessionRetention.enabled: false`). That cleanup deleted a conversation that had been continued once as soon as a turn of another conversation started, so people lost their conversations on an agent several people use. Trinity removes old conversations itself instead, about every 6 hours, on Gemini CLI and Codex agents that run the current base image:

- A conversation somebody can still continue is never removed: the agent's own, each person's, the ones in the Workspace and in rooms, and on Codex those of the runs in the execution history.
- Any other stored conversation, a finished task for example, goes with its saved tool outputs once nobody has used it for 24 hours. That includes one you started yourself with `gemini` in the terminal of a Gemini CLI agent.
- On Codex, a paid client that returns with a conversation older than the execution history gets an error and has to start a new one. Codex also keeps the title and first message of a removed conversation in its own index.
- Only the files of the agent's own runtime are removed. Files left from before a runtime switch stay.
- OpenCode agents are not covered; OpenCode starts with an empty store each time the agent starts.

Git sync leaves conversations out of the agent's repository. An agent that existed before these rules gets them at its next start or its next **Push**. If the repository already holds some, that start (on an auto-syncing agent) or **Push** stops tracking them; on an older base image they stay in the repository, but new turns are not added. Do not delete them from the repository by hand while the agent is on that older image: the next sync can delete the agent's own copies too. Update the base image first, then stop and start the agent. Copies pushed earlier stay in the repository's history. The managed `.gitignore` rules cover what the runtimes store in the agent's home: `.gemini/tmp/` and `.gemini/history/` for Gemini CLI, `.codex/sessions/` and `.codex/history.jsonl` for Codex, `.claude/projects/` and `.claude/history.jsonl` for Claude Code. The Gemini CLI keeps its private project memory under `.gemini/tmp/`, so that memory no longer syncs either; it stays in the agent's home. `GEMINI.md`, `.gemini/commands/`, `.gemini/skills/` and other files you write still sync.

A chat turn resumes only the conversation it belongs to, never the newest session on disk, so a scheduled or headless run never leaks into the chat: the agent's own chat session for a turn that serves the owner, and for another person their own conversation (see [Chat API → Whose conversation a turn continues](../api-reference/chat-api.md#whose-conversation-a-turn-continues)). Changing the model or resetting the chat history starts the agent's own session fresh. If a saved conversation is gone, the turn retries once from a fresh one.

### How failures are reported

- **Claude Code chat:** a turn that ends with an error is recorded as **failed**, even when it produced some text first. The one exception is when the session transcript on disk proves the turn finished. The answer is then kept and marked as recovered.
- **Codex:** a failure counts as a rate limit only when the error says so ("rate limit", "quota", "too many requests") or reports an HTTP `429` status. A bare `429` inside a timestamp, port or process id is not misread as a rate limit.
- **OpenCode, when the agent starts:** each time an OpenCode agent's container starts, it runs one short test turn about a minute and a half later, with its own workspace, settings, MCP servers and guardrails (the test turn calls no tool). The test turn's model is a stand-in inside the container, so it calls no model provider and costs nothing; on an agent that runs on the models the platform provides, the test turn runs on that same model setup with the stand-in in its place. It is one sample at start: a pass does not rule out a problem that comes and goes or that appears later, and the test does not reach the agent's own model provider. When the test turn does not complete, the agent's health is **unhealthy** with one of these reasons:

  | Reason | Meaning |
  |---|---|
  | Runtime start check: a test turn produced no output | OpenCode wrote nothing for as long as a real turn on this agent may stay silent before it is given up (`OPENCODE_STALL_TIMEOUT_SEC`, 5 minutes by default). |
  | Runtime start check: a test turn did not complete | OpenCode ran and stopped with an error. The agent's log has OpenCode's own message just above the `[OpenCode] start check` line (for example, no space left for OpenCode's state). |
  | Runtime start check: every turn is refused before it starts | The agent's own OpenCode settings or provider settings refuse every turn. A turn's error names the setting to change. |

  Anyone who can see the agent sees **Unhealthy** on its Overview, and can read the reason with `GET /api/monitoring/agents/{name}` (MCP `get_agent_health`). Admins also see it on the Health tab of the Operations page (admin only) and in the health status-change alert. A health check reads it, so with [monitoring](../operations/monitoring.md) off it appears when a check runs (**Check All**, or a row's health check button, on the Health tab). The agent's own `/health` reports it as `runtime_start_check`. Fix the cause, then restart the agent: the test runs again at each start. The test does not use the agent's own model provider, so a missing or wrong provider key is not caught here; a turn on that provider names it.

### OpenCode agents

OpenCode runs models from many sources through one runtime. The model id names its source with a `provider/` prefix, so `runtime.model` on an OpenCode agent is always `provider/model`:

```yaml
runtime:
  type: opencode
  model: openrouter/anthropic/claude-sonnet-4.5   # or ollama/gemma4:12b, lmstudio/<model>, ...
```

A model without a provider prefix is refused with a 400 that says what a valid id looks like, both when the agent is created and when a turn asks for it.

**OpenRouter.** Give the agent an OpenRouter key in one of two ways:

- set `OPENROUTER_API_KEY` in the agent's `.env`, or
- have an admin save a platform key with `PUT /api/settings/api-keys/openrouter` (body `{"api_key": "..."}`; `DELETE` on the same path removes it). Trinity stores it encrypted as the `openrouter_api_key` setting and passes it to OpenCode agents only, as `OPENROUTER_API_KEY`, when the container is created or recreated. An existing OpenCode agent gets a new or changed key when it is restarted (a stop and start, not a start of a running agent). `OPENROUTER_API_KEY` in the platform's own `.env` is the fallback when no key is saved; a saved key wins.

With no key anywhere, an `openrouter/…` turn is refused before OpenCode starts. The turn fails with a 400 and this message:

```
OpenCode model 'openrouter/<model>' is on provider 'openrouter' but no key is configured: OPENROUTER_API_KEY is unset in the agent's .env, and the platform setting 'openrouter_api_key' is empty. Set one of them; the turn is refused rather than run on another provider's credentials.
```

**Ollama and other OpenAI-compatible endpoints.** A provider is declared with `OPENCODE_PROVIDER_<ID>_*` variables. `<ID>` becomes the lower-case provider id in the model prefix:

| Variable | Meaning |
|---|---|
| `OPENCODE_PROVIDER_<ID>_BASE_URL` | The endpoint, an absolute `http(s)` URL. Not taken from the agent's `.env` (see below) |
| `OPENCODE_PROVIDER_<ID>_API_KEY` | The endpoint's key, if it needs one |
| `OPENCODE_PROVIDER_<ID>_MODELS` | Extra models a turn may switch to, comma-separated (the agent's own model is always included) |
| `OPENCODE_PROVIDER_<ID>_IMAGES` | `true` or `false`: whether the provider's models accept images (see below) |

The agent can write its own `.env`, so Trinity does not take a provider's address from it: `OPENCODE_PROVIDER_<ID>_BASE_URL`, `OPENCODE_PROVIDER_<ID>_NPM` and `OPENCODE_OLLAMA_BASE_URL` in `.env` are ignored and listed with the other ignored names (see below). The key, model list and image settings above are still read from `.env`, and go only to the address Trinity set. A turn on a provider that has no address Trinity takes is refused before it starts, and the reason says that the address is not taken from `.env`, names the setting below and the provider name to enter there. OpenRouter has an address of its own, so with `OPENCODE_PROVIDER_OPENROUTER_BASE_URL` ignored an `openrouter/…` turn still runs, and goes to OpenRouter itself with the agent's OpenRouter key.

**Your own model provider.** The agent's owner, or an admin, sets the agent's own provider under the agent's **Settings → General → Your own model provider** (OpenCode agents only): a provider name, which is the part before `/` in the agent's model id (`lmstudio` for `lmstudio/qwen3`), and the endpoint's address, for example `http://your-host:1234/v1`. The same setting is `PUT /api/agents/{name}/opencode-provider` with `{"id": "lmstudio", "base_url": "..."}`; `GET` reads it and `DELETE` removes it. Only the owner or an admin can read or change it, in a signed-in session or with their own user key; the agent's own key cannot, so the agent cannot change where its own model calls go. The name is lower-case letters, digits and `_`; `anthropic`, `openai`, `openrouter`, `opencode` and `managed` are refused, because Trinity sets those providers up itself and would otherwise send its own key for them to your address. `ollama` is accepted and takes the place of the platform's Ollama address for this agent. The address is written in full, with no `${...}` placeholder, and is not contacted when you save. No key is stored with the setting: if the endpoint needs one, add `OPENCODE_PROVIDER_<NAME>_API_KEY` on the agent's Credentials pane; it is sent only to the address you set. The agent uses a saved, changed or removed provider after its next stop and start; a running agent shows that a restart is waiting. Set the agent's model to `<name>/<model>` to use it.

**A provider built into OpenCode: Azure, Amazon Bedrock, Google Vertex AI, Snowflake Cortex, Cloudflare AI Gateway, GitLab Duo.** For these, the same setting takes your account instead of an address. Under **Settings → General → Your own model provider**, pick the provider in **Kind of provider** and fill in its fields:

| Provider (the part before `/` in the model id) | Fields | API names |
|---|---|---|
| `azure`, `azure-cognitive-services` | Resource name | `resource` |
| `amazon-bedrock` | Region | `region` |
| `google-vertex`, `google-vertex-anthropic` | Project; Location (optional) | `project`, `location` |
| `snowflake-cortex` | Account | `account` |
| `cloudflare-ai-gateway` | Account ID; Gateway ID | `account`, `gateway` |
| `gitlab` | Instance address; AI gateway address (optional) | `instance_url`, `ai_gateway_url` |

Over the API it is `PUT /api/agents/{name}/opencode-provider` with `{"id": "amazon-bedrock", "settings": {"region": "eu-central-1"}}`. The provider's key stays in the agent's `.env` as before (`AZURE_API_KEY`, `AWS_BEARER_TOKEN_BEDROCK` and so on; the form names it). A turn on Azure uses the Azure key for every model, and no other provider's: `ANTHROPIC_API_KEY` is not available during that turn, to the agent's own tools either. If you switch from an address to an account, `OPENCODE_PROVIDER_<ID>_API_KEY` and `OPENCODE_PROVIDER_<ID>_MODELS` lines for that provider are ignored; you can remove them. The agent uses the values after its next stop and start.

On an OpenCode agent, the account, project, region or instance of the turn's model provider comes from this setting or the agent's container, not from the agent's files. So on a turn that uses such a provider, `AZURE_RESOURCE_NAME`, `AWS_REGION`, `GOOGLE_CLOUD_PROJECT`, `SNOWFLAKE_ACCOUNT` and the like in `.env` are ignored and listed with the other ignored names. If `.env` is the only place that has the value, the turn is refused before it starts, and the reason names the variable and this setting. The same goes for an account saved in OpenCode's own sign-in file (`auth.json`): remove that entry, keep the key in `.env`, and enter the account in the setting. For `google-vertex`, use a service account (`GOOGLE_APPLICATION_CREDENTIALS`): with `GOOGLE_VERTEX_API_KEY`, or a key saved in `auth.json`, OpenCode calls Gemini without your project and location, so that key is ignored, and the turn is refused if there is no other Google credential. On a turn that uses another provider these names are left alone, so the agent's cloud tools (`aws`, `gcloud`, `wrangler`) keep working. What the credential itself decides still comes from the credential: the AWS account on Bedrock, the identity on Vertex, and the address of SAP AI Core, which is part of its service key. GitLab's `duo-workflow` models take their project from the workspace's Git remote. Bedrock with no region anywhere runs in OpenCode's default region, `us-east-1`. Infomaniak, Cloudflare Workers AI, SAP AI Core, watsonx and Salad have no fields here: enter the provider's OpenAI-compatible endpoint as an address instead, under a name of your own, if it has one.

**If the agent had a provider address in `.env` (upgrading from 1.1.0 or 1.1.1).** Earlier versions of this guide said to put `OPENCODE_PROVIDER_<ID>_BASE_URL` (or `OPENCODE_OLLAMA_BASE_URL`) in the agent's `.env`. Those lines are now ignored, and nothing copies them into the setting above: the agent can write its own `.env`, so an address found there may not be the one you put there. After the upgrade, a turn on that provider is refused, and so is every turn of an agent that declares a provider in `.env` (a key or a model list) with no address Trinity takes; the reason names the provider and says what to do. An `openrouter/…` turn is not refused: it goes to OpenRouter itself. An Ollama agent falls back to the platform's Ollama address, or to the container's gateway (and is refused only when it has neither), and the agent's log names the ignored line. To keep the agent on its own provider:

1. Open the agent's **Credentials** pane and check that the address on the `OPENCODE_PROVIDER_<ID>_BASE_URL` line is the one you set.
2. Under **Settings → General → Your own model provider**, enter `<ID>` in lower case (the part before `/` in the agent's model id) and that address.
3. Stop and start the agent.
4. Remove the address line from `.env`. The key and model lines stay.

The setting takes a name of lower-case letters, digits and `_`. If yours has a dot or a dash, pick one without, and change the model id's prefix and the `OPENCODE_PROVIDER_<ID>_*` names in `.env` to match. `OPENCODE_PROVIDER_<ID>_NPM` has no replacement: the agent's own provider is always called as an OpenAI-compatible endpoint.

An agent has one provider of its own. If its `.env` has lines for two, set the one you want to keep and remove every `OPENCODE_PROVIDER_<ID>_*` line of the other, or the agent's turns stay refused.

If the address was for `anthropic`, `openai` or `openrouter` (a proxy, for example), the setting does not take that name. To keep the proxy, pick another name such as `mylab`, use it in the model id's prefix and in the `OPENCODE_PROVIDER_<ID>_*` names, and enter it in the setting with the proxy's address. To use the provider directly, remove its `OPENCODE_PROVIDER_<ID>_*` lines and give the agent the provider's own key (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `OPENROUTER_API_KEY`).

For Ollama, when the agent has no provider of its own named `ollama`, the base URL is taken from the platform's default (`PUT /api/settings/opencode-provider/base-url` with `{"base_url": "..."}`, or `OPENCODE_DEFAULT_PROVIDER_BASE_URL` in the platform's `.env` when nothing is saved; an empty value clears a saved one), then from the container's network gateway. The platform default reaches an existing agent when it is restarted (a stop and start). `GET /api/settings/opencode-provider` (admin) shows whether an OpenRouter key is configured, masked, and where it comes from, plus the default base URL. Changes to the key or model list in `.env` apply on the next turn, without a restart.

**Default model.** A turn that names no model runs on the platform's OpenCode default, the `platform_default_model_opencode` setting (a `provider/model` id). It never falls back to the fleet's Claude default. With the setting unset, the agent's own `runtime.model` applies.

**Images.** An image reaches the model only if the model accepts image input. Models on OpenRouter, Anthropic and OpenAI follow their published capabilities. Models on Ollama or any endpoint you declare are treated as text-only until you set `OPENCODE_PROVIDER_<ID>_IMAGES=true`; set it to `false` to turn images off for a provider.

**Safety.** Read-only mode blocks OpenCode's edit and shell tools, and the agent's disallowed tools are blocked too. Session sharing is always off. Trinity builds OpenCode's configuration for every turn and runs the turn under its own agent, so the agent's own files (its `.env`, an `opencode.json` or `.opencode/` folder in its workspace, its skill files, and OpenCode's files under `.tmp/opencode/`) cannot add plugins or custom tools, turn sharing on, or allow a blocked tool again through OpenCode's settings. They also cannot change which providers a turn uses or where its model calls go, and that includes a provider's address set in `.env`. Every turn uses the model catalog built into the pinned OpenCode release. A model id newer than that release (for example `anthropic/claude-sonnet-5-5`) is not in it, so a turn on that id fails before any model call, whether the id is the agent's own model or the platform's default model for OpenCode, until Trinity moves to a later release; before this change, such an id worked from the agent's second turn on. Trinity's own default, `anthropic/claude-sonnet-5`, is in the catalog. OpenCode takes no snapshots of the workspace on any turn, so OpenCode's own undo does not cover a turn's changes; a snapshot copied every untracked workspace file before the model was called, which made the first turn after a restart slow on a large workspace. OpenCode also does not name its sessions: naming one took an extra call to a small model you did not choose, whose cost was not in the turn's reported cost, so a turn now calls only the model you chose. OpenCode's own sessions keep a default title; Trinity's chats and executions are unaffected. OpenCode also starts programs of its own, such as git, its file search and package installs. On a turn that blocks a tool, Trinity holds those it has checked: OpenCode's file search always runs the image's own ripgrep, the packages it installs for itself are not taken from git, and, while the shell is blocked, its git calls reach no remote. Programs OpenCode starts on its own are held only as far as Trinity has checked them, and that check is not complete. Some things are not held back on any turn: a workspace MCP server starts or connects, as on every runtime; a process that outlives a turn (a persistent process the agent declares, or one from another turn running at the same time) is not stopped; and the agent's `.env` can set where OpenCode sends its telemetry traces. On OpenCode, an agent's `.env` cannot set `AGENT_RUNTIME_MODEL`, the Anthropic or OpenAI base URL, or `OPENCODE_*` variables other than the provider settings above that are not an address (`OPENCODE_PROVIDER_<ID>_API_KEY`, `_MODELS`, `_IMAGES`, `_CONTEXT`, and `OPENCODE_OLLAMA_MODELS`) and `OPENCODE_STALL_*`; the agent log names each ignored variable. While read-only mode or disallowed tools are in force, OpenCode subagents are off. OpenCode's files are on the protected-path list in every agent's platform prompt, and on Claude Code agents the file guardrail now also blocks writes to `~/opencode.json`, `~/opencode.jsonc`, `~/.opencode/`, `~/.tmp/opencode/` and `/etc/opencode/`. Claude Code's guardrail hooks run on OpenCode through a Trinity plugin (see [Agent Guardrails](agent-guardrails.md)). Long messages are passed on standard input, so their size is not limited by the command line.

**When a turn is refused.** Before OpenCode starts, Trinity checks the agent's OpenCode files and refuses the turn, naming the file and what to change, when one holds something it cannot keep in check. A workspace `opencode.json`, `opencode.jsonc` or `.opencode/opencode.json[c]` may hold these settings: `$schema`, `model`, `small_model`, `default_agent`, `username`, `subagent_depth`, `share`, `autoshare`, `autoupdate`, `enabled_providers`, `disabled_providers`, `agent`, `mode`, `command`, `permission`, `tools`, `shell`, `mcp`, `instructions`, `compaction`, `tool_output`, `watcher`, `snapshot`, `snapshots`, `attachment`, `attachments`, `media`, `layout`, `logLevel`, `theme`, `keybinds` and `tui`; `formatter` and `lsp` only as `false`; `skills` only empty; and `experimental` only with `disable_paste_summary`, `continue_loop_on_deny`, `mcp_timeout` or `subagent_depth`. Any other setting refuses the turn, `plugin`, `plugins`, `provider` and `providers` among them (a provider's key and models go in the `OPENCODE_PROVIDER_<ID>_*` settings above; its address is not taken from the agent's files); for `agents`, `commands` and `permissions`, use `agent`, `command` and `permission`. Where a kept setting and Trinity's turn settings differ (sharing, providers, the agent the turn runs as, its blocked tools, and snapshots), Trinity's apply. A turn is also refused when `.opencode/` holds a plugin or custom tool, a file uses an `{env:...}` or `{file:...}` reference, an `instructions` entry is anything but `AGENTS.md`, `CLAUDE.md` or `CONTEXT.md` (OpenCode reads those anyway; put other text in them, or have the agent read the file or page with its tools), the workspace declares an agent or mode named `trinity-...`, an MCP server named `trinity` (Trinity connects its own server of that name on every turn; give another server another name) or a command with the name of a Trinity skill, or a file OpenCode reads as an agent, mode, command or skill (each `SKILL.md` in the skill folders, the files directly in `.opencode/skill`, and the files of `.opencode/agent`, `mode` and `command`, plural folder names too) has front matter that is not YAML or JSON; other markdown in those folders is not checked. On every turn, a skill run as a command is refused when its text, with its arguments put in, holds a shell line (``!`…` ``, which OpenCode runs before any check; write ``! `…` `` with a space for an example) or names an existing file with `@` (OpenCode reads it in without the credential check; have the skill tell the agent to read it). OpenCode looks a name up from the top folder of the agent's git repository, or from `/` when the agent's folder is in none, and `~/` from the home folder; a folder it only lists by name, so `@dev` or `@etc` on its own is not refused, or when its name contains a colon (an MCP server's prompt of that name would replace it). A skill whose text holds a shell line when it is run with no arguments (a `$1` or `$ARGUMENTS` written between `!` and the backtick counts, since it is empty then) is named before anyone runs it: its card on the agent's **Skills** tab reads *won't run on OpenCode*, the tab's total says how many, and the agent's `/health` counts them (`shell_line_commands`). A workspace `shell` setting has no effect: Trinity runs the shell tool with `/bin/bash`. A folder the agent cannot list is skipped, as OpenCode skips it. A skill run as a command is handed to OpenCode in one environment variable, so a skill whose text, with the turn's settings, is longer than 120,000 bytes is refused, naming the skill; shorten it.

**Seeing which `.env` names were ignored.** The agent's owner can list the names Trinity left out of an OpenCode agent's runs with `GET /api/agents/{name}/credentials/env-drift` (owner-only and human-only, so an agent's own key cannot read it). On an OpenCode agent each row also says `refused_for_spawn` (the agent's runs leave the name out) and `last_refused_at` (when a run last did, or `null` if none has since the agent last started). A name stays on the list after the line is removed from `.env`, until the agent restarts. The list holds names only, never values. A name that is not a plain variable name is shown with its other characters escaped (for example `\x1b`) and cut at 128 characters. Every name ignored by its exact name is kept; of the names ignored as part of a family (`OPENCODE_*`, `BUN_*`), the first 32 are kept, and `refused_names_truncated: true` says there were more. Names Trinity accepts from `.env`, such as a provider's key (`OPENCODE_PROVIDER_<ID>_API_KEY`), are not on this list, because they take effect; so an empty list does not mean nothing was set. A provider's address in `.env` is on the list. On an agent whose model provider the platform sets, Trinity takes no provider name from `.env` (`OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `OPENCODE_PROVIDER_<ID>_*`, `OPENCODE_OLLAMA_*` and the like), and those names are on the list too, within the same limit of 32 family names. The list is kept in the agent server's memory: it is empty again after the agent server restarts, for any reason, and it does not hold against an agent that stops or changes its own agent server.

**Parallel tasks.** An OpenCode agent runs parallel tasks at the same time, as a Claude Code agent does. A task, a schedule or a delegation's wake that arrives while another task is running starts its own OpenCode run in the same container and home, and neither run waits for or stops the other. The clean-up that runs when a task ends leaves alone every other task that is running or starting, the processes those tasks started (including any whose parent has exited), and the check another task makes that OpenCode is installed. That check runs the first time and is not repeated once OpenCode has answered. A check that is cut off is not reported as "OpenCode CLI is not available"; that message now means the `opencode` program is missing or its version check failed. Two runs share OpenCode's session store, so each task still gets its own session. Each run is a separate OpenCode process, so parallel tasks need memory for each one.

OpenCode resumes its own chat session from turn to turn and in the Session tab, reports cost from the provider, reads its instructions from `AGENTS.md` like Codex, and calls Trinity's MCP tools as `trinity_<tool>`; Trinity adjusts the platform prompt for that spelling.

**Trinity tools on OpenCode.** An OpenCode agent sees the Trinity tools it uses most (the ones its platform prompt names, such as `chat_with_agent`, `ask_operator`, `report` and `set_reminder`) plus two more: `find_tools`, which searches the other Trinity tools by what they do and returns their full definitions, and `call_tool`, which runs one by name. This keeps every request small: the full list was most of an OpenCode agent's first request. A tool run through `call_tool` follows the same rules as a direct call, and a tool the agent is not allowed (its Tool access profile or disallowed tools) is refused through `call_tool` too and never shown by `find_tools`. Its platform prompt tells it that a Trinity tool named to it (in a project wake message, for example) but not in its list is run through `call_tool`. Activity and execution logs name the tool that ran, not `call_tool`. To show OpenCode agents every tool instead, an admin turns off **Give OpenCode agents a core set of Trinity tools** under Settings → Access (the `opencode_core_tool_list` setting); it applies within a few seconds, and an agent's turn already running keeps the short list until it ends. Claude Code, Codex and Gemini agents always see every tool.

### Plugins on OpenCode

An OpenCode agent gets the plugins its template declares in `template.yaml` `plugins:`, and Trinity's own plugin (`trinity@abilityai`), installed at each start the same way as on Claude Code. OpenCode cannot load a Claude Code plugin itself, so Trinity copies each plugin's skills to `~/.agents/skills/.trinity-plugins/<plugin>/<skill>/`, where OpenCode finds them. The model sees each one as `<plugin>:<skill>` (for example `trinity:onboard`) with its description and loads it with OpenCode's `skill` tool when the task calls for it. The copies are rebuilt at every start that runs the plugin step, are never committed by auto-sync, and go away when the plugin does. A start skips the plugin step when Trinity's own plugin is switched off (`TRINITY_PLATFORM_PLUGINS=0`) and the template declares none; copies from an earlier start then stay until a start that runs it. Trinity's own plugin is copied first, so the limits below always leave it room.

What does not carry over, recorded with a reason under `opencode` in `~/.trinity/plugins-state.json`:

- Typing `/<plugin>:<skill>` answers "Unknown command". Ask for the task in words instead, and the model picks the skill. Running a plugin skill by name is planned.
- A plugin's commands, subagents, hooks, MCP servers, LSP servers and output styles are not used.
- A skill marked `disable-model-invocation: true` is left out, because only a person may run it and that needs running it by name.
- A plugin skill's scripts do not get `CLAUDE_PLUGIN_ROOT` in their environment; the path is written into the skill's text instead. `${CLAUDE_PLUGIN_DATA}` and `$ARGUMENTS` stay as written.
- A turn that starts while the copies are being replaced can be refused once; the next turn passes.
- At most 20,000 files and folders are copied in all. Each skill's description is shortened to 2,048 characters, and a skill is left out once all the listed descriptions together would pass 65,536 characters, because OpenCode puts every description into the model's instructions on every turn.
- If another process keeps the agent's `~/.agents` folder locked for more than 15 seconds at start, or the volume's file system cannot lock it, the previous copies are kept for that start and the reason is recorded.
- Codex and Gemini CLI agents get no plugins.

### Headless runs on Claude Code

A task, schedule, loop, or MCP call runs the agent as a one-shot turn: nothing the agent starts survives the end of that turn. Claude Code's built-in tools that promise a *later* event — a scheduled wake-up, a cron entry, a workflow or task-output notification, a message to another local session, a push notification, a remote trigger — would let the agent plan around an event that will never arrive, so Trinity withholds that tool family from headless runs (`ScheduleWakeup`, `Workflow`, `Monitor`, `TaskOutput`, `CronCreate`/`CronList`/`CronDelete`, `SendMessage`, `ListAgents`, `PushNotification`, `RemoteTrigger`). The agent is told the same thing in its platform prompt and pointed at the platform's own mechanisms instead: `run_agent_loop` for repetition, `set_reminder` for a deferred self-trigger, and `chat_with_agent` for talking to another agent — see [Agent Loops](../automation/agent-loops.md) and [Agent Reminders](../automation/agent-reminders.md). Subagents are unaffected: the turn waits for them. A background shell command that is still running when the turn ends is killed, and the execution records that it was, instead of reporting a clean success.

## For Agents

Set the runtime in the template's `template.yaml`:

| Field | Values | Default | Notes |
|-------|--------|---------|-------|
| `runtime.type` | `claude-code`, `gemini-cli`, `codex`, `opencode` | `claude-code` | Selects the harness |
| `runtime.model` | runtime-specific model id (e.g. `gpt-5.6-sol`; on OpenCode always `provider/model`) | runtime default | Optional override — pin it, so recorded cost is attributable. On a Claude Code agent it is also saved as the agent's own model at creation, so turns the platform starts run on it too (see [Model Selection](agent-configuration.md#model-selection)) |

A Codex agent reads its identity and instructions from `AGENTS.md`. At startup Trinity copies the template's `CLAUDE.md` to `AGENTS.md` when the workspace has none, so a single instruction file works across runtimes; an `AGENTS.md` you ship yourself is left as it is.

Trinity's MCP tools are available to Codex agents. Codex references tools by their bare name (no `mcp__trinity__` prefix); Trinity adjusts the platform prompt automatically so the agent calls them correctly. The prompt's protected-paths sentence is adjusted per runtime too: only Claude Code runs the file guardrail hook on its Write and Edit tools, so a Codex, Gemini or OpenCode agent is told plainly that nothing in its runtime blocks writes to credential and platform paths and that the rule is its own to keep (see [Recommended Trinity Prompt](recommended-fleet-prompt.md#what-the-trinity-prompt-is)).

The platform prompt also tells every agent not to run a coding-agent CLI (`claude`, `codex`, `gemini` or similar) as a subprocess, because a nested run escapes Trinity's execution ledger (see [Recommended Trinity Prompt](recommended-fleet-prompt.md#what-the-trinity-prompt-is)). That sentence is adjusted per runtime as well. A Claude Code agent is pointed to its `Agent` subagent tool (also named `Task`) for work inside the turn, when the agent has that tool. A Codex, Gemini or OpenCode agent has no such tool and is pointed to its own tools. Every runtime is pointed to `chat_with_agent` with `parallel=true` (which can target the agent itself and take a `model`) or `fan_out` for delegated, batch or second-model work.

There is no API or MCP endpoint to switch an agent's runtime after creation. See the full API reference at `http://localhost:8000/docs`.

## Limitations

- **Codex cannot resume a session.** In the Workspace, a Codex agent's turns replay the visible history as text instead of carrying its working memory forward — the conversation stays coherent, but tool results and mid-task state do not survive between turns.
- **Gemini headless turns never resume a session.** Tasks, schedules and Workspace turns on a Gemini agent run without the previous turn's working memory. Only the Chat path resumes the agent's own Gemini session.
- **No turn cap on Gemini or Codex.** Neither CLI has a per-run turn limit, so the guardrail `max_turns` settings are logged but not enforced there. The execution timeout bounds the run. On OpenCode the task limit (`max_turns_task`) is enforced and the chat limit is not. It counts model calls the way Claude Code does: a limit of N allows N calls, an answer on the Nth completes, and a task whose Nth call asks for a tool stops there with *Task exceeded turn limit* (422), before another call is made, even if the next call would have been the answer. Before this change such a task could make one or more calls past the limit, and could complete when the extra call was the answer.
- **Gemini runs are cut off by the clock.** A Gemini chat turn stops at the agent's `execution_timeout_sec` guardrail (default 1,800 seconds, the same cap as a Claude Code chat) and answers `504` *Chat execution timed out after N seconds*; a Gemini task stops at its timeout with `504` *Task exceeded Ns timeout*. A timer ends the run even when the CLI has gone silent, so a hung Gemini turn no longer holds a slot forever.
- **The headless tool denial reaches an agent on its next container recreate** after the base image is rebuilt; the prompt guidance reaches every agent as soon as the platform is updated.
- **No runtime switch after creation.** Recreate the agent from a different template to change runtimes — a post-creation runtime-switch endpoint is planned.
- **Codex cost is estimated**, not metered exactly.
- **Each CLI is pinned in the base image.** A model newer than the pinned Claude Code version is refused, and the run fails with `model_unsupported` rather than an auth error (see [Model Selection](agent-configuration.md#model-selection)). Rebuild the base image after upgrading Trinity so agents pick up the newer CLIs.
- **Codex vision/image input and SSE streaming are out of scope** for the current release (planned).
- **OpenCode needs the rebuilt base image.** The pinned OpenCode CLI ships in the agent base image; rebuild it and recreate the agent. On the Agent Detail page, the runtime badge shows the plain text `opencode`.
- **OpenCode runs the guardrail hooks through a Trinity plugin**, but not the one that holds a shared person's file tools to their paths, so a shared person's or a channel or public-link visitor's turn is refused before it runs (see [Agent Guardrails](agent-guardrails.md)). Read-only mode and disallowed tools are held by OpenCode's own permissions, as in the table above.
- **Known issues in this release.** An OpenCode turn that runs a skill as a command (`/name`) does not read the prompt cache, so it pays the cache-write price; other OpenCode turns can read it. A Gemini CLI turn fails with "not available in this container" when `gemini --version` takes more than 5 seconds to answer.

## See Also

- [Creating Agents](creating-agents.md) -- Selecting a runtime via the template
- [Continuous Conversations](agent-session.md) -- What resuming preserves (Claude Code only)
- [Platform Keys](../credentials/platform-keys.md) -- The Gemini key a Gemini agent uses
- [Agent Guardrails](agent-guardrails.md) -- Your own `disallowed_tools`, merged with the platform's headless denials
- [Chat](agent-chat.md) -- Standard chat, available on all runtimes
- [Subscription Credentials](../credentials/subscription-credentials.md) -- Claude-subscription auto-assignment (skipped for Codex)
- [MCP Server](../integrations/mcp-server.md) -- Tools available to all runtimes
