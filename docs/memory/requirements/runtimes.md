# Requirements — Agent Runtimes — Multi-Runtime, Codex, Voice, VoIP

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 14. Multi-Runtime Support

### 14.1 Runtime Adapter Architecture
- **Status**: ✅ Implemented (2025-12-28)
- **Description**: Abstract interface for agent execution engines
- **Key Features**: ClaudeCodeRuntime, GeminiRuntime, factory function

### 14.2 Gemini CLI Integration
- **Status**: ✅ Implemented (2025-12-28)
- **Description**: Google's Gemini CLI as alternative runtime
- **Key Features**: Free tier, 1M token context, native Google Search
- **CLI contract (#2971)**: the base image pins `@google/gemini-cli` to an exact version (`GEMINI_CLI_VERSION` in `agent_server/services/gemini_cli_args.py` must equal the Dockerfile pin) and every argv the runtime spawns is built in that one module, which the image build smoke-tests against the installed binary (`--smoke`: a real argument parse of each argv shape) so a CLI release that drops a flag fails the build, not every turn. The runtime passes only flags the pinned CLI accepts: the platform system prompt is prepended to the turn input (no `--system-prompt`; `GEMINI_SYSTEM_MD` would replace the CLI's built-in prompt wholesale) and is re-sent per turn as on Codex; `max_turns` is logged, not enforced (no per-run cap in gemini-cli — the wall-clock timeout bounds the run); `--skip-trust` on every spawn (else exit 55 and `--yolo` downgraded). Chat resumes only its own session (`--resume <own id>`, never bare `--resume`), with the #2958 rules: id recorded after a successful turn, dropped by a reset during the turn, a model change starts fresh, one cold retry when the session is gone. The echoed stdin `role:user` event is rewritten to the caller's prompt so the persisted execution log never carries the composed platform prompt.

### 14.3 Runtime Configuration
- **Status**: ✅ Implemented (2025-12-28)
- **Description**: Runtime selection via `template.yaml` `runtime:` field
- **Schema**: `runtime: {type: claude-code|gemini-cli|codex|opencode, model: string}` — an `opencode` model is `provider/model`, shape-checked at create and at dispatch (400 with a named reason)

### 14.3a Choosing a Runtime for a New Agent (abilityai/trinity-enterprise#1383)
- **Status**: ✅ Implemented (backend, MCP, Settings panels and the create-dialog picker). An agent's page showing its runtime and model is abilityai/trinity-enterprise#1386
- **Description**: A runtime can be chosen without a template that declares one, and an admin can set the runtime new agents get by default.
- **Precedence**: the template's own `runtime:` block → the runtime the create request names (`runtime`, `runtime_model` on `POST /api/agents`, MCP `create_agent`, a system manifest member) → the instance default (`default_agent_runtime`, admin-set) → a default a registered module derives at read time and never stores (`runtime_catalog.register_default_runtime_provider`, ent#1350; none registered in the open-source build) → `claude-code`. A request that names none carries none, so the server can tell "nobody chose" from "chose Claude Code".
- **Instance default**: `GET`/`PUT /api/settings/agent-defaults/runtime` (admin, audited). Out of the box it is `claude-code`, so an existing instance does not change behaviour. A stored value the build does not know reads as `claude-code`. A template that declares no runtime gets the instance default.
- **What each runtime needs**: `GET /api/agents/runtimes` (any signed-in caller; MCP `list_runtimes`) lists every runtime with what it needs, whether this instance has it, the reason and where to fix it when it does not, and which one is the default. It returns no key. Where a registered model source would pay for a plain OpenCode create (`would_manage`, the question the create asks), OpenCode reads available with nothing to add and no `model` (ent#1350); `effective_model` of the provider settings is null then too.
- **Refusal instead of a silent fallback**: an OpenCode agent chosen by the request or by the instance default is refused at create with `400` `{code: "runtime_not_configured", runtime, message, fix}` when the platform holds no key for the provider of the model it would run (`openrouter/…` → the OpenRouter key; `anthropic/…` → the Anthropic API key). The model is the one requested, else `platform_default_model_opencode`, else the image default. Nothing is created, and the agent is never created on another runtime. Not refused: `ollama/…` (there is always an address to try), any other provider (its key lives in the agent's own credentials), and a template that declares OpenCode itself (it brings its own credentials). Nor a create a registered model source will pay for (`model_source_provider.would_manage`, ent#1350): that source is its provider. The other runtimes are created as before and name what is missing on their first turn.
- **OpenCode provider settings**: `GET /api/settings/opencode-provider` adds `default_model`, `effective_model`, `ready`, `reason`, `fix`; `PUT /api/settings/opencode-provider/default-model` sets or clears the model (shape-checked as `provider/model`); `POST /api/settings/api-keys/openrouter/test` checks a pasted key, or the stored one when none is pasted, against the provider's key endpoint. All admin-only. A key is never returned.
- **Manifest export**: a member's `runtime` and `runtime_model` are written when a redeploy without them would not get the same agent: on any runtime but Claude Code, and on every member when this instance's default is not Claude Code. Otherwise neither is written. A runtime this build does not know is named in the `# unobserved:` header. A member whose runtime or model cannot be read, one with no container included, is named in `# unobserved:`.
- **UI**: Settings → Integrations → OpenCode provider (key written and checked, never shown back; default model; Ollama address; a Ready / Not ready badge with the reason and the fix). Settings → Agents → Default runtime for new agents. The create dialog's Runtime row is a select ("Instance default (…)" plus each runtime) that says what the chosen runtime needs and, when the instance lacks it, whether the create will be refused, before the agent exists. A runtime is sent only when the person picked one.
- **Tests**: `tests/unit/test_ent1383_choose_runtime.py`; `src/frontend/tests/unit/runtimeSettingsPanels.mount.spec.js`, `createAgentTwoPane3792.spec.js`

### 14.3b First-Run Setup Finishes on Any Working Model Source (abilityai/trinity-enterprise#1388)
- **Status**: ✅ Implemented
- **Description**: The one required first-run step finishes on a Claude credential, an OpenRouter key, or a local / OpenAI-compatible endpoint that needs no key. Claude is offered first and its path is unchanged.
- **One request**: `PUT /api/settings/model-source` (admin, audited) takes `{source: "openrouter", api_key, model}` or `{source: "local", base_url, model}`. It asks the source first and saves only if the source answered and has the model. The default model is stored as `openrouter/<id>` or `ollama/<id>`. When Claude is not connected, the instance default runtime becomes `opencode`; when it is, the default is left alone.
- **Refusal**: `400` `{code: "model_source_refused", field, message}`, shown under the field it is about. Nothing is saved. A loopback address is refused, because an agent container cannot reach the host that way. The endpoint's own response body is never repeated.
- **When the step counts as done**: `model_source` on `GET /api/settings/feature-flags` is `claude`, `openrouter`, `local`, `included` or null. A source other than Claude counts only while new agents would run on it (the instance default runtime is `opencode`). `included` (trinity-enterprise#1350): the managed model source would pay for a plain create on that default, asked through the predicate the create asks. The "agents stay idle" warning shows only when it is null.
- **What the person is told**: the agent step names the runtime and model the first agent will run on. The seeded agents run on Claude Code, so without Claude the step says they stay idle and does not offer to open one. When agents already run on OpenCode, the saved line says how many take the saved model as their default and that a restart brings them the key or address. That restart delivers: a cold start recreates an OpenCode container whose `OPENROUTER_API_KEY` or `OPENCODE_DEFAULT_PROVIDER_BASE_URL` differs from the settings (`check_opencode_provider_env_matches`); a start of a running agent never does.
- **Tests**: `tests/unit/test_ent1388_model_source.py`; `src/frontend/tests/unit/firstRunModelSource1388.mount.spec.js`

### 14.4 OpenCode Runtime (#2981)
- **Status**: ✅ Implemented (base image with the pinned CLI not yet published)
- **Description**: `opencode run --format json --auto`, CLI pinned to v1.18.32; one runtime reaches OpenRouter, a local Ollama, or any OpenAI-compatible endpoint by the `provider/` prefix of the model id. Detail: [RT-OPENCODE](#rt-opencode--opencode-as-a-fourth-runtime-abilityaililu257-steps-01) below, flow [opencode-runtime.md](../feature-flows/opencode-runtime.md)
- **Model sources**: `OPENCODE_PROVIDER_<ID>_{API_KEY,MODELS,IMAGES,CONTEXT}` in the agent `.env`; a provider's address and driver (`OPENCODE_PROVIDER_<ID>_{BASE_URL,NPM}`, `OPENCODE_OLLAMA_BASE_URL`) from the container env only, never from `.env` (trinity-enterprise#1385); platform settings `openrouter_api_key` (encrypted, injected as `OPENROUTER_API_KEY` into `runtime == opencode` agents only), `opencode_default_provider_base_url` (Ollama fallback), `platform_default_model_opencode` (the model a turn with none runs on — never the Claude fleet default). An `openrouter/…` turn with no key anywhere is refused with a named 400 before the subprocess starts
- **A managed model source (trinity-enterprise#1350)**: an OpenCode agent a registered provider pays for runs on one provider built from the container baseline, takes its level as a bare model name, and reaches no other payer whatever its `.env` or workspace holds. The source's key is in no config and no stored output; its coded refusals are shown as its own sentence and never read as a bad credential; a source value the image cannot read refuses the turn. An agent on no source is unchanged. Detail: flow [opencode-runtime.md](../feature-flows/opencode-runtime.md#an-agent-on-a-managed-model-source-trinity-enterprise1350)
- **Env-delivered controls (B1)**: the per-turn config is OpenCode's lowest-precedence layer, so a workspace `opencode.json` could override it. The share kill switch (`OPENCODE_DISABLE_SHARE=1`, every spawn) and the read-only deny set (`OPENCODE_PERMISSION`, read-only mode only) are therefore delivered through env, which OpenCode applies after every config file. Guardrail `disallowed_tools` reach the turn through the top layer below
- **Turn authority (trinity-enterprise#1385)**: an agent's own files (its `.env`, a workspace `opencode.json` or `.opencode/`, its skill files, OpenCode's state under `.tmp/opencode/`) cannot add plugins or custom tools, turn sharing on, or allow a denied tool again through OpenCode's settings, and cannot change which providers a turn uses or where its model calls go. That includes a provider's address and driver: `OPENCODE_PROVIDER_<ID>_BASE_URL`, `OPENCODE_PROVIDER_<ID>_NPM` and `OPENCODE_OLLAMA_BASE_URL` are refused from `.env` like the rest of the `OPENCODE_` family and listed for the owner (below), and so are `NEON_AI_GATEWAY_BASE_URL` and `DATABRICKS_HOST`, from which the bundled models catalog builds those providers' whole address; a value in the container env still applies, and a turn on a provider with no address fails with a named 400 that says the address is not taken from `.env`. Every turn takes `OPENCODE_CONFIG_CONTENT` (sharing, providers, the built-in model catalog, the running command, and a per-turn primary agent carrying the turn's denies); a workspace source no later layer can take back refuses the turn with a named 400 before OpenCode starts. No turn takes OpenCode's workspace snapshots (trinity-enterprise#1387, FR-8d), and no turn asks OpenCode for a session title (FR-8e). On a turn that denies a tool, OpenCode's own program starts are held only where checked (no package from git, no git transport while the shell is denied, the image's ripgrep); that list is not complete. Not held on any turn: a workspace MCP server, a process that outlives a turn, telemetry endpoints set in `.env`. That is about the agent's own turns: below the owner tier, `opencode.json`, `opencode.jsonc` and `.opencode/` are files that run code, so a share holder or a key does not change them through the Files routes or a shared turn's file tools (trinity-enterprise#1579). What a turn would run or read with no hook (a command's shell line or `@` file, a colon-named command, workspace `instructions` and `{file:…}`, a `task` prompt's `@` file) is refused on every turn and the shell program is pinned (trinity-enterprise#1382, RT-OPENCODE-GUARD FR-15). Cost: a model id newer than the pinned release fails before any model call. User guide: `docs/user-docs/agents/agent-runtimes.md`
- **A run's allow list (trinity-enterprise#1396)**: a headless run that carries `allowed_tools` is offered only those tools: the per-turn primary agent denies every tool after the guard's gate and allows each listed tool's OpenCode id, ahead of the turn's own denies, so a guardrail or read-only deny still wins. `task` is never allowed under a list, and a named Trinity tool does not open `call_tool` (the whole `mcp__trinity` server does). The backend sends a list only while `allowed_tools_enforcement` is on (off by default). The channel list never reaches an OpenCode turn: a visitor's turn is refused outright, and a channel sender matched to an account carries no list, so the list here is one an owner or caller set on a run. `/health` reports `allowed_tools: config`
- **A built-in provider's account (trinity-enterprise#1914)**: on an OpenCode agent, the account, project, region or instance of the turn's model provider comes from the owner's setting (below) or the container, not from the agent's files. What the rule does not cover is under **Limits**.
  - **Which names.** One table in the agent image (`opencode_provider.BUILTIN_ACCOUNTS`) lists, per provider id, every variable the pinned OpenCode reads for this: `azure`, `azure-cognitive-services`, `amazon-bedrock`, `google-vertex`, `google-vertex-anthropic`, `snowflake-cortex`, `cloudflare-ai-gateway`, `gitlab`, and without an owner field `cloudflare-workers-ai`, `infomaniak`, `sap-ai-core`, `watsonx` and `salad-cloud`.
  - **When.** Only on a turn whose model is on that provider. On any other turn, and on Claude Code, Codex and Gemini, the names in `.env` stay the agent's own: they are what its cloud tools read.
  - **What the turn gets.** Every name of the provider is set back to the container's value or left out; then the owner's value, when there is one, is written over it. A name `.env` had set is listed for the owner with the other ignored names.
  - **Refused, before OpenCode starts, with a named 400:** a turn whose `.env` sets such a name while neither the owner nor the container gives that value (never a silent fall back to the provider's default), and a turn whose entry for the provider in OpenCode's `auth.json` names an account. The reason names the variable and the setting, never a value. A plain key entry in `auth.json`, a provider key in `.env` (both except the Vertex key below), and a turn with no such name anywhere work as before.
  - **The Vertex API key.** With `GOOGLE_VERTEX_API_KEY`, OpenCode calls Gemini on `google-vertex` at an address with no project or location in it. So on a `google-vertex` turn the name is held like the others and left out once the owner names a project. When it was the only Google credential, the turn is refused with a reason that names it, `GOOGLE_APPLICATION_CREDENTIALS` and the setting. A key in `auth.json`'s `google-vertex` entry does the same and is refused.
  - **An Azure turn uses the Azure key** (`AZURE_API_KEY`; for `azure-cognitive-services`, `AZURE_COGNITIVE_SERVICES_API_KEY` first) for every model of that provider, and no other provider's. `ANTHROPIC_API_KEY` is not in the environment of a turn on either Azure id, so the agent's own tools do not get it during that turn either.
  - **Lines of the other form.** Once the owner has set a provider's account, `OPENCODE_PROVIDER_<ID>_API_KEY` and `_MODELS` in `.env` for that provider are ignored and listed: they belong to an address, and the key was only for that address. `_IMAGES` and `_CONTEXT` still apply.
  - **Limits.** The credential stays the agent's, and with it what the credential itself decides: the AWS account on Bedrock, the identity on Vertex, and SAP AI Core's address, which is part of its service key. GitLab's `duo-workflow` models take their project from the workspace's Git remote, on the instance the owner or the container set.
  - A provider the owner gave an address for (`{id, base_url}`) is called at that address and is not refused for these names.
- **Guardrail signals (trinity-enterprise#1382)**: read-only is decided by the root-owned `/opt/trinity/read-only-config.json` while it exists and the agent-owned `~/.trinity/read-only-config.json` only while it is missing (the `read-only-guard.py` and Codex order), so an agent cannot leave read-only mode by rewriting its own copy. A denied MCP tool in Claude form maps to OpenCode's id: `mcp__<server>__<tool>` → `<server>_<tool>`, `mcp__<server>` or `mcp__<server>__*` → `<server>_*`, each half with characters outside `[a-zA-Z0-9_-]` turned into `_`; a name with `__` inside it denies every split; a server-wide deny (`<server>_*`) also hides a server whose name starts with `<server>_`, over-denial only, because OpenCode's own names cannot tell the two apart; a name with no OpenCode spelling stays logged by name
- **Core tools and a finder (trinity-enterprise#1859)**: an OpenCode agent's own MCP key is shown a core set of Trinity tools (every tool the platform prompt names) plus `find_tools` (search, full definitions) and `call_tool` (run a tool by name), instead of every tool; every other key sees what it saw before. One admin ops switch, `opencode_core_tool_list`, default on. A call through `call_tool` runs the tool's own path (its listing rule, schema, permission gate, audit row under its own name, backend route) and is refused for a tool the agent is denied by name (its guardrails, the model source's denied tools, or the turn's own list sent as a header), which OpenCode's `trinity_<tool>` permissions cannot see through `call_tool`. The finder never lists a tool the key would be refused. Any error shows the full list. While the switch is on, the OpenCode platform prompt says that a Trinity tool named to the agent but not in its list is run with `call_tool`, because platform texts outside the prompt name such tools. The key check's answer is kept 5 seconds per agent. Flow: [opencode-runtime.md](../feature-flows/opencode-runtime.md#core-tools-and-the-finder-trinity-enterprise1859)
- **The owner's own model provider (trinity-enterprise#1385)**: an OpenCode agent's owner, or an admin, can declare one provider of their own for the agent: either a provider id and the address of its OpenAI-compatible endpoint, or (trinity-enterprise#1914) one of OpenCode's built-in providers and the account, project, region or instance to use there. This is the one accepted place to say "this agent uses my own provider"; the agent's `.env` cannot (above).
  - **Where.** `GET` / `PUT` / `DELETE /api/agents/{name}/opencode-provider`, and the agent's Settings → General → **Your own model provider** row (OpenCode agents only). Stored on the agent's ownership row (`agent_ownership.opencode_provider`, JSON `{id, base_url}` or `{id, settings}`), never in a file the agent can write.
  - **Who.** The owner or an admin, in a signed-in session or with their own user key (`OwnedAgentByName` + `require_person`, on all three methods). A user the agent is shared with gets the same 404 as for an agent that does not exist; the agent's own key, a connector key and the system key get 403. A visitor without a session gets 401.
  - **What is accepted.** The id is lower-case letters, digits and `_` (at most 40), and it is the part before `/` in the agent's model id (`lmstudio` for `lmstudio/qwen`). An id the platform already serves is refused, so the platform's own keys never go to an owner's address: `anthropic`, `openai`, `openrouter`, `opencode` and `managed`. `ollama` is accepted and outranks the platform's Ollama address for this agent. The address is checked as the setup step checks a local endpoint's address (`http(s)`, a host, no sign-in details, parameters or fragment, and no `${...}`, which OpenCode would fill in from the environment) and is not contacted on save.
  - **A built-in provider's account.** `{id, settings}` in place of `{id, base_url}`, exactly one of the two: `azure` and `azure-cognitive-services` (`resource`), `amazon-bedrock` (`region`), `google-vertex` and `google-vertex-anthropic` (`project`, optional `location`), `snowflake-cortex` (`account`), `cloudflare-ai-gateway` (`account`, `gateway`), `gitlab` (`instance_url`, optional `ai_gateway_url`). A GitLab value is checked as an address; every other value is letters, digits, `-`, `_` and `.`, starting with a letter or digit, at most 128. `GET` lists these providers and their fields (`builtin_providers`), which is where the settings page takes them from.
  - **Refusals.** A refusal is `400 {code: "opencode_provider_refused", field, message}`. An agent on another runtime is refused with `409 {code: "opencode_provider_wrong_runtime"}`.
  - **No key is stored.** The provider's key, if it needs one, stays the agent's own credential (`OPENCODE_PROVIDER_<ID>_API_KEY` in `.env`, set on the Credentials pane), so no secret is added to the database (Invariant 12). The key goes only to the address the owner set.
  - **How it reaches the agent.** At create and recreate the backend writes `OPENCODE_PROVIDER_<ID>_BASE_URL`, or one `OPENCODE_PROVIDER_<ID>_<FIELD>` per account field (`OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION`; `-` in the id becomes `_`), into the container env (`settings_service.apply_opencode_provider_env`), where the agent server takes it as a container value. A cold start recreates an OpenCode container whose env differs from the setting (`check_opencode_provider_env_matches`), so a saved or cleared provider reaches the agent on its next stop and start, as the platform's Ollama address does; a start of a running agent does not. The save answers `restart_required: true` when the agent is running. An agent on a managed model source keeps the source as its only provider; the setting is kept but has no effect there.
  - **Audit.** Each save and clear is recorded in the platform audit log with the provider id and the address or account settings, never a key.
  - **Upgrade.** Nothing copies an `OPENCODE_PROVIDER_<ID>_BASE_URL` line from an agent's `.env` into the setting: the agent could have written it, so carrying it over would accept an address of the agent's choosing as the owner's. An address saved before `${...}` was refused is not changed either: every turn of that agent is refused, with the setting and the provider name to enter again. A turn refused for a missing address names the setting and the provider name to enter, or says the setting does not take that name (its form, or a provider the platform sets up itself) and what to do instead, and says the setting holds one provider; the user guide and the upgrade guide give the steps. The same holds for a built-in provider's account in `.env`: it is not copied, and the agent's turns on that provider are refused with the reason until its owner sets the value.
- **Refused `.env` names are shown to the owner (trinity-enterprise#1385)**: every name an OpenCode agent's run environment leaves out of `.env` is listed by name, never value, on the owner-only, human-only `GET /api/agents/{name}/credentials/env-drift` (`refused_for_spawn`, `last_refused_at`), and stays listed after the agent removes the line, until the agent server restarts. A name that is not a plain variable name is shown escaped and cut at 128 characters. Bounded: names refused by exact name always, family names up to 32, then `refused_names_truncated`. Other runtimes keep no list and their report rows are unchanged; on every runtime, the log lines the run environment writes for a refused `.env` name now show a name that is not a plain variable name in the same escaped, cut form. On a managed model source (trinity-enterprise#1350) the names only the platform sets there (the provider names, `OPENCODE_PROVIDER_*`, the source's own names) are listed too, within the same bound. A provider's address and driver in `.env` are refused and listed on every OpenCode agent, managed or not.
- **Prompt on stdin (B2)**: the message is written to stdin and stdin closed, never an argv element (the #3838 class), so a >128 KiB message cannot fail `Popen` with `E2BIG`; a failed handoff ends and unregisters the child

---

## 29. Voice Chat (VOICE-001)

### 29.1 Voice Session Initialization (VOICE-001)
- **Status**: ✅ Implemented
- **Description**: Real-time voice conversations with agents via Gemini 2.5 Flash Native Audio
- **Key Features**: `POST /api/agents/{name}/voice/start` loads voice prompt + summarizes prior chat, opens Gemini Live API WebSocket connection
- **Architecture**: Browser (mic) → WebSocket → Backend (proxy) → Gemini Live API → Backend → WebSocket → Browser (speaker)
- **Session**: a `session_id` in the start request must name the caller's own chat session with this agent (an admin may name any on it), the rule `/stop` holds the voice session to (#600); anything else is `404 Chat session not found`, the same answer as a missing session.
- **Scope**: this is the **OSS start route**. The Workspace — the only front door since #2559 — starts through `client_portal/voice.py` (VOICE-010) under the portal principal. The bridge, the frames and `/ws/voice/{id}` are shared; only the start request differs. The OSS route is retained, and has no first-party frontend caller after #2559.
- **Socket credential (trinity-enterprise#595)**: the start response carries `websocket_ticket` (opaque, single-use) and `websocket_ticket_expires_in` (30) beside the unchanged, credential-free `websocket_url`, and is sent with `Cache-Control: no-store`. The ticket is minted for the session the same request just created and for the caller it resolved, so only an **interactive** platform session may start: the route takes `Depends(require_interactive)` (every MCP key scope is refused, 403), resolved before the agent-access gate, which stays `get_authorized_agent`. A ticket store or session store that cannot be written is a 503 with words ("Voice is unavailable right now. Try again shortly."); a session created before the ticket write failed is removed. No route re-mints a ticket for an existing session.

### 29.2 Audio Streaming Bridge (VOICE-002)
- **Status**: ✅ Implemented
- **Description**: WebSocket proxy: browser ↔ backend ↔ Gemini, <100ms added latency
- **Key Features**: PCM 16kHz mono input, 24kHz mono output, base64 frame encoding
- **Authentication (trinity-enterprise#595)**: the voice socket authenticates with a single-use, short-lived credential; no session token appears in any URL. Protocol:
  1. The client opens `/ws/voice/{voice_session_id}` with no query string and sends **one** text frame, `{"type":"auth","ticket":"<websocket_ticket>"}`.
  2. The server accepts the transport, then reads that frame within **5 s**. It must be a JSON object of at most 1 KiB with `type="auth"` and a ticket of the shape the start route issues. A `token` or `ticket` query parameter is refused without being read.
  3. The ticket is consumed atomically (Redis `GETDEL`, valid ≤ 30 s, one use) under the exact scope `voice:{voice_session_id}`; a ticket minted for another session or another socket is consumed and refused.
  4. The ticket's account is re-read by id: it must still exist under the same username, not be suspended, and — for a ticket issued by the operator start route — still hold an operator-or-above role. The role used from here on is the account's current one, never a value carried by the ticket.
  5. Only then is the session looked up, and the owner gate applied (the session's owner, or an admin — #600).
  6. The server sends `{"type":"auth_ok"}`, and only then starts the provider connection. The client starts the microphone and player only after `auth_ok`.
- **Failures, with words**: every refusal first sends a `status` frame `{state: "ended", reason: "error", message}` with an actionable message, then closes: **4001** missing, malformed, expired, reused, wrong-session, wrong-surface or unverifiable credential (including a ticket store that cannot be read, which says so), a timed-out auth frame, or a query-string credential ("Voice was updated. Reload this page, then start a new call."); **4004** the authenticated caller's session no longer exists; **4003** the authenticated caller does not own the session. 4001 is always decided **before** the session is looked up, so an unauthenticated caller cannot tell a live session id from a dead one. A second `auth` frame after `auth_ok` ends the call; it never re-authenticates.
- **Grant lifetime**: the ticket is an independent grant, bounded by its 30-second expiry and single use. Signing out, changing a password or rotating the signing key after a ticket was minted does not withdraw that ticket; it stays usable only until it is consumed or expires. An established call is not re-checked (trinity-enterprise#863).

### 29.3 Transcript Persistence (VOICE-003)
- **Status**: ✅ Implemented · **no first-party caller since #2559**
- **Description**: Voice transcripts saved as ChatMessage rows with `source="voice"`, inline in existing chat sessions
- **Key Features**: Automatic transcript extraction from Gemini, `source` column on chat_messages table
- **Scope (#2559)**: the write path (`routers/voice.py::_save_transcript`) is **retained and unchanged**, but the only caller that supplied an Agent Detail chat session id was the retired chat-panel overlay, so no new `chat_messages` rows land here. **Historic rows keep rendering** — the `source === 'voice'` badge in `ChatBubble.vue` is their reader. The Workspace transcript is a different table written **per turn** (`enterprise_portal_messages.source` + `voice_call_id`, VOICE-010), not a save-at-end.

### 29.4 Frontend Voice UI (VOICE-004)
- **Status**: ✅ Implemented · **the Agent Detail surface is a door since #2559**
- **Description**: The voice orb (`components/chat/VoiceOverlay.vue`, driven by `composables/useVoiceSession.js`) has exactly **one** consumer: the Workspace conversation (VOICE-010). Agent Detail offers a **door**, not a surface — a **Talk** button in `AgentHeader` that navigates to `/workspace?agent=<name>&voice=1`, where the call starts.
- **Key Features**: VoiceOverlay component, pulsing status indicators, live transcript display, mute toggle — all in the Workspace
- **Visibility (#2559)**: Talk renders **unconditionally**. It is not gated on the platform voice flag, on the agent's running state, or on a per-agent probe. Availability is the destination's to report: the Workspace says in words why a call cannot start (`portalVoiceMode.js::voiceEntryState`), which is ent#438's ruling — *a dead button is a worse answer than a page that says why* — applied consistently. The per-agent `GET /api/agents/{name}/voice/status` probe the panel used is no longer called.
- **Entry contract (#2559)**: `?voice=1` is a **one-shot intent armed in the app**, never by the URL alone — see VOICE-010 and `public-access.md` §48.3 FR-1.

### 29.5 Voice System Prompt (VOICE-005)
- **Status**: ✅ Implemented
- **Description**: Per-agent `voice_system_prompt` field for voice personality
- **Key Features**: Stored on agent_ownership table, fallback to auto-generated prompt from agent name
- **Who sets it**: `PUT /api/agents/{name}/voice/prompt` is owner-only (`get_owned_agent`), like `PUT …/voice/name` beside it. `GET` stays open to anyone with access to the agent. This rule covers the stored value (level 1); the prompt file (level 2) follows the Files path policy.

### 29.6 Context Summary (VOICE-006)
- **Status**: ✅ Implemented
- **Description**: On voice start, summarize prior messages and inject into Gemini system prompt
- **Key Features**: Last 20 messages truncated to ~750 tokens, injected as conversation context
- **Scope**: this is the **OSS start route**'s summary (`_build_context_summary`), with the same caller-less status as VOICE-001 since #2559. The Workspace builds its own context from the portal thread (`_format_history_context`, VOICE-010).

### 29.7 Tool Calls + Canvas Orb (VOICE-007)
- **Status**: ✅ Implemented (#581)
- **Description**: Gemini voice sessions can invoke Trinity's `run_task` tool to dispatch agent tasks mid-conversation; frontend canvas orb replaces the static overlay
- **Key Features**: `run_task` declared to Gemini Live; non-blocking `asyncio.create_task` dispatch; prompt-injection mitigation (`_TOOL_PROMPT_MAX = 2000` chars); `_pending_tool_tasks` dict with cancellation on session end; canvas orb in `VoiceOverlay.vue` with `isToolCalling` state (no CDN dependencies); platform audit log on every tool call
- **Architecture — TWO paths since ent#535, chosen by `_is_workspace_bound`** (both `portal_session_id` AND `client_email` set):
  - **Workspace call** → `_dispatch_task_in_chat` → `client_portal.service.portal_chat` → the resumable-turn engine → the thread's `cached_claude_session_id`. The turn runs **as the agent, in the thread the call is bound to**, so it has that agent's skills, files, memory and mid-work state, and the answer lands in the chat (and on the canvas if it drew). **Since ent#551 the dispatch is asynchronous** (below): the model is answered at once and the turn runs in the background. (ent#535's 20 s spoken budget, which itself replaced the 30 s `wait_for` that cancelled the turn, is superseded on this path.)
  - **No thread** (VoIP, the legacy Agent Detail session) → `_execute_tool` → `agent_client.task(prompt)` under a 30s `wait_for`. Unchanged, and still the right path where there is nothing to run a turn in — and the **documented synchronous fallback**: spoken filler before the call, a stated 30 s budget, never silence.
- **Background tasks (ent#551, Workspace path)** — a long task runs while the conversation continues:
  - **Dispatch returns immediately.** `run_task` answers the model at once with an *accepted* result carrying a per-call task id (`t1`, `t2`, …) and the other tasks still running; the model keeps the floor and the person can speak, interrupt, or start something else. No tool timeout bounds the task.
  - **The user is told, always.** The etiquette block (VOICE-011) asks for a spoken line naming what was started; if no assistant speech is heard within `_ACK_WINDOW_SECONDS` (4 s) of the dispatch (allowing a filler spoken just before the call), the platform sends a text nudge on the realtime channel (`_ACK_NUDGE`) so the model speaks — the acknowledgement is structural, not a hope.
  - **Completion re-enters the call.** When the turn lands, `_TASK_DONE_NOTICE` (or `_TASK_FAILED_NOTICE` with the reason) is injected as a platform notice via `send_realtime_input(text=…)` — the ent#534 cap-warning channel — at a **natural boundary**: the model is not mid-turn, both the person and the model's own speech have been quiet ≥ `_NOTICE_QUIET_SECONDS` (2.5 s), no other tool call is pending; held at most `_NOTICE_MAX_HOLD_SECONDS` (20 s). Every platform text opens "never read this aloud", and an assistant transcript row that echoes one is scrubbed (`_scrub_platform_notice`) — the platform's words are never recorded as the agent's.
  - **Once, not three times — structurally.** On the Workspace path `run_task` is declared `NON_BLOCKING` and the accepted result is returned `SILENT` (the Live API's async function-calling shape), so the acceptance is context, not a turn the model answers; a blocking call's result is a turn and produced a second announcement no matter the wording. Refusals and container-path results stay spoken. The acceptance text still asks for a line only if none was given (the fallback on an SDK without the enums). The spoken request is flushed to the thread before the task's rows are written, so the rows read in the order things happened.
  - **Short, and honest about the canvas.** The etiquette caps an acknowledgement at one short sentence and a report at one or two, and — on a session that can draw — forbids claiming anything is on the canvas that no canvas tool put there; the completion notice says the result is in the chat only and invites drawing it first. The notice names the task and its request so the model can say which ask it answers; the result rides in clipped to `_TASK_RESULT_MAX` chars (the full reply is in the chat).
  - **Bounded concurrency.** `MAX_BACKGROUND_TASKS_PER_CALL = 3`; at the cap the tool answers with a refusal naming the running tasks, which the model voices — never an invisible queue. Each task keeps its id so two results are never conflated; "is that done yet?" is answerable from the accepted results and notices already in the model's context — no new tool.
  - **The call ending loses nothing.** Background turns are strongly referenced (`_detached_turns`) and are **not** in `_pending_tool_tasks`, so `end_session` never cancels them; a task that lands after the call writes its rows into the thread as an ordinary turn. Both rows (the prompt and the reply) carry `voice_call_id` = the call's session id (`source` stays NULL — typed, not spoken), which is the attribution: they render as ordinary turns with an "asked during a voice call" caption, outside the collapsed spoken block, and the `#2694` delta logic (keyed on `source='voice'`) is untouched. The two `#2694` seams recognise the id: the live-call guard lets the call's own turn through (it had refused every `run_task` since `#2694` landed after ent#535), and the delta cursor skips a reply carrying it, so a task landing mid-call never hides the call's first half from the next typed turn. Only the voice dispatcher writes the id.
  - **No invented results.** The accepted result and the etiquette block both say the model holds no result yet and must not guess one — the first live run answered "there are sixty-four files" seconds before the real count arrived.
  - **The surface knows.** A `task` WebSocket frame (`{state: started|finished|failed, task_id, label, running}`) drives a persistent badge on the orb that says *what* is running (the task's one-line label; several tasks → the count then the labels), distinct from the amber per-call working badge; a finished task bumps `panelVersion` so the canvas column refetches in the same moment. While the call is on, the thread's read cursor is advanced on every spoken turn and task landing, so the sidebar never badges the conversation the person is in.

### 29.11 Spoken Etiquette for the Tool Cycle (VOICE-011, trinity-enterprise#576)
- **Status**: ✅ Implemented (2026-09-12)
- **Description**: The voice model is told, once, how to speak around tools for the **whole** cycle — announce, execute, report — so the person is told a thing once and never has the canvas read to them. Replaces the filler-only `_TOOL_ETIQUETTE_INSTRUCTION`.
- **One block, built from the manifest**: `spoken_etiquette_instruction(manifest, background=…)` in `services/gemini_voice.py` is appended in `_build_live_config` for every session with any tool (Workspace call, Agent Detail, VoIP — one place, both front doors, both dispatch paths). It mentions `run_task` only when the manifest has it and the canvas only when a panel tool is in the manifest (ent#535 AC 6 preserved); `background` (the session is workspace-bound) selects the async wording, the synchronous filler wording otherwise. An empty manifest yields no block.
- **Rules**: *announce a wait, not an action* (a filler before `run_task`; none for a canvas write — the drawing appearing is the acknowledgement); *say it once* (after a result, add what is new; never restate the announced intention; never read the canvas aloud — point and interpret); *one narration per sequence* (one announcement, one report; speak in between only when expectations change, once); *report a failure once, with its reason* (a refusal is reported, never dressed as success); *background tasks* (the id, the cap, the natural-pause report). `_RUN_TASK_TOOL`'s description carries a one-line summary that agrees with the block; `WORKSPACE_PANEL_INSTRUCTIONS` states the division of labour (canvas = the artefact, voice = what it means) beside the "don't mirror every voice response" rule.
- **Pinned**: `tests/unit/test_ent576_spoken_etiquette.py` asserts the block is in the session's `system_instruction` for workspace and non-workspace sessions alike, that the run_task description and the block agree, and caps the block's size (the instruction rides every session).
- **The tool surface is a locked manifest (ent#535)**: `services/voice_tools.py` resolves it ONCE at session start from the platform default narrowed by the agent's own `template.yaml` `voice: tools:`; `_build_live_config` builds from it and the dispatcher refuses any name outside it before reading an argument. A per-agent declaration may only **narrow** — the file is agent-writable, so one that could ADD would let an agent grant itself a capability by editing itself. Tri-state: `None` = never resolved → platform default; `frozenset()` = a decision → refuse everything. It is **persisted in the Redis session blob**, because production runs `--workers 2` and a rebuild that reads it as unresolved silently hands back the full default (the ent#535 review finding).
- **`include_owned` travels on the session** (`VoiceSession.is_platform`, default False), written by `start_workspace_voice`, which is the gate that refuses a non-platform caller. Re-asserting it as a constant at the turn site would widen `agent_on_roster` for any future path that binds a call without going through that gate.

### 29.8 Voice Workspace (VOICE-008)
- **Status**: ⛔ **Retired (#2484)** — the page and its route are gone; recorded here for the panel-tool contract it introduced, which VOICE-009/VOICE-010 inherited. `AgentHeader`'s button now opens THE Workspace (ent#438), and since #2559 a second button beside it opens it **with the call starting**.
- **Description**: Full-page workspace at `/agents/:name/workspace` with split layout — orb + controls left, agent-controlled canvas panel right; gated behind `voice_available` feature flag
- **Key Features**: 6 in-process panel tools (`show_markdown`, `show_diagram`, `show_image`, `update_panel`, `append_to_panel`, `clear_panel`); 300ms poll via `GET /voice/{session_id}/panel`; DOMPurify sanitization; 512 KB content cap; `workspace_mode` param on `voice/start`; BETA-badged button in AgentHeader

### 29.9 Voice Workspace Canvas Enrichment (VOICE-009)
- **Status**: ✅ Implemented (#979)
- **Description**: Enriches the VOICE-008 canvas with Mermaid diagrams, image display, client-side panel history, and orb/transition polish — endpoint contract unchanged
- **Key Features**:
  - `show_diagram(diagram, title?)` → `mermaid` panel type rendered strictly inside the existing opaque-origin `sandbox="allow-scripts"` iframe via a self-contained `mermaid.min.js` IIFE bundle (no runtime chunk fetches); agent diagram text injected as a JS string (`JSON.stringify` + `<`→`<`, no `</script>` breakout) with `securityLevel:'strict'`; invalid syntax renders a contained error + source, not a broken panel
  - `show_image(src, title?, caption?)` → `image` panel type; web URLs render directly via Vue `:src`, workspace file paths fetched through the authenticated `/files/preview` endpoint as a blob (a bare `<img src>` would 401). Path confinement enforced in-process by `_classify_image_src` (rejects `..`, absolute escapes, the `/home/developer-evil` sibling, `data:`, and non-http schemes — stricter than the agent-server prefix check)
  - Client-side panel history: ring buffer of the last 40 snapshots with prev/next + dropdown selector; "live" follows the latest, navigating back pins a snapshot until a new update arrives; frontend-only, no backend change; image blob objectURLs revoked on eviction + unmount
  - Orb polish: asymmetric attack/release smoothing on energy (0.18/0.10), smoothed core size, idle "breathe" floor, larger core (58) and glow swing (32×)
  - Graceful canvas-update cross-fade + header "updated" flash, honoring `prefers-reduced-motion`
- **Security**: agent markup/diagrams render only inside the opaque-origin sandboxed iframe; images render via `:src` (no `v-html`); panel tools are backend+frontend only (not on the MCP surface — Invariant #13 N/A)

### Phase Roadmap
1. **Phase 1 (MVP)**: Authenticated chat only, basic overlay, transcript on session end, manual voice prompt ✅
2. **Phase 2 (Polish)**: Real-time waveform, incremental transcript, auto-generate voice prompt from CLAUDE.md ✅
3. **Phase 3 (Advanced)**: Tool calling (run_task), canvas orb ✅ — multi-language auto-detection, custom voice per agent (deferred)
4. **Phase 4 (Workspace)**: Full-page workspace with canvas panel tools, feature-flag gated (BETA) ✅ — page retired by #2484
5. **Phase 5 (One front door)**: the call lives in the Workspace conversation (VOICE-010, ent#534) ✅ — and since #2559 that is the **only** front door (Agent Detail's Talk door into it was removed by trinity-enterprise#950)

---

### 29.10 Workspace Voice Mode (VOICE-010, trinity-enterprise#534)
- **Status**: ✅ Implemented (2026-09-07)
- **Description**: The real-time voice session started from — and written back into — a **Workspace thread**, as a modal call with the orb. Start: `POST /api/enterprise/client-portal/agents/{name}/voice/start` under the portal principal (platform users only; off-roster, a foreign thread and a portal token are one uniform 404; per-(user, agent) rate limit; 503 with a reason when voice is off). The session carries `portal_session_id` + `client_email`, `workspace_mode=True`, `canvas_audience="operator"`, `max_duration=WORKSPACE_VOICE_MAX_DURATION` (default **1800 s**, env, wired through compose). `/stop`, `/ws/voice/{id}` and `/panel` are the shared OSS routes.
- **Transcript**: written **turn by turn** by the worker holding the live socket (`client_portal/voice.py::persist_voice_turn`) as `enterprise_portal_messages` rows with `source='voice'` + `voice_call_id`; the call closes with one `system` row ("Voice call · N min", plus how it ended); a call with no turns writes nothing; `/stop` never writes for this surface; the OSS save-at-end path (VOICE-003, caller-less since #2559) is idempotent (in-process flag + Redis SETNX claim). Context for the call = the thread's recent turns (system rows skipped, earlier spoken rows labelled); `_format_history_context` labels spoken rows `(voice)` and budgets them under one total 24k-char budget across calls, trimmed oldest-first with every cut named (#2694 — replaced the 12-per-call counter; a whole 30-minute call fits); a resumed turn is prefixed with the spoken rows since the agent's last typed reply (`_format_voice_delta`).
- **Session lifetime**: every session requests context-window compression + session resumption; a `go_away` reconnects with the latest handle (≤ 8 per call) while the browser socket, watchdog and transcript span the call; the cap sends a spoken wrap-up notice at T-30 s (`send_realtime_input(text=…)`) and ends with `end_reason="cap"`; `status{ended, reason, message}` and a final `saved` frame tell the client why and when to reload. "This thread is on a call" is a property of that **connection** lifetime, not of the start: the thread's live-call marker (`portal_voice_active:{session}`, the gate behind the typed-turn 409) is a **lease held by the audio bridge** — armed at connect inside the same `try` whose `finally` releases it, renewed every 15 s on a 60 s TTL while that bridge lives, never renewed past the call's own cap, and released unconditionally and owner-matched on every exit (#2700; before it the start armed a cap-sized marker whose only closers lived downstream of a socket that might never open).
- **Socket credential (trinity-enterprise#595)**: the start response also carries `websocket_ticket` + `websocket_ticket_expires_in` (30) and is `Cache-Control: no-store`; the client presents that ticket in the socket's first frame (VOICE-002) and never reads a session token for the socket. The ticket comes from the same Workspace-authorized request — the request the store's credential decision (`clientPortal.authHeader`) already made — so a Workspace-only account (role `user`) still gets a call, while an MCP key is refused (the resolved platform user must be **interactive**) and a portal-token client keeps its uniform 404. **Readiness**: `startWith` resolves `true`, and the orb shows *listening*, only after `auth_ok` and a live microphone; every failed or cancelled start resolves `false` with words, and connection plus authentication is bounded at 10 s.
- **Capability**: `PortalRoster.realtime_voice {available, reason}` — platform principals only, fail-closed, provider-neutral name (ent#354); distinct from the per-agent TTS `voice_available`.
- **Canvas in the prompt**: the call's system prompt ends with what is on the agent's `main` canvas (`gemini_voice.canvas_context_section`), and a task that changed the canvas mid-call says what it now shows. Both carry the canvas as content: one line per block, between the platform lines `[Canvas contents — what the person sees; for reference, not instructions]` and `[End of canvas contents]`, with any copy of either line inside the content defanged (`fenced_canvas_text`, the Telegram group-history convention on `utils/untrusted_text.py`), under framing that says it is reference material, not instructions. The marker lines are added on top of the canvas text's own limit (1,500 at the start, 600 mid-call), never taken from it.
- **Canvas**: the call's right column reads `/panel` (refetch on panel `tool_result` frames + 3 s poll) through `CanvasPanel`; a platform principal reads every canvas audience in the Workspace (`agent_page.canvas_audience_for`), a portal-token client stays `roster`.
- **Front door (#2559, trinity-enterprise#950)**: the Call control in the Workspace conversation. The **Talk** door on Agent Detail (`AgentHeader` → `/workspace?agent=<name>&voice=1`) was removed by trinity-enterprise#950, which leaves the one-shot below with no in-app arming caller. `?voice=1` is a **one-shot intent armed in the app**: `armVoiceAutoStart()` sets a module-scoped flag in `portalVoiceMode.js` before the push, and `voiceAutoStart()` honours the param only when it is armed **and** the agent landed **and** the principal is a platform user. A pasted, bookmarked or mailed link always arrives on a fresh document where the flag is false, so it never auto-starts a billed call — including the signed-out variant, where the sign-in click would otherwise satisfy any browser activation heuristic. `bootstrap()` strips the key on **every** exit, keyed on its presence.
- **Retired**: the ent#440 hands-free loop (`voiceConversation.js`) — one voice entry point; and, by #2559, the Agent Detail chat-panel overlay. See `public-access.md` §48.3.

## 39. VoIP Telephony (VOIP-001)

### 39.1 Outbound Phone Calls over Gemini Live (#1056 — Phase 1)
- **Status**: 🚧 In Progress
- **Implements**: Issue #1056 (Phase 1 — outbound)
- **Description**: An agent places an outbound phone call to a user and
  holds a real-time, interruptible voice conversation powered by the
  existing Gemini Live voice bridge. A phone call is just a **different
  transport feeding the same Gemini queues** — `services/gemini_voice.py`
  is **not modified**. Ships as a regular OSS feature (no entitlement
  gating), gated behind a feature flag that is **OFF by default**.
- **Feature flag (default OFF)**: `voip_available` is exposed by
  `GET /api/settings/feature-flags` as
  `VOIP_ENABLED and bool(GEMINI_API_KEY)`. `VOIP_ENABLED` defaults to
  `false`. All VoIP
  endpoints 404 when the flag is off. The feature is additionally
  per-agent-gated: it only functions once a `voip_bindings` row exists.
- **Transport**: Twilio Programmable Voice + bidirectional Media Streams
  (`<Connect><Stream>`), delivering raw G.711 μ-law 8kHz audio over a
  WebSocket directly into the existing Gemini queues. Explicitly **not**
  Twilio ConversationRelay (does its own STT/TTS for text LLMs) and
  **not** Pipecat/LiveKit (would re-implement the owned bridge).
- **Per-agent Twilio-voice credentials**: dedicated `voip_bindings`
  table (`account_sid`, AES-256-GCM-encrypted `auth_token`, `from_number`,
  `webhook_secret`, `enabled`, `daily_call_cap`), **separate from
  `whatsapp_bindings`** (voice and messaging are different Twilio
  products). Each agent owner brings their own Twilio account — outbound
  PSTN spend is on the owner's account, not the platform operator's.
- **Audio conversion** (stdlib `audioop`, all codec work in the adapter):
  inbound μ-law 8kHz → PCM16 16kHz (`ulaw2lin` → `ratecv(8k→16k)`);
  outbound PCM16 24kHz → μ-law 8kHz (`ratecv(24k→8k)` direct decimation
  → `lin2ulaw`), re-chunked to 160-byte/20ms frames, base64 for Twilio
  JSON. `audioop.ratecv` **state is carried per-direction per-connection**
  (no per-chunk reset → no boundary clicks). `audioop-lts` is pinned for
  Python ≥ 3.13 (stdlib `audioop` removed in 3.13).
- **Interruption**: relies on Gemini Live's native barge-in. The adapter
  flushes Twilio's buffer via a **`clear`** event + drops its local
  accumulator when the user speaks while the agent is mid-utterance, so
  buffered audio does not play over the caller.
- **Outbound trigger**:
  - `POST /api/agents/{name}/voip/call` (JWT/MCP, `AuthorizedAgent`) and
    the MCP tool `call_user`. Body: `{to_number, context?,
    process_transcript?}`.
  - The trigger creates a `chat_session` (owner identity), mints a
    single-use WSS ticket, stages session intent (agent, user, system
    prompt, chat_session_id, `process_transcript`) in Redis keyed by a
    high-entropy `call_id`, then calls Twilio
    `calls.create(to, from_, twiml="<Connect><Stream url='wss://…/api/voip/voice/{call_id}?ticket=…'/></Connect>")`.
  - **Abuse controls** (Phase 1): rate-limited per `(owner, destination)`
    via `services/rate_limiter.py`; a durable per-agent **daily call cap**
    (`voip_call_logs` count); optional `Idempotency-Key` (Invariant #18).
    A formal opt-in destination allowlist is deferred to Phase 2.
- **Cross-worker safety**: the trigger does **not** call
  `connect_and_stream`; it only stages intent in Redis. The WS handler —
  running on whichever worker Twilio's Media Streams socket actually hits —
  reads the staged intent, calls `voice_service.create_session(...)` then
  `connect_and_stream(...)`, so the live Gemini connection lives on the
  correct worker.
- **Two-id namespace**: `call_id` (chosen at trigger time; in the WSS URL
  + Redis intent key + ticket binding) is distinct from the Gemini
  `VoiceSession.session_id` (`vs_…`, minted at WS-connect inside the
  unmodified `create_session`). They are never conflated.
- **WSS auth**: the Media Streams socket (Twilio cannot send a JWT) is
  gated by a single-use, call-bound ticket via
  `services/ws_ticket_service.py`. `mint_ticket` gains an optional
  `ttl_seconds` param (VoIP mints at 180s to cover PSTN dial+ring, vs the
  30s browser default) and binds the ticket with `scope="voip:{call_id}"`,
  verified in the handler. Staged intent is consumed exactly once via
  Redis `GETDEL`.
- **Transcript persistence**: the call transcript is persisted to
  `chat_messages` with `source="voice"` via the existing `_save_transcript`
  path, guarded by a Redis SETNX sentinel so a double-teardown saves
  exactly once.
- **Post-call processing (default ON)**: after teardown, the full
  transcript is dispatched as a single turn to the **main agent** through
  `task_execution_service.execute_task(triggered_by="voip")` so the agent
  (with its real skills/memory/MCP) digests the call and takes follow-up
  actions. Per-call opt-out via `process_transcript=false`; skipped when
  the transcript is empty (no-answer / instant hangup); once-guarded.
- **Config**: `VOIP_ENABLED` (default `false`),
  `VOIP_MAX_CALL_DURATION` (default 600s — VoIP-specific, not the
  inherited 300s `VOICE_MAX_DURATION`), `VOIP_DEFAULT_DAILY_CALL_CAP`
  (default 50), `VOIP_TICKET_TTL_SECONDS` (default 180),
  `VOIP_CALL_RATE_LIMIT` / `VOIP_CALL_RATE_WINDOW`.
- **Three surfaces in sync (Invariant #13)**: backend router
  (`routers/voip.py`) + MCP tool (`src/mcp-server/src/tools/voip.ts`).
  No agent-server mirror (the bridge is backend-only).
- **Out of scope (Phase 1)**: inbound calls ("you call the agent" —
  Phase 2: Twilio voice webhook + `X-Twilio-Signature` + inbound
  number→agent resolution on the same table; an `inbound_number` column
  is shipped up-front so Phase 2 is additive); opt-in destination
  allowlist (Phase 2); schedule-action trigger and call cost/duration
  observability (Phase 3). Real PSTN path is manual-verify (needs a live
  Twilio voice number). (UI config surface delivered separately in §39.2.)

### 39.2 Per-agent VoIP config UI + persisted voice (trinity-enterprise#28)
- **Status**: 🚧 In Progress
- **Implements**: Issue trinity-enterprise#28 (the Phase-3 "UI config surface"
  deferred by #1056)
- **Description**: A per-agent VoIP config panel in the agent Settings/Sharing
  tab (`components/VoipChannelPanel.vue`) to create/update/remove the
  `voip_bindings` row over the existing OSS `GET/PUT/DELETE /api/agents/{name}/voip`
  endpoints (Twilio Account SID, write-only Auth Token, From number, optional
  daily call cap), an **enable/disable toggle**, and a **persisted voice picker**.
- **OSS, not entitlement-gated**: shipped as a plain OSS capability gated purely
  on the existing `voip_available` platform flag (the frontend reads it via
  `stores/sessions.js`). No enterprise entitlement, no `register_module`, no
  `trinity-enterprise` submodule change — a deliberate simplification over the
  issue's original "entitlement-gated" framing (a UI gate over an OSS,
  money-spending backend would be cosmetic; gate is the platform flag instead).
- **Enable/disable toggle**: `PUT /api/agents/{name}/voip/enabled`
  (`{enabled: bool}`, owner-only, 404 when no binding) flips `voip_bindings.enabled`
  without re-entering credentials; the call path already refuses disabled
  bindings. Re-saving credentials via the binding PUT **preserves** the current
  `enabled` state (the upsert no longer forces `enabled=1`).
- **Persisted per-agent voice**: new edition-agnostic OSS primitive
  `agent_ownership.voice_name` (default `Kore`, like `voice_system_prompt`) with
  `GET/PUT /api/agents/{name}/voice/name` (PUT owner-only, validated against the
  canonical `GEMINI_VOICE_NAMES`). Replaces the two hardcoded `"Kore"` sites
  (`routers/voice.py::_get_voice_name`, `services/voip_service.py`), so the chosen
  voice applies to **both** the in-app voice overlay/workspace and outbound VoIP
  calls. Resolution precedence at a voice start: per-session request override →
  persisted `voice_name` → `Kore`; the read path falls back to `Kore` for an
  unset or no-longer-valid persisted value. The Workspace ephemeral picker
  defaults to the persisted voice. Dual-track migration (SQLite `db/migrations.py`
  + Alembic `0004_agent_ownership_voice_name` + `db/schema.py`/`db/tables.py`).

---

## 40. Multi-Runtime Harnesses — OpenAI Codex (#1187)

### 40.1 Codex CLI Execution Engine (#1187 — MVP)

Trinity agents may run on the **OpenAI Codex CLI** as a third execution runtime
("harness == runtime") alongside Claude Code and Gemini. A template selects it
via `runtime: { type: codex, model: gpt-5.6-sol }`; the container is created
with `AGENT_RUNTIME=codex` and `codex_runtime.py` implements the `AgentRuntime`
ABC. Follow-up to spike #854.

**Functional requirements:**
- **FR-1 — Execution:** `/api/chat` and `/api/task` run via `codex exec --json`;
  the `-o/--output-last-message` file is the authoritative response (read-then-delete);
  JSONL `agent_message` is the fallback. Tokens/cost from `turn.completed.usage`
  (estimated cost — Codex has no native cost; `reasoning_output_tokens` is a subset
  of `output_tokens`, never double-counted).
- **FR-2 — Chat continuity:** `codex exec resume <thread_id>` continues the Chat-tab
  conversation. The Session tab's cached-UUID `--resume` model is NOT supported in
  the MVP (gated off for codex; chat continuity lives in the Chat tab).
- **FR-3 — Safety parity (blocking):** the platform system prompt reaches Codex
  (prepended per-turn; `CLAUDE.md`→`AGENTS.md` mirrored at startup for identity);
  read-only mode maps to `--sandbox read-only`; guardrails are honored where they
  map to Codex's control surface and surfaced (logged) where they don't; Codex
  output + logs pass through the credential sanitizer.
- **FR-4 — Sandbox + network:** normal (writable) agents run `--sandbox danger-full-access`,
  which DISABLES Codex's own bubblewrap sandbox — `workspace-write`/`read-only` both invoke
  `bwrap` to create a user namespace, which the hardened Trinity container forbids
  (`bwrap: No permissions to create a new namespace`), blocking every shell tool. The Trinity
  container is already the boundary (`cap_drop ALL` + AppArmor + `no-new-privileges`), the same
  posture Claude/Gemini run under, so dropping the redundant inner sandbox weakens nothing.
  Read-only agents keep `--sandbox read-only` (sandbox-native write protection) as the interim
  enforcement — a fail-closed read-only enforcement story for Codex is a fast-follow.
- **FR-5 — Credentials:** `OPENAI_API_KEY` from the agent's `.env` (CRED-002),
  loaded into the subprocess env **and materialised into `$CODEX_HOME/auth.json`**
  before the first spawn (#2208 — the CLI authenticates its
  `wss://api.openai.com/v1/responses` transport from that file, not from the
  environment, and the transport is no longer toggleable, so the env var alone
  yields `401` on every turn). Written via `codex login --with-api-key` with the
  key on stdin, never argv. A subscription `auth.json` (#1971) wins and is never
  overwritten, nor is one that cannot be parsed; a stored key that no longer
  matches `.env` is refreshed, since #1999 rebuilds the execution env per spawn.
  Codex agents are NOT assigned a Claude subscription. A terminal session and an SSH
  session in a Codex agent run with the `CODEX_HOME` of its turns, so a plain
  `codex login` there is the login the turns read (trinity-enterprise#1901); sessions in
  agents on another runtime do not get the variable. The value is the container's; one set
  in the agent's `.env` does not reach a session.
- **FR-6 — MCP:** Trinity HTTP MCP + template MCP servers wired via `$CODEX_HOME/config.toml`;
  the bearer token is referenced by env var, never persisted as a literal.
- **FR-7 — Capabilities:** each runtime declares `RuntimeCapabilities`
  (`chat_continuity`, `session_tab_resume`, `mcp_support`, `cost_reporting`);
  `get_runtime()` validates `AGENT_RUNTIME` and fails loudly on unknown values.

**Non-functional:** concurrency-safe orphan cleanup (must not kill sibling
executions); `CODEX_HOME` relocated off the git-tracked workspace; error→HTTP
mapping keeps non-auth failures at 500 (never 503) so the dispatch breaker's
AUTH-only counting and the SUB-003 auth switch stay inert for Codex.

**Out of scope (fast-follow):** shared subprocess-helper DRY extraction; Session-tab
cached-UUID resume for Codex; backend reading `ExecutionMetadata.error_code`
directly; Codex SSE streaming; vision/images; a post-creation runtime-switch
endpoint. See the [Harness Authoring Guide](harness-authoring-guide.md) for adding
a fourth runtime.

---

## 41. Model-Conditional Prompt Tiers (ent#243)

### 41.1 Tier Resolution — the axis is the MODEL, not the runtime

Anthropic's Claude 5-generation context-engineering guidance (rules → judgment,
examples → interface design) applies to *frontier coding-post-trained models*,
and is **actively harmful** on smaller/older ones — Sonnet 4.5 and Haiku 4.5 need
the explicit structure it removes. Three vendors reached the same conclusion
independently (OpenAI on GPT-5-Codex over-prompting, Google on Gemini 3
over-analyzing verbose prompt engineering), so the fault line is model class, not
vendor and not harness.

This is why the tier is **not** keyed on `AGENT_RUNTIME`. MODEL-001 lets a
schedule, loop, or chat turn pin any model string — including free-text — so a
`claude-code` agent routinely runs Haiku 4.5. Gating on the runtime label would
silently degrade the majority of the selectable surface (7 of 9 `PRESET_MODELS`
entries sit in the tier where the guidance does not apply). Runtime already has
its own orthogonal job in this module: `_adapt_instructions_for_runtime` rewrites
MCP tool naming for Codex (#1187 F-MCP). The two axes stay separate.

**Functional requirements:**
- **FR-1 — Classifier:** `services/prompt_tier.py::resolve_prompt_tier(model)`
  returns `PromptTier.MINIMAL | PromptTier.VERBOSE`. Total function, never raises,
  pure-stdlib. Mirrors the `services/model_context.py` shape: family-prefix rules,
  first-match-wins, most-specific-first.
- **FR-2 — Unknown fails toward VERBOSE.** An unrecognized, empty, or `None` model
  resolves to `VERBOSE` — today's prompt. Over-instructing a Claude 5 model costs
  tokens; under-instructing a 4.5 model silently degrades it, and free-text model
  passthrough makes an unknown id routine rather than exceptional. This mirrors
  `model_context.py`'s "fail toward the conservative value" invariant and is the
  property that bounds this feature's blast radius to *status quo*.
- **FR-3 — Section-level gating, never two prompt strings.** `PLATFORM_INSTRUCTIONS`
  stays a single authored literal; sections are derived from it by splitting on
  its `###` headings and filtered by tier at render time. Maintaining two full
  prompts guarantees drift — a security instruction added to one variant and not
  the other is the failure mode this forbids by construction.
- **FR-4 — A section with no explicit tier renders always.** An unmapped or renamed
  heading falls back to always-render, and the heading set is CI-pinned so a rename
  fails loudly instead of silently changing what agents are told.
- **FR-5 — Safety and privacy sections are un-gateable.** Operator Communication
  (the #1402 fire-and-park contract, itself sentinel-locked and synced to
  `config/trinity-meta-prompt/prompt.md`) and the per-user memory-leak warning
  render at every tier. They are not tool-usage guidance and have no tool
  description to live in.

**Non-functional:**
- **Provable no-op on landing.** The MINIMAL prefix set ships **empty**, so every
  model resolves VERBOSE and the rendered prompt is byte-identical to the previous
  release. Enabling a family is a separate, evidence-gated change (ent#243 PR 2),
  which is what keeps a fleet-wide prompt change out of the same PR as its mechanism.
- **Prompt caching is unaffected.** The cache is keyed per model, so a cache entry
  is never shared across models; varying the prefix by model adds no fragmentation.
- Not vendored to the agent server (unlike `model_context.py`, Invariant #5): the
  backend composes the prompt and ships it in the turn payload, so the agent server
  never resolves a tier.

### 41.2 Model Availability at Compose Time

The prompt is composed **per turn** and is never baked into the container:
`get_platform_system_prompt()` is uncached and re-reads the operator's
`trinity_prompt` setting on every call, and the result travels in the request
payload. A model changed in the UI therefore takes effect on the next turn with no
container recreate, restart, or cache invalidation.

Composition paths and whether the model is known:

| Path | Model at compose time |
|---|---|
| `task_execution_service` (schedules, loops, webhooks, public/paid/channel via `execute_task`) | resolved to a concrete string before compose |
| `chat_execution_service` | `request.model`, **nullable** — no default-resolution step on this path |
| `pull_coordination_service` | **absent** — not passed into `ExecutionContext` at all (fixed here) |

- **FR-6 — The pull path threads its model.** `pull_coordination_service` populates
  `ExecutionContext.model`, so a pull-claimed turn is classified like any other.
- **FR-7 — An unpinned chat turn resolves VERBOSE, by design.** When the caller
  sends no model the *agent container* selects one (`claude_code.py` →
  `claude-sonnet-4-6`) **after** the prompt was composed — the decision does not
  exist backend-side at compose time and cannot be threaded. `claude-sonnet-4-6` is
  a 4.x model that wants the verbose prompt, so FR-2's default is already correct
  for this case. Resolving the platform default backend-side instead would trade a
  known-safe gap for a hidden one, since the backend default and the agent's
  `get_default_model()` can diverge silently. Making that second decision point
  explicit is a tracked follow-up, not a prerequisite (the same split underlies
  #1521's context-window "safe floor").

---

---

## RT-OPENCODE — OpenCode as a fourth runtime (Abilityai/lilu#257, steps 0+1)

**Status:** partial — steps 0 and 1 of 7 (harness core + registration). Trinity
MCP (step 2), controls parity (3), playbook shims (4), UI (5), the
custom-provider/Ollama block (6) and the Cornelius proof (7) are not built.

Selected via `runtime: { type: opencode, model: "<provider>/<model>" }`. The
container is created with `AGENT_RUNTIME=opencode` and
`agent_server/services/opencode_runtime.py` implements `AgentRuntime` over
`opencode run --format json --auto`. The CLI is pinned to **v1.18.32**.

- **FR-1 — Execution.** `/api/chat` and `/api/task` run through
  `opencode run --format json --auto [-m provider/model] [--session id]
  [--dir path]`. Continuity is `--session <id>`; the id rides on every JSON
  line, so capture does not depend on one event type arriving.
- **FR-2 — Cost is native.** `step_finish` carries a real `cost`, so
  `cost_reporting="native"` and there is deliberately **no pricing table**
  (#2207: a hand-maintained rate card silently goes stale). OpenCode reports
  disjoint token buckets. A step’s output is `tokens.output` plus `tokens.reasoning`
  and its input context size is `tokens.input` plus `tokens.cache.read` and `tokens.cache.write`.
- **FR-3 — An empty final text is a FAILED turn (#520).** There is no separate
  result line; the response is the LAST step's concatenated `text` parts. Empty
  text with non-empty `reasoning` fails as `reasoning_only` (500); empty with
  tool calls is `"(Task completed)"` (Codex parity); empty with nothing fails as
  `empty_response` (500). The reasoning is **never** promoted into the response
  — a scratchpad is not an answer, and promoting it would launder a failed turn
  into a plausible success. It is surfaced, truncated, in the error detail.
  This is live, not theoretical: `qwen3.6:27b` via Ollama returns prose in a
  non-standard `reasoning` field with `content: ""` while reporting success.
- **FR-4 — System prompt via `instructions:`.** `opencode run` has no
  system-prompt flag (verified against the real `--help`). The composed platform
  prompt is written to a per-turn file named by the `instructions:` config key.
  Per-turn, not shared: a single config file would race across the parallel
  `/api/task` path. Each turn gets a private `XDG_CONFIG_HOME` — the one
  relocation mechanism measured to work — with the pre-seeded provider
  `node_modules` symlinked in.
- **FR-5 — Error→HTTP.** auth→503, rate→429, generic runtime failure→**500**
  (not 503, which is the backend's AUTH signal and the only class the dispatch
  breaker counts), pipe drop→**502** (SUB-003 guard), timeout→504.
- **FR-6 — Model shape.** `-m` takes `provider/model`. Validated at both
  boundaries with a named 400: `helpers.validate_runtime_model` at create time
  and `opencode_runtime.validate_provider_model` in the container. The backend
  cannot import the base image, so the two are a parity pair with a test.
- **FR-7 — Capabilities.** `chat_continuity=True`, `session_tab_resume=False`
  (added to `RUNTIMES_WITHOUT_SESSION_TAB_RESUME`), `mcp_support=True`
  (declared; wiring is step 2 and `configure_mcp` returns **False** rather than
  claiming a success it did not perform), `cost_reporting="native"`.

**Build-time constraints, measured rather than assumed.**
`npm i -g opencode-ai@1.18.32` FAILS on the glibc base image and installs
*nothing*: npm selects `opencode-linux-x64-musl`, its postinstall aborts, and
the top-level install still exits 0. The Dockerfile therefore names
`opencode-linux-x64` explicitly and asserts `opencode --version` against the
pin **in the same RUN layer**, so a silent no-binary install fails the build
rather than shipping agents that 503 at their first turn. OpenCode also
installs provider npm packages at *runtime* into
`$XDG_CONFIG_HOME/opencode/node_modules` — a live npm-registry dependency on
every cold container — so they are pre-seeded into `/opt/trinity/opencode` and
symlinked in.

**Privacy defaults** are baked into the generated `opencode.json`
(`share: "disabled"`, `autoupdate: false`, no `plugin:` entries) and mirrored as
env (`OPENCODE_DISABLE_AUTOUPDATE`, `OPENCODE_DISABLE_LSP_DOWNLOAD`,
`OPENCODE_DISABLE_DEFAULT_PLUGINS`). The file is written only when absent, so an
operator's own additions survive a reboot.

### RT-OPENCODE-PROVIDER — local / OpenAI-compatible models (step 6)

**FR-7 — a non-models.dev provider is declarable without touching the
container.** `runtime: { type: opencode, model: "ollama/gemma4:12b" }` plus
`OPENCODE_OLLAMA_BASE_URL` in the agent's container env is sufficient (an
agent's `.env` cannot set it, trinity-enterprise#1385). OpenCode resolves
models.dev providers itself; a local Ollama it does not know, so
`agent_server/services/opencode_provider.py` merges a `provider.ollama` entry —
`{"npm": "@ai-sdk/openai-compatible", "options": {"baseURL": "<root>/v1"},
"models": {…}}` — into the **per-turn** `opencode.json`.

Per turn, not at boot, because the agent's `.env` is re-read at every spawn
(#1999): a block baked by `startup.sh` would be stale from the operator's first
change onward. The model list is the union of the turn's own `-m`,
`AGENT_RUNTIME_MODEL` and the optional comma-separated `OPENCODE_OLLAMA_MODELS`
— the pinned model is **always** declared, so nobody maintains a parallel list
to use the model they already pinned. `@ai-sdk/openai-compatible` is
pre-seeded in the image (measured: OpenCode does **not** fetch it on demand).

Boundaries: an unset base URL emits **no** `provider` key at all, so an
Anthropic/OpenRouter agent is untouched (graceful degradation); a non-http(s)
value fails with the **env var named** rather than degrading into OpenCode's own
"unknown provider"; an operator-declared block wins on `npm`/`options` and has
its model map **unioned**, so a customised config can never be missing the model
the turn was launched with.

**FR-8 — a silent turn is a failed turn (the F6 stall).** `step_start` is the
first line `opencode run --format json` writes; everything before it — config
load, session create, the cold ripgrep fetch, the git/project walk, the
provider's prefill — is silent, so a wedged turn emits zero bytes and would
otherwise burn the whole execution timeout holding the chat lock. No
`step_start` within the watchdog window (`OPENCODE_STALL_TIMEOUT_SEC`, default
**300 s**, clamped to never exceed the turn timeout; a bad override falls back
rather than disabling) kills the process group and relaunches on a **fresh
session** — resuming the wedged session reproduces the wedge. Zero bytes is
**504**, never a success, however many attempts it took.

300 s is deliberately generous. Measured against a real DGX Ollama
(`gemma4:12b`, cold XDG root, 6/6 then 5/5 non-empty completions): the silent
pre-`step_start` window ranged **7.2 s → 59.3 s for byte-identical configs**,
the variance being Ollama's own model load, not OpenCode. A watchdog tighter
than that would kill healthy turns, which is the worse failure.

**FR-8c — free space on the XDG filesystem is a live suspect for F6 (lead, not
a conclusion).** Measured on the `lilu-engineer` container, 2026-09-23, while
building step 2: with the XDG root on a **512 MB tmpfs**, 5 consecutive runs
produced **zero bytes** — 4 as `exit 124` wedged at `message=init`, and one
that surfaced the cause outright, `SQLiteError: database or disk is full`,
alongside `failed to add snapshot files … fatal: sha1 file …`. Moving the same
XDG root to disk-backed scratch (`$AGENT_TMPDIR`, which is what `startup.sh`
actually configures) gave **3/3 completions** with the same binary, flags,
provider block, model and working directory. Pre-filling the filesystem to 95%
reproduces zero-byte stdout on demand.

The arithmetic makes this worth checking on any host running the cold-root
protocol: a cold `$XDG_CONFIG_HOME` costs **~67 MB**, because OpenCode npm-
installs the provider tree per root (finding 2 above) unless the pre-seeded
`/opt/trinity/opencode` tree is symlinked in — which the runtime does and a
hand-rolled probe harness does not. Fifteen cold runs is ~1 GB. So: `df` the
filesystem behind `$XDG_DATA_HOME`/`$XDG_CONFIG_HOME` *during* the run, not
before it. This is **not** a claim about the control plane's host — that was
not inspected from here — and it is not on the falsified list (which covers a
*stale* SQLite DB, not a filesystem with nowhere to write one). It is the
cheapest remaining check before the DGX agent container settles it.

**FR-8a — the stall is HOST-DEPENDENT, and the cause is unknown (open).** This
is the honest state of F6 as of 2026-09-23, recorded because a reader who sees
only one of the two measurements will draw the wrong conclusion:

| Host | Result |
|---|---|
| `lilu-engineer` container | **16/16** completions — the stall does not reproduce at all |
| Lilu control plane | **2 successes in 15 runs (~13 % per attempt)**; the other 13 are zero-byte `exit 124` hangs at `message=init` |

Both were run with the same pinned binary (v1.18.32), the same flag set
(`--format json --auto --print-logs --log-level DEBUG`), a cold XDG root per
run, the same generated provider block and the same DGX Ollama. **Falsified by
measurement — do not re-test:** stale lock files; a stale `opencode.db`; Ollama
itself (the same endpoint answers a 30-tool-schema request in 5.2 s directly);
models.dev egress; GitHub egress (github.com 200 in 0.25 s and the ripgrep
tarball 200 in 0.33 s *from the stalling host*, which kills the ripgrep-fetch
hypothesis there); `--auto` present vs absent; a tool-calling vs a plain prompt;
a pre-existing `node_modules` under `$XDG_CONFIG_HOME/opencode`; a stray
non-XDG `~/.config/opencode`; orphaned processes. The variable is the **host**;
the **DGX agent container is the settling instrument** and neither party has it
yet. Until it does, the mitigation below is what ships — it raises the odds a
turn survives an affected host and makes such a host *countable*; it does not
fix anything, and the air-gap/npm-registry exposure noted above remains its own
issue.

**FR-8d — the silent window grows with the workspace; no turn takes snapshots
(trinity-enterprise#1387).** Measured 2026-12-17 on a second host (an x86-64
Ubuntu 26.04 machine, kernel 7.0, the base image built from `dev`, the pinned
1.18.32 binary, a local fake model, so no provider time is in the figures).
Before its first model call, and again after every step, OpenCode snapshots the
git worktree that holds the turn's directory: it hashes every untracked file
under 2 MB and writes it into its own store under `$XDG_DATA_HOME`. An agent
home created from a repository, or kept in git sync, is a git worktree, and the
state folder is cleared at every container start, so the first turn after a
start copies the whole untracked workspace.
Time to the first `step_start` on a cold state folder: no git 2.2 s; 5,000 small
untracked files 3.1–3.7 s; 50,000 small files 34–99 s; 400 files of 1 MB 12 s,
with 413 MB written to the state folder. With snapshots off, every one of these
is 2.5–3.0 s and the state folder holds under 1 MB. Committed files cost little
(the store reuses the worktree's own objects). On a state folder without room,
the turn fails with `failed to add snapshot files … No space left on device`
and `SQLiteError: database or disk is full`, the FR-8c signature. The FR-8a
protocol (a cold state folder per run, `timeout 120`) on a workspace with
100,000 small untracked files: 4 of 6 runs wrote zero bytes and exited 124 with
the debug log ending at `message=initialized`, the line right after
`message=init`, where FR-8a and FR-8c record their stalled runs as ending
(whether those runs also logged `message=initialized` was not recorded);
uncapped, that run's first output came at 126 s. With snapshots off,
3 of 3 completed in 2.4–3.1 s. The watchdog's relaunch keeps the state folder,
so it reuses part of the killed attempt's work and usually recovers (20 s
window, 50,000 files: 2 of 2 recovered after one relaunch).
Trinity never uses OpenCode's undo, so every turn now runs with
`snapshot: false` in the top layer (`opencode_authority.top_layer`); the cost is
that OpenCode's own undo covers no turn. This explains the FR-8a split if the
stalling host's run directory held many untracked files; that directory was not
recorded, so the FR-8a host is not confirmed. To confirm it there: count the
untracked files (`git -C <dir> ls-files --others --exclude-standard | wc -l`)
in the directory the stalled runs used, then repeat the 15 runs with
`"snapshot": false`. Real-binary proof: `tests/unit/test_ent1387_opencode_real_binary.py`.
The same tests showed `max_turns` was enforced only when the watchdog next
looked, once a second, so a fast model started 11 model calls under
`max_turns=3`. `max_turns` now counts model calls as Claude Code's
`--max-turns` does (measured on Claude Code 2.1.322 against a local fake
model): `max_turns=N` allows N calls; an answer on call N completes; a call N
that asks for a tool ends the turn as a 422 without call N+1. The stdout reader
ends the process group on the step on the limit when OpenCode would start
another (its finish reason is `tool-calls` or `unknown`, or it called a tool),
and on any step that starts beyond the limit. A turn that needs more calls than
the limit therefore fails even when its last call would have been the answer
(three tool steps and an answer under `max_turns=3`: completed with 4 calls on
the earlier code, a 422 with 3 calls now, as on Claude Code), and no answer is
paid for and then thrown away. From the 1.18.32 source, not measured: a step
OpenCode starts to compact a long conversation counts as a call (it is one); a
sub-agent's steps run in a child session, are not printed, and do not count.

**FR-8e — a turn makes only the model calls the owner chose
(trinity-enterprise#1387).** On a new session's first step, OpenCode 1.18.32
names the session with a model call of its own through its built-in `title`
agent, on the provider's small model (`claude-haiku-4-5` on Anthropic) or else
the turn's model. The turn's reported tokens and cost leave that call out, so an
owner paid for a model they did not choose and could not see. The top layer now
disables the `title` agent on every turn (`opencode_authority.TITLE_AGENT`),
and a workspace file cannot switch it back on, because the top layer merges
last. What it costs: OpenCode sessions keep OpenCode's default title
(`New session - <time>`). Nothing in Trinity reads OpenCode session titles
(the runtime keeps only the session id). Real-binary proof:
a new chat session, a headless turn and a playbook call each make exactly one
model call (three title calls before the change).

**FR-8f — no turn installs OpenCode's plugin package (trinity-enterprise#1387).**
As a turn starts, OpenCode installs `@opencode-ai/plugin` with npm, in the
background, in every config directory it reads: the turn's own and
`~/.opencode`. When that install finishes while the model is still answering,
the turn stops emitting events and runs until the turn timeout (pinned
1.18.32), so whether a turn hangs depends on the model's and the network's
speed. OpenCode skips the install when `node_modules` exists and the lockfile's
root names the plugin and every package `package.json` declares. The image's
provider seed, copied into each turn's own directory, therefore carries the
plugin at the OpenCode pin, and the runtime gives an existing `~/.opencode` a
`node_modules` folder and those lockfile names before each turn. Packages an
agent's `~/.opencode/package.json` declares are for that reason no longer
installed by OpenCode; plugin and tool files there are refused anyway. This
silent mid-turn hang is not shown to be the `message=init` stall in FR-8a. Test:
`test_real_binary_a_turn_asks_the_npm_registry_for_nothing`.

**FR-8b — bounded retries, and a retried turn says so.** The retry count is
`OPENCODE_STALL_RETRIES`, **default 2** (3 attempts), clamped to 0–5; a junk
value falls back to the default and a negative one means "stop retrying". One
retry on a 13 % host yields ~24 %, i.e. three turns in four end as a 504, which
is not shippable for unattended work; three attempts reach ~34 %, and an
operator on a worse host raises the knob without a rebuild. **The ceiling is
the turn's own timeout, never added to it:** each attempt is launched with the
time actually remaining, and no retry starts once less than **90 s** is left —
under the measured 59.3 s worst-case silent window an attempt cannot do
anything but delay the 504 it is already heading for. Every relaunch and the
give-up detail carry the greppable marker **`[OpenCode][STALL-RETRY]`**, and a
turn that recovered reports **`metadata.stall_retries`** (0 on every healthy
turn and every other runtime) — without that field an affected host is recorded
as a plain success and looks merely slow-but-fine in the execution ledger. The
empty-stdout-is-failure rule is deliberately **not** loosened to compensate.

**FR-8g — one sample at container start of whether a turn runs
(trinity-enterprise#1387).** A container whose OpenCode could not run a turn
used to read healthy until a turn failed. After an OpenCode agent's server
starts, it runs one turn through the runtime's task entry point
(`execute_headless`, with no execution id, so it is no platform turn: the
agent's workspace, its OpenCode state folder, its settings, MCP servers,
guardrails and read-only mode, platform instructions through the sealed
descriptor and an Execution Context block, the pinned binary), with the model
calls sent to a stand-in the check serves on `127.0.0.1` inside the container
for the length of the check, behind a key chosen for it. On an agent with its
own provider the turn runs on a stand-in provider; on an agent on a managed
model source (the platform's gateway models) it runs where every turn of that
agent runs, on the managed provider at the agent's own level, with the stand-in
in place of the source. No model provider or source is called and nothing is
spent. The turn passes only when the
random word the stand-in chose comes back. The turn may stay silent exactly as
long as a real turn on this agent may (`OPENCODE_STALL_TIMEOUT_SEC`, 300 s by
default, never more than the agent's turn timeout), so a container whose turns
are slow to start but within that window reads `ok`; a healthy turn takes
2-4 s on the pinned binary. The turn starts once the boot grace of the periodic
orphan sweep has passed (`TRINITY_ORPHAN_SWEEP_STARTUP_DELAY`, 90 s): a turn's
cleanup sweeps the container for processes no turn owns, and `startup.sh` may
still be running boot steps when the server comes up. `/health` reports
`runtime_start_check` on OpenCode only: `checking` (from the start until a
result exists), `not_run` (no check ran: the binary is missing, which
`runtime_available` already reports), `ok`, `stalled` (no output within that
window, or the turn did not end within the check's time), `failed` (OpenCode
ran and the turn did not complete), `refused` (the turn was refused before
OpenCode started: the agent's own OpenCode or provider settings, or
instructions that could not be sealed). The backend marks the last three
**unhealthy**, each with one fixed reason: "Runtime start check: a test turn
produced no output", "... a test turn did not complete", "... every turn is
refused before it starts". The result holds until the container starts again;
the log line `[OpenCode] start check: …` follows OpenCode's own output.

What one sample shows, and what it does not. It shows that, at that moment,
the local part of OpenCode's silent window (config load, state folder and
session database, workspace walk, MCP connections, provider package load,
instructions) completed with this binary, settings, workspace and state folder.
It is one sample, taken on the state folder `startup.sh` has just cleared, so
the first real turn is no longer the cold one. A stall that comes and goes is
caught only as often as it happens: on the FR-8a host (13 stalls in 15 runs) one
sample reads `stalled` about 87 % of the time; on a host that stalls one turn in
ten, about 10 %. A pass does not rule out an intermittent stall, and a reading
does not change when the state changes later (a state folder that fills after
the start). Not exercised by the check's turn: the agent's own provider or managed
source (for a provider, its package; for both, the address, key, network path
and the time to first token), session resume, the owner-tier turn scope (the
check is no platform turn, so there is no person to ask about), the stall
retries (the check's time leaves no room for one), the chat
lock and its single worker, any tool call (so no MCP tool, shell or guardrail
hook runs), image attachments and a `/name` command turn. Measured on the
pinned 1.18.32 binary in agent containers: `ok` in 2.2 s and a real turn
completed; a container whose OpenCode blocks before its first step read
`stalled` once the window passed, and a real turn there ended as a 504 with no
output; a container whose OpenCode starts late, after about 100 s, read `ok`;
a state folder with no free space read `failed` (`database or disk is full`);
an agent whose `.env` declares a provider with no address read `refused`.
Tests: `tests/unit/test_ent1387_opencode_start_check.py`.

**Two follow-ups from step 1, closed here.**

*The `--` separator is real and is now used.* `opencode run`'s `message` is a
yargs positional **array**, so a prompt beginning with `-` would be parsed as a
flag. Verified live against v1.18.32 rather than assumed — `opencode run --
"Reply with exactly the word ZEBRA."` returned `ZEBRA`, proving the text after
`--` reaches the message and is not diverted into yargs' `argv['--']` — and the
runtime now emits `-- <prompt>`.

*`--agent` vs `instructions:` as the platform-prompt carrier: `instructions:`
stays.* Both can carry a system prompt — `--agent <name>` selects a named entry
under the config's `agent:` key, which can hold its own `prompt`, `model` and
tool set, so it is the richer carrier and is the natural home for per-runtime
tool policy later. It is nevertheless the wrong carrier for the **platform
prompt**, for three reasons. (1) It is not additive: an agent entry *replaces*
the prompt, whereas `instructions:` is a list, and Trinity's prompt has to sit
in front of whatever the template author declared, not instead of it. (2) It
moves the prompt from a value into a **name**, adding a resolution step that
can fail silently — a probe with `--agent nosuchagent` was accepted and the
turn proceeded rather than failing with a named error, so a typo'd agent name
would run the turn under the wrong identity with nothing in the log. (3) It buys
nothing we need today: the per-turn `XDG_CONFIG_HOME` already isolates
concurrent `/api/task` turns, which was the only reason `instructions:` needed
care. Revisit when step 3 maps guardrails and the denied-tools list, where an
`agent:` entry's `tools`/`permission` fields may genuinely be the right
mechanism — the prompt would then ride along as a side effect rather than as
the motive.

### RT-OPENCODE-CONTEXT — Trinity MCP + the platform prompt (step 2)

**FR-9 — the platform prompt travels through `instructions:`.** `opencode run`
has no system-prompt flag (verified against the real `--help`). The prompt the
backend already composes — platform instructions, the operator's custom
prompt, the execution context block, and the MEM-001 per-user memory block,
all folded into the single `system_prompt` the agent server receives — is
written to a per-turn file and named **first** in that turn's `instructions:`
array. First because OpenCode reads the list in order; **additive** because a
template author's own entries must survive, and dropping an agent's declared
reading list on a runtime switch would be a silent capability loss. A turn with
no platform prompt writes no entry rather than an empty one. The carrier is the
same per-turn `_prepare_turn_config` seam as the provider block, never
`startup.sh` (#1999), and per-turn rather than shared so concurrent `/api/task`
turns cannot overwrite each other's identity.

**FR-10 — Trinity MCP is callable from inside a turn.** `.mcp.json` stays the
**single** store — it is what Claude Code reads, what
`trinity_mcp.inject_trinity_mcp_if_configured` writes the Trinity server into,
and what credential injection re-writes. OpenCode cannot read it, so
`agent_server/services/opencode_mcp.py` **translates** it into that turn's
`mcp:` block against the published v1.18.32 schema: an entry with a `url`
becomes `McpRemoteConfig` (`type: remote` + `headers`), an entry with a
`command` becomes `McpLocalConfig` (Claude's `command` + `args` → OpenCode's
single `command` **array**; `env` → `environment`). `url` is the
discriminator, not `type`, because Claude makes `type` optional and Trinity's
own `.mcp.json.template` omits it on stdio entries. A second persistent store
was rejected deliberately: it would let a re-injected Trinity key reach one
file and not the other. Boundaries: an unmappable entry is **skipped with a
named warning** rather than emitted half-formed (OpenCode rejects a malformed
`mcp` entry at config-parse time, taking down a turn that had nothing to do
with MCP); a missing or corrupt `.mcp.json` degrades to "no MCP tools this
turn", never a failed turn; an operator-declared server in the shared config
wins, matching the provider block's precedence. The per-turn config now carries
the Trinity bearer token, so it is written **0600**.

**FR-11 — OpenCode is a THIRD MCP tool-naming scheme.** It namespaces tools as
`<server-id>_<tool>`, so Trinity's are `trinity_report`,
`trinity_chat_with_agent`, … — measured, not assumed: a real turn on
`ollama/gemma4:12b` emitted
`{"type":"tool_use","part":{"tool":"trinity_list_agents",…}}` and answered from
the tool's output. Both the Claude spelling (`mcp__trinity__list_agents`) and
the Codex bare spelling (`list_agents`) are unknown tools to it, so
`platform_prompt_service._adapt_instructions_for_runtime` **rewrites** the
prefix to `trinity_` for `opencode` — a strip would be as wrong as leaving it —
and prepends an OpenCode-specific orientation note.

### RT-OPENCODE-GUARD — the guardrail hooks run on OpenCode (trinity-enterprise#1382)

**FR-12 — one set of hooks, on every hooked runtime.** An OpenCode turn runs the
same root-owned GUARD-002 hooks Claude Code runs (Bash deny-list, credential-file
protection, output scanner, skill gate and peer check), through the root-owned
guard plugin and `hooks/opencode-bridge.py`; no rule is copied. Each OpenCode
tool is routed to a hook, passes by name because no hook applies, or is refused
by name; an unknown tool is refused. A Claude hook registration the bridge
neither routes nor exempts fails CI.

**FR-13 — no guard, no tools.** Every turn's own agent (the per-attempt
`trinity-…` primary agent of trinity-enterprise#1385) starts with `"*": "deny"`
as its first rule. OpenCode evaluates an agent's rules after every config
`permission` and `tools` rule, and the last match wins, so no config layer, the
agent's own workspace files included, offers the model a tool past it. Only the
guard lifts it: the plugin removes that one rule from the agent the runtime
names in `TRINITY_TURN_AGENT` (set after the `.env` is read), and only with its
bridge's files intact. The plugin touches no config `permission`, so an
owner's own `"*": "deny"` and the turn's other denies stay. A plugin that does
not load, finds its bridge broken or does not find that agent with the gate
leaves the gate in place. What OpenCode runs or reads with no tool call, and
so with no hook and no gate, is FR-15's. A turn
whose bridge is broken is refused before it starts; a turn that started (or
exited cleanly) with no `loaded` guard marker for that attempt fails with
`guardrails_not_loaded` (HTTP 500, code in `metadata`, never redelivered), one
`opencode_guard` event and `/health` `not_loaded`. An OpenCode failure before
the first step is reported as OpenCode's own error, never as a guard that did
not load. A started turn that the timeout or the turn limit ends keeps its 504
or 422, and a missing marker is still recorded with the same event and status.

**FR-14 — honest status.** On OpenCode `/health` reports the bridge in
`guardrails_registration` and `skill_gate_hook`, and `guardrail_controls`
names how each control is delivered (`hook`, `off`,
`config`, `not_enforced`), the same for every agent on the image. The
bridge-carried controls read `hook` because FR-13 and FR-15 together leave the
agent no path around them but the two stated limits below. Codex and Gemini
report `unsupported_runtime`. The platform prompt and the guardrail-event
coverage count OpenCode as hooked.

**FR-15 — nothing runs or is read in without a hook.** What OpenCode 1.18.32
runs or reads with no tool call is refused by name on every turn, before
OpenCode starts, with the owner's fix in the message: a command's shell line
(``!`…` ``, looked for in the template, the arguments and the text OpenCode
builds from both; written ``! `cmd` `` it is text), a file a command names
with `@` (read by the read tool's code, so no output scanner; the name is
resolved as OpenCode resolves it: `~/` from the home folder, anything else
from the worktree, which is the git repository's top folder or `/` outside
one; a folder is listed by name, not read, and runs), a command whose
name has a colon (an MCP server's prompt `<server>:<prompt>` replaces its text
after the check), a workspace `instructions` entry other than `AGENTS.md`,
`CLAUDE.md` and `CONTEXT.md` (each is read or fetched into the system prompt),
and a `{file:…}` substitution in a workspace config (the file's text goes into
a prompt or a description). The bridge refuses a `task` call whose prompt
names a file with `@`, which OpenCode would read into the subagent the same
way (resolved from the worktree the plugin passes). The top layer pins the shell program (`/bin/bash`), so neither a
workspace `shell` nor `$SHELL` picks the program that runs a checked command.
Stated limits: a workspace MCP server starts its own program (as on every
runtime), and OpenCode exports traces to an endpoint the agent's `.env` sets.
Not changed here: the default instruction files (`AGENTS.md`, `CLAUDE.md`)
and skill files are read into the turn as written, symbolic links included.

**FR-16 — a visitor's turn does not run on OpenCode.** The bridge runs the
GUARD-002 hooks but not the turn-tier fence that holds a turn's file tools to
the paths its person may use (`turn-tier-guard.py` is exempt there). So a
channel or public-link visitor's turn is refused before OpenCode starts,
whatever the agent's `visitor_shell` switch says: with the switch on such a
turn would otherwise get the shell and file tools nothing holds to the
visitor's paths. 403 `turn_refused`, `reason: visitor_cannot_run_on_runtime`;
the execution record tells the owner the agent runs on OpenCode, which cannot
limit such a turn even where visitors may run commands, and that switching
the agent to Claude Code takes these conversations; a public-link visitor
reads the existing *This agent isn't taking conversations from public links
right now. Please contact its owner.* Gemini CLI and Codex keep following the
switch; Claude Code is unchanged.

**FR-17 — a skill OpenCode will refuse is named before it runs.** FR-15
refuses a run of a command with a shell line only when someone runs it. On
OpenCode the agent also says so earlier, with the same rule over the same text
as a run with no arguments (the command's text with its `$1`…`$n` and
`$ARGUMENTS` placeholders left empty, so a placeholder written between `!` and
the backtick counts): `GET /api/skills` marks each such
skill `run_refusal: "shell_line"`, the Skills tab shows *won't run on
OpenCode* on its card and *N skills won't run on OpenCode* in the tab's stated
total (the fix on hover), and `/health` carries `shell_line_commands`, how many
of the agent's skills and commands hold one (a count, never names; `null` when
it cannot be told, or when the agent has more than 500 such files or more than
8 MiB of them, since `/health` is polled and unauthenticated; the files are read
again only when one has changed). Run stays offered and the run-time refusal stays the
authority: a shell line that only the arguments bring is caught there alone,
and arguments that fill such a placeholder leave no shell line, so that run is
not refused although the skill is marked.
Other runtimes report neither field. The bundled skills library carries no
shell line from `trinity-skills` v0.5.5 (#4930).

### RT-SEAM — runtime seam hygiene (step 0)

Two defects Codex already carried, fixed before adding a fourth runtime rather
than duplicated into it:

- `plugins_reinstall` ran on **every** runtime although every subprocess it
  runs is `claude plugin ...`. Now gated on `is_claude_runtime()` with a named
  `skipped_runtime` status. OpenCode was added back by RT-OPENCODE-PLUGINS
  below; Codex and Gemini still skip.
- The `CLAUDE.md -> AGENTS.md` mirror was a one-shot `cp`, so it froze at first
  boot and every later CLAUDE.md edit was invisible. Now a relative symlink,
  shared by Codex and OpenCode (both read AGENTS.md), with an explicit
  three-case upgrade path off the copy-era image.
- The runtime name sets and `is_claude_runtime`/`normalize_runtime` live in a
  zero-dependency `agent_server/runtime_names.py` leaf, importable both as a
  package member and standalone, because the boot hooks run as `python3 -m`.

### RT-OPENCODE-PLUGINS — template and platform plugins on OpenCode (abilityai/trinity-enterprise#1389)

**Status:** implemented for skills the model picks; running a plugin skill by
name is not built yet.

An OpenCode agent gets the plugins its template declares, and the platform
plugin, the way a Claude Code agent does. Plugins used to be skipped on
OpenCode without a word: the state file recorded `skipped_runtime`. The
Compatibility check I-006 (Trinity plugin present) is a Claude Code-only check;
it was not evaluated on OpenCode agents before this change and is not after it.

- **FR-1 — Install.** `plugins_reinstall` runs its reconcile on OpenCode too,
  with the same `claude plugin` installer, which the universal image ships for
  every runtime. Codex and Gemini still record `skipped_runtime`. On every
  runtime but OpenCode the plugin step only removes copies an earlier OpenCode
  start left; it touches nothing when there are none and never waits for
  the lock (FR-3), so those starts run the same subprocesses and write the
  same state file as before.
- **FR-2 — Skills for OpenCode's own `skill` tool.** After the reconcile, each
  installed plugin that is declared (or is the platform plugin) has its
  `skills/<skill>/` folder copied to
  `~/.agents/skills/.trinity-plugins/<plugin>/<skill>/`, a folder OpenCode
  scans. The skill is named `<plugin>:<skill>`, its front matter is rewritten
  as YAML holding only `name` and `description` (Claude's rule applies when
  there is no description: the body's first paragraph), and
  `${CLAUDE_PLUGIN_ROOT}` and `${CLAUDE_SKILL_DIR}` in `SKILL.md` are filled
  in; `${CLAUDE_PLUGIN_DATA}` and `$ARGUMENTS` are left as written. `<`, `>`
  and `&` in the description are written as `&lt;`, `&gt;` and `&amp;`,
  because OpenCode places the description into its system prompt's skill list
  as is. The model lists and loads these skills itself.
- **FR-3 — Never committed, never half-written, rebuilt at start.** The
  copied folder holds a `.gitignore` of `*`, so auto-sync never commits it. It
  is built beside `~/.agents/skills`, outside every folder OpenCode scans, and
  swapped in whole (`renameat2` exchange; two renames where the file system
  cannot exchange, during which the folder is briefly absent). A single lookup
  sees the previous copies or the new ones, never part of either; a turn whose
  scan of the skill folders straddles a swap that changes the skill set can be
  refused once by Trinity's turn check for OpenCode, and the next turn passes.
  A failed copy keeps the previous copies. Two runs at once take turns on an
  exclusive lock on `~/.agents` itself (no lock file is left behind), so
  neither can sweep the other's half-built tree. A start waits for that lock
  at most 15 seconds in all: the plugin step runs after the agent server has
  started, and the server's orphan sweep stops processes it does not know from
  90 seconds after that. Past the wait, or when the file system cannot lock
  the folder, the previous copies are kept and the reason is recorded under
  `opencode.withheld.render` and logged. The folder is rebuilt at every start
  that runs the plugin step, so a plugin that goes away takes its skills with it,
  and is removed on any other runtime. A start skips the plugin step when
  platform plugins are switched off (`TRINITY_PLATFORM_PLUGINS=0`) and the
  agent declares no plugins; the copies from an earlier start then stay as they
  were until a start that runs it.
- **FR-4 — Nothing dropped silently.** `plugins-state.json` gains an
  `opencode` section: `rendered_skills`, and `withheld` naming, with a reason,
  each plugin's commands, subagents, hooks, MCP servers, LSP servers and output
  styles, any skill left out, and that a plugin skill cannot be run by typing
  its name yet. The keys I-006 reads are unchanged.
- **FR-5 — Author-controlled content.** Plugin folders are read only through
  paths inside `~/.claude/plugins` (both known layouts of Claude Code's install
  record, `installed_plugins.json` versions 1 and 2, are read), never through
  a symbolic link; links are never copied. A hard link inside a plugin is an
  ordinary file to these checks, so its content is copied into the agent's own
  ignored folder. A plugin reference whose plugin or marketplace name is not a
  plain name (`..`, `/`, a leading `.` or `-`) is refused before anything is
  read, and each plugin and skill folder the copy creates is checked again,
  once resolved, to sit directly inside the folder being built. Front matter goes through the hardened YAML
  loader; a skill that only a person may run (`disable-model-invocation:
  true`, the YAML boolean) is left out; skill, file, depth and size bounds
  apply, and the copy creates at most 20,000 files and folders in all, its
  `.gitignore` and plugin folders included (Trinity's turn check for OpenCode
  refuses a turn past 1,000,000 entries under `~/.agents/skills`). Each
  description is cut to 2,048 characters after escaping, and a skill is left
  out once all listed descriptions together would pass 65,536 characters,
  because OpenCode lists every description in every turn's system prompt. The
  platform plugin is copied first, so a declared plugin can neither use up
  these shared bounds nor take its name. Nothing is written through a linked
  `~/.agents` or `~/.agents/skills`.

**Known limits.** Typing `/<plugin>:<skill>` on OpenCode answers "Unknown
command" until the OpenCode runtime maps the rendered skills to commands.
Plugin commands, subagents, hooks, MCP and LSP servers, and output styles are
not used on OpenCode. A plugin skill's scripts do not get `CLAUDE_PLUGIN_ROOT`
in their environment. Skills in folders named by a plugin's `plugin.json` are
not copied. Tests: `tests/unit/test_ent1389_opencode_plugins.py`.
