# Feature: Credential Injection (CRED-002)

## Overview

Simplified credential management system using encrypted files stored in git. Credentials are injected directly as files into agent workspaces, with optional encryption for git storage.

> **Refactored 2026-02-05**: Replaced complex Redis-based assignment system with simplified file injection. See [CREDENTIAL_SYSTEM_REFACTOR.md](../../requirements/CREDENTIAL_SYSTEM_REFACTOR.md) for specification.

## User Story
As a platform user, I want to add credentials to my agent so that MCP servers and tools can authenticate with external services, with credentials persisting across agent restarts via encrypted git storage.

---

## Key Concepts

### Old System (Deprecated)
- Credentials stored in Redis with metadata/secret separation
- Assignment model: create credential → assign to agent → apply to agent
- Template substitution for `.mcp.json.template` files
- Global `/credentials` page for credential management

### New System (CRED-002)
- Credentials = files written directly to agent workspace
- No Redis assignments - direct file injection
- Encrypted backup in `.credentials.enc` for git storage
- Per-agent credential management only (no global page)

### Credential Flow

```
┌─────────────────────────────────────────────────────────────┐
│                     User Actions                             │
├─────────────────────────────────────────────────────────────┤
│  Quick Inject: Paste .env text → Write to agent .env         │
│  File Inject: Upload files → Write to agent workspace        │
│  Export: Agent files → Encrypt → .credentials.enc in git     │
│  Import: .credentials.enc → Decrypt → Write to agent         │
└─────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────┐
│                    Agent Workspace                           │
├─────────────────────────────────────────────────────────────┤
│  /home/developer/                                            │
│  ├── .env                    # KEY=VALUE credentials         │
│  ├── .mcp.json               # MCP server configuration      │
│  ├── .credentials.enc        # Encrypted backup (in git)     │
│  └── .config/                # Service-specific configs      │
└─────────────────────────────────────────────────────────────┘
```

---

## Entry Points

| UI Location | API Endpoint | Purpose |
|-------------|--------------|---------|
| Agent Detail → Credentials Tab | `POST /api/agents/{name}/credentials/inject` | Inject files directly |
| Agent Detail → Credentials Tab | `POST /api/agents/{name}/credentials/export` | Export to encrypted file |
| Agent Detail → Credentials Tab | `POST /api/agents/{name}/credentials/import` | Import from encrypted file |

---

## Flow 1: Quick Inject (Paste .env Text)

### Overview
User pastes KEY=VALUE text, which gets merged into the agent's `.env` file.

### Frontend (`src/frontend/src/components/CredentialsPanel.vue`)

> **Doc correction (ent#127).** This section previously cited
> `composables/useAgentCredentials.js:177-237`. Nothing imported that
> composable; it was a dead duplicate carrying the pre-ent#127 versions of both
> defects fixed below, and it was deleted with its `composables/index.js`
> re-export (trinity-enterprise#1117). The live implementation is
> `CredentialsPanel.vue`, with the value encoding in `utils/envFile.js`.

```javascript
// Parse .env-style text to key-value pairs
const credentials = parseEnvText(quickInjectText.value)

// Merge onto the CURRENT file. `formatEnvContent` rewrites `.env` wholesale,
// so a merge base we failed to read is NOT "start fresh" — it silently wipes
// every credential already configured. Only a genuine 404 (the agent server's
// own "File not found") means the file is absent; anything else aborts with a
// named error and writes nothing. (ent#127)
const existingEnv = await readExistingEnv()

// Merge new credentials (overwrite existing keys)
const merged = { ...existingEnv, ...credentials }
const envContent = formatEnvContent(merged)

// Inject the merged .env file
await agentsStore.injectCredentials(props.agentName, { '.env': envContent })
```

**Round-trip (ent#127, trinity-enterprise#1117).** `formatEnvContent` writes
each line with `utils/envFile.js::formatEnvLine`, the agent's own encoding
(#2023, `execution_env.format_env_line`): `KEY="value"` with `\` escaped as
`\\` and then `"` as `\"`, backslash first. `parseEnvText` reads each value with
`unquoteEnvValue`: one matched pair of double quotes is stripped and both
escapes are reversed in a single scan; a single-quoted value is taken
literally; anything else is kept as written. Before ent#127 the reader did not
unescape, so a value containing a quote grew one backslash per submit — for
every other credential in the file, not just the one being edited. Until
trinity-enterprise#1117 the writer escaped only `"`, so a value containing `\\`
lost a backslash on the next save of any credential in the file. The ent#127
per-row checklist makes read-merge-write the normal interaction, which is why
both halves matter.

Every reader that hands on arbitrary values decodes the same way: the agent's
`execution_env.unquote_env_value` (what executions receive), the backend's
`agent_env_patch` mirror, and `agent_server/mcp_template.py`, which renders
`.mcp.json.template` from `.env` at every container start (it reversed only
`\"` until trinity-enterprise#1117). Three single-key readers only strip quote
characters and never unescape: `codex_runtime._parse_env_value` (the
OpenAI/Codex key) and the `GITHUB_PAT` lookups in `startup.sh` and
`git-credential-trinity.sh`; neither kind of key contains `\` or `"`.
`tests/fixtures/ent1117-env-escape-cases.json`
holds the encoding (values → lines, generated from the agent's encoder) and
`tests/fixtures/ent1117-env-legacy-reads.json` holds lines this writer never
produced (the previous writer's output, hand edits, pastes) with two expected
columns: `panel`, what the previous panel reader returned (the panel must keep
returning it), and `agent`, what `execution_env` returns (every agent-side
reader must return it). The columns differ only on a lone `'`, which the panel
reads as empty. One shape of line reads differently in `mcp_template` than before
trinity-enterprise#1117: a double-quoted value containing `\\`, such as an
old-writer line `"a\\b"` that has not been re-saved, used to render into
`.mcp.json` as `a\\b` and now renders as `a\b`, which is what executions have
always received for that line. Both fixtures are run by
`tests/unit/test_ent1117_s11_env_escape_table.py` and
`src/frontend/tests/unit/ent1117EnvEscape.spec.js`. `formatEnvContent` still
drops author comments.

### Store Action (`src/frontend/src/stores/agents.js`)
```javascript
async injectCredentials(name, files) {
  const response = await axios.post(
    `/api/agents/${name}/credentials/inject`,
    { files },
    { headers: authStore.authHeader }
  )
  return response.data
}
```

### Backend (`src/backend/routers/credentials.py`)
```python
@router.post("/agents/{agent_name}/credentials/inject", dependencies=[Depends(require_person)])  # a session or the person's own user key (trinity-enterprise#719)
async def inject_credentials(
    agent_name: str,
    request_body: CredentialInjectRequest,
    current_user: User = Depends(get_current_user)
):
    """Inject credential files directly into a running agent."""
    encryption_service = CredentialEncryptionService()
    result = await encryption_service.write_agent_credential_files(
        agent_name, request_body.files
    )
    return CredentialInjectResponse(
        status="success",
        files_written=list(request_body.files.keys()),
        message=f"Injected {len(request_body.files)} file(s)"
    )
```

### Agent Server (`docker/base-image/agent_server/routers/credentials.py`)
```python
@router.post("/api/credentials/inject")
async def inject_credentials(request: CredentialInjectRequest):
    """Write credential files to agent workspace."""
    home_dir = Path("/home/developer")
    files_written = []

    for file_path, content in request.files.items():
        target = home_dir / file_path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        target.chmod(0o600)  # Restrictive permissions
        files_written.append(str(target))

    return {"status": "success", "files_written": files_written}
```

---

> **ent#127:** both `.env` writers (inject and import) call
> `credential_requirements_service.invalidate_report_cache(agent_name)`, which drops
> the local cached checklist AND bumps a Redis generation counter — the cache is
> per-worker while the POST lands on whichever worker served it, so a purely local
> invalidation would leave the other worker reporting "missing" for a variable the
> operator just set. See [guided-credential-setup.md](guided-credential-setup.md).

## Flow 2: Export to Encrypted File

### Overview
Reads credential files from agent, encrypts them, and writes `.credentials.enc` to the agent workspace for git storage.

### Frontend
```javascript
const exportToGit = async () => {
  const result = await agentsStore.exportCredentials(agentRef.value.name)
  showNotification(`Exported ${result.files_exported} file(s) to .credentials.enc`, 'success')
}
```

### Backend (`src/backend/routers/credentials.py`)
```python
@router.post("/agents/{agent_name}/credentials/export", dependencies=[Depends(require_person)])  # a session or the person's own user key (trinity-enterprise#719)
async def export_credentials(
    request: Request,
    agent_name: str = Depends(get_owned_agent_by_name),   # owner or admin, else uniform 404 (#186); connector -> 403
    current_user: User = Depends(get_current_user)
):
    reject_agent_principal(current_user)                  # second layer behind the decorator's PERSON rule
    # container missing -> 404; not running -> 400
    encrypted_file, files_exported = await get_credential_encryption_service().export_to_agent(agent_name)
    # audited (SEC-001); agent server unreachable -> 503
```

### Encryption Service (`src/backend/services/credential_encryption.py`)
```python
class CredentialEncryptionService:
    def __init__(self):
        key_str = os.environ.get('CREDENTIAL_ENCRYPTION_KEY')
        if not key_str:
            # Generate deterministic key from JWT secret
            jwt_secret = os.environ.get('JWT_SECRET', 'default-secret')
            key_bytes = hashlib.sha256(jwt_secret.encode()).digest()
            self.key = key_bytes
        else:
            self.key = base64.b64decode(key_str)

    def encrypt(self, files: Dict[str, str]) -> str:
        """Encrypt files dict to JSON string."""
        nonce = os.urandom(12)
        aesgcm = AESGCM(self.key)
        plaintext = json.dumps(files).encode()
        ciphertext = aesgcm.encrypt(nonce, plaintext, None)

        return json.dumps({
            "version": 1,
            "algorithm": "AES-256-GCM",
            "nonce": base64.b64encode(nonce).decode(),
            "ciphertext": base64.b64encode(ciphertext).decode()
        })

    def decrypt(self, encrypted: str) -> Dict[str, str]:
        """Decrypt JSON string back to files dict."""
        data = json.loads(encrypted)
        nonce = base64.b64decode(data['nonce'])
        ciphertext = base64.b64decode(data['ciphertext'])

        aesgcm = AESGCM(self.key)
        plaintext = aesgcm.decrypt(nonce, ciphertext, None)
        return json.loads(plaintext.decode())
```

---

## Flow 3: Import from Encrypted File

### Overview
Reads `.credentials.enc` from agent workspace, decrypts it, and writes credential files.

### Frontend
```javascript
const importFromGit = async () => {
  const result = await agentsStore.importCredentials(agentRef.value.name)
  showNotification(`Imported ${result.files_imported.length} file(s)`, 'success')
}
```

### Backend (`src/backend/routers/credentials.py`)
```python
@router.post("/agents/{agent_name}/credentials/import", dependencies=[Depends(require_interactive)])  # a signed-in session only (trinity-enterprise#719)
async def import_credentials(
    request: Request,
    agent_name: str = Depends(get_owned_agent_by_name),   # owner or admin, else uniform 404 (#186); connector -> 403
    current_user: User = Depends(get_current_user)
):
    reject_agent_principal(current_user)                  # second layer behind the decorator's INTERACTIVE rule
    # container missing -> 404; not running -> 400
    files = await get_credential_encryption_service().import_to_agent(agent_name)
    # missing .credentials.enc / wrong key -> 400; agent server unreachable -> 503; audited (SEC-001)
```

---

## Flow 4: A committed `.credentials.enc` at startup (imported by the backend, not by `startup.sh` — #3510)

`docker/base-image/startup.sh` never decrypts a committed `.credentials.enc`:
the platform key never reaches the container. The **backend** imports it once
the agent is ready — `lifecycle.inject_assigned_credentials()` →
`credential_encryption.import_to_agent()`. That import is skipped for
ephemeral agents, installs with no encryption key, and already-running
containers; in those cases the owner, signed in, imports it with **Import from
Git** under the agent's Settings › Credentials (Flow 3), and on an install with no encryption key an
operator first sets `CREDENTIAL_ENCRYPTION_KEY` to the key the archive was written
with and restarts the backend. Subscription-mode
agents import it too (#3510, ruled 2026-10-19): their MCP keys live there, and
the agent server force-unsets Anthropic API-key variables at every spawn under
subscription (#2114), so an imported `ANTHROPIC_API_KEY` cannot shadow the
subscription. The startup script says so on stdout:

```bash
if [ -f ".credentials.enc" ] && [ ! -f ".env" ]; then
    echo "Found .credentials.enc but no .env: this script does not decrypt it."
    echo "  The platform imports it once the agent is ready (not when no encryption"
    echo "  key is configured). If .env is still missing,"
    echo "  the owner imports it, signed in, once a key is set: Settings > Credentials > Import from Git."
fi
```

Until #3510 the script called `POST /api/internal/decrypt-and-inject`, a route
that never existed, so the path failed on every start and blamed a missing
encryption key. An agent-callable decrypt was ruled out on 2026-10-15: the file
lives in the agent's own home, so the agent could stage another agent's blob
there and have the platform decrypt it. `tests/unit/test_3510_startup_backend_paths.py`
fails if the agent image calls a backend path the app does not register.

---

## MCP Tools

**Who sees which tool (#3435, trinity-enterprise#719).** Each credential tool carries a per-tool `canAccess` allow-list equal to the key scopes its backend route admits, built by one shared predicate (`access.ts::humanOnlyToolAccess`): `inject_credentials` and `export_credentials` are listed to a person's own `user` key only (their routes take a signed-in session or that key; inject is the ruled exception of `requirements/auth.md` §2.8, a credential the caller supplies), `import_credentials` to no key (its route takes a signed-in session only), and `get_credential_encryption_key` to `user` and `system` keys (an admin read). No key is shown a tool that its scope can never call; naming one anyway gets FastMCP's "not found" before any backend request. Visibility is decided by scope alone, so within a listed scope the route still decides who passes: a user key that is not the owner's or an admin's is shown `export_credentials`, and a non-admin's user key is shown `get_credential_encryption_key`, and the backend refuses each. Each description carries the caller sentence for its rule (owner or admin; administrator for the key). On export, import and the key, a backend 403 comes back as `{success:false, error, human_only|admin_only|not_authorized}` through `accessDenied`, so the audit row reads `denied` (#2807); 400/404/503 are still thrown. With `MCP_REQUIRE_API_KEY=false` (no auth context) FastMCP lists every tool and the backend decides.

### inject_credentials
```typescript
// src/mcp-server/src/tools/agents.ts
{
  name: "inject_credentials",
  description: "Inject credential files into a running agent (a person: a signed-in session or their own user key)",
  canAccess: humanOnlyToolAccess("person"),  // listed to user keys only (trinity-enterprise#719)
  inputSchema: {
    type: "object",
    properties: {
      agent_name: { type: "string", description: "Name of the agent" },
      files: {
        type: "object",
        description: "Map of file paths to content",
        additionalProperties: { type: "string" }
      }
    },
    required: ["agent_name", "files"]
  }
}
```

### export_credentials
```typescript
{
  name: "export_credentials",
  description: "Export agent credentials to encrypted .credentials.enc file (a person)",
  canAccess: humanOnlyToolAccess("person"),  // listed to user keys only (trinity-enterprise#719)
  inputSchema: {
    type: "object",
    properties: {
      agent_name: { type: "string", description: "Name of the agent" }
    },
    required: ["agent_name"]
  }
}
```

### import_credentials
```typescript
{
  name: "import_credentials",
  description: "Import credentials from .credentials.enc file (a signed-in session only)",
  canAccess: humanOnlyToolAccess("interactive"),  // listed to no key (trinity-enterprise#719)
  inputSchema: {
    type: "object",
    properties: {
      agent_name: { type: "string", description: "Name of the agent" }
    },
    required: ["agent_name"]
  }
}
```

---

## Agent Container File Structure

```
/home/developer/
├── .env                    # KEY=VALUE credentials (source of truth)
├── .mcp.json               # MCP server configuration
├── .credentials.enc        # Encrypted backup (safe to commit to git)
└── .config/                # Service-specific config files
    └── gcloud/
        └── application_default_credentials.json
```

### Encrypted File Format
```json
{
  "version": 1,
  "algorithm": "AES-256-GCM",
  "nonce": "base64-encoded-12-byte-nonce",
  "ciphertext": "base64-encoded-encrypted-data"
}
```

### Decrypted Content (Internal)
```json
{
  ".env": "HEYGEN_API_KEY=\"sk-xxx\"\nANTHROPIC_API_KEY=\"sk-ant-xxx\"\n",
  ".mcp.json": "{\"mcpServers\": {...}}"
}
```

---

## Frontend UI

**Reading the files (trinity-enterprise#819).** View and Edit read `.env` / `.mcp.json` through `GET /api/agents/{name}/files/download`, which is owner-tier for credential paths: the owner and admins read them; anyone else gets 403 `owner_tier_path`. The panel reads first: Edit opens the editor only on content or a 404 (a file not created yet), View only on content; any other failure keeps the editor closed and shows the server's message in an `InlineError` beside the file list. The checklist and Quick Inject merge base (`readExistingEnv`) surfaces a coded 403's message instead of "try again once the agent is reachable". See [file-browser.md](file-browser.md).

### CredentialsPanel.vue Structure

```
┌─────────────────────────────────────────────────────────────┐
│ Credentials                                     [Refresh]    │
├─────────────────────────────────────────────────────────────┤
│ Credential Files                                             │
│ ┌─────────────────────────────────────────────────────────┐ │
│ │ .env            ✓ exists    lines: 5                    │ │
│ │ .mcp.json       ✓ exists    servers: 3                  │ │
│ │ .credentials.enc ✓ exists   encrypted backup            │ │
│ └─────────────────────────────────────────────────────────┘ │
│                                                              │
│ [Export to Git]  [Import from Git]                          │
│                                                              │
│ ┌─────────────────────────────────────────────────────────┐ │
│ │ Quick Inject (.env format)                              │ │
│ │ ┌─────────────────────────────────────────────────────┐ │ │
│ │ │ HEYGEN_API_KEY=sk-xxx                               │ │ │
│ │ │ ANTHROPIC_API_KEY=sk-ant-xxx                        │ │ │
│ │ └─────────────────────────────────────────────────────┘ │ │
│ │ 2 credential(s) found                    [Inject]       │ │
│ └─────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────┘
```

---

## Security Considerations

1. **Encryption Key**: AES-256-GCM key derived from `CREDENTIAL_ENCRYPTION_KEY` env var or JWT secret. The `GET /credentials/encryption-key` endpoint is admin-only (C-001, 2026-03-09).
2. **Agent Access Control**: All credential endpoints (`inject`, `export`, `import`, `status`) require `get_owned_agent_by_name` dependency — only agent owners and admins can manage credentials (M-006 upgraded to owner-only in #174, 2026-03-26).
3. **File Path Allowlist + Content Validation** (pentest 3.2.6 / #183 + AISEC-C2 / #590 / #598):
   - **Backend (user-facing) — path layer** — `ALLOWED_CREDENTIAL_PATHS = {.env, .credentials.enc, .mcp.json}`. `.mcp.json.template` stays blocked because the envsubst flow it feeds doesn't sanitize attacker JSON. Requests with any other path are rejected with HTTP 400.
   - **Backend (user-facing) — content layer** (#598, Layer 2 of AISEC-C2 closure) — `.mcp.json` content is structure-validated by `services.mcp_validator.validate_mcp_config` before forwarding to the agent. Validates:
     - Server names: `^[a-zA-Z0-9_-]{1,64}$`, `trinity` reserved (auto-injected entry — can't be clobbered)
     - Stdio transport: `command` ∈ allowlist `{npx, uvx, python, python3, node, bun, deno, docker}`, no path separators, ASCII-only; args without shell metacharacters; no inline-exec flags (`-c`/`--eval`/`-p`/`eval`) as first positional
     - http/sse transport: HTTPS only, no userinfo, hostname must NOT resolve to private/loopback/link-local/CGNAT (RFC 6598, plain + IPv4-mapped — trinity-enterprise#394) (SSRF guard mirroring #179); header names from a small allowlist
     - env values: `${VAR}` references with valid POSIX-shape names, NOT in `RESERVED_ENV_REFS` (PATH, LD_PRELOAD, PYTHONPATH, TRINITY_MCP_API_KEY, etc.); literal substrings checked for shell metachars and credential patterns from `guardrails-baseline.json`
     - Closed schema: only `command/args/env/url/headers/type` keys allowed; only `mcpServers` at the root
     - Bounded: 64KB content cap, 32 servers max, 64 args max, 4096-char env values
   - **Agent-server (platform-internal)** — `ALLOWED_CREDENTIAL_PATHS = {.env, .mcp.json, .mcp.json.template, .credentials.enc}`. Intentionally broader so platform services (`template_service`, `credential_encryption`, `github_pat_propagation`) can write `.mcp.json` on behalf of the platform. Reachable only on the internal Docker network; cross-tenant exposure tracked separately in #589 (Redis no-auth).
4. **File Permissions**: All credential files written with 600 permissions (owner read/write only)
5. **Internal API**: `/api/internal/*` endpoints require `X-Internal-Secret` header (C-003, 2026-03-09)
6. **No Secret Logging**: Credential values never logged, only file names and counts
7. **Git Safety**: `.credentials.enc` is safe to commit - encrypted with platform key
8. **`.env` is the git credential's FIRST rung (ent#615)**: git no longer
   authenticates from the remote URL — the `trinity` credential helper resolves
   `/home/developer/.env` → the container's baked `GITHUB_PAT` →
   `/home/developer/.trinity/git-credential`, per operation, over stdin. So an
   inject that writes `GITHUB_PAT` here takes effect on the **next git
   operation**, not the next restart, which is what makes a no-restart
   propagation (#1264) and a global rotation (#1967) work at all. Two
   consequences for this flow:
   - `github_pat_propagation_service` writing over `POST /credentials/inject`
     stays **primary** — only the HTTP path runs `sync_process_env()` — but
     `git_service.write_container_github_pat` now writes the same line over
     `docker exec` as a belt, because `docker exec` works while the agent
     server is wedged, restarting or OOM and this path raises.
   - the ent#615 credential **harvest** deliberately does NOT write here. `.env`'s
     `GITHUB_PAT` is exported by `startup.sh` as `GH_TOKEN`/`GITHUB_TOKEN`
     (authenticating the whole `gh` CLI and REST API) and gates the ent#123
     push blackhole, so writing that name for an agent that did not have it
     would be a privilege **grant**. The harvest goes to
     `.trinity/git-credential`, which nothing exports.
9. **`.env` may not set loader/exec-redirecting names** (`execution_env.PROTECTED_KEYS`
   + the ent#615 prefix rule): `PATH`, `LD_PRELOAD`, `CLAUDE_CODE_SHELL_PREFIX`
   (trinity-enterprise#787), `NODE_OPTIONS`,
   `GIT_SSH_COMMAND`, `GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*`,
   `GIT_CONFIG_NOSYSTEM`, `GIT_ASKPASS`, `GIT_PROXY_COMMAND`, `GIT_CONFIG_PARAMETERS`,
   `SHELLOPTS`, `PS4`, `PERL5OPT`, `PERL5DB`, … — the file is
   agent-writable and is re-read at every spawn, and `GIT_CONFIG_NOSYSTEM`
   would disable `/etc/gitconfig`, which is where the credential helper and the
   #1595 gc guards are registered.
10. **`.env` may not set where a runtime sends its traffic** (trinity-enterprise#1001,
   `execution_env.ROUTING_KEYS` + `RUNTIME_ENDPOINT_KEYS`): proxy names in both
   cases, `NODE_EXTRA_CA_CERTS`, `NODE_TLS_REJECT_UNAUTHORIZED`, `SSL_CERT_FILE` on
   every runtime, plus the runtime's own endpoint names on that runtime only
   (`ANTHROPIC_BASE_URL`, its fallback `CLAUDE_CODE_API_BASE_URL` and the other
   `ANTHROPIC_*` base URLs on Claude Code, the
   `CODEX_*` URL overrides on Codex, `GOOGLE_GEMINI_BASE_URL` and friends on
   Gemini). A Claude agent's `.env` keeps `OPENAI_BASE_URL`. A value in the
   container baseline still applies. The WARN names the key and says it decides
   where traffic and credentials go. `AGENT_RUNTIME` is refused too (it would
   change which runtime's names are open). The settings-file routes are closed
   per runtime: see [agent-guardrails.md](agent-guardrails.md),
   [codex-runtime.md](codex-runtime.md), [gemini-runtime.md](gemini-runtime.md).
11. **`.env` may not turn Claude Code's vendor traffic back on** (trinity-enterprise#1093):
   on a Claude agent, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`,
   `DISABLE_TELEMETRY` and `DISABLE_ERROR_REPORTING`
   (`execution_env.RUNTIME_OPT_OUT_KEYS["claude"]`, with its own WARN), which the
   root-owned `managed-settings.d/70-vendor-telemetry.json` holds at `1`; a Gemini
   or Codex agent's `.env` may still set the generic names for its own tools. On
   every runtime, `CLAUDE_CODE_MANAGED_SETTINGS_PATH` /
   `CLAUDE_CODE_DISABLE_ADMIN_ENV_UNION` (`PROTECTED_KEYS`), which could detach
   the `/etc/claude-code` file tier's `env` (this opt-out and the item-10 routing
   pins); the CLI already drops both from every settings file's `env`, so `.env`
   was the only route. The backend mirror (`credential_ask_policy`) reserves all
   five names for credential asks. See
   [agent-guardrails.md](agent-guardrails.md#vendor-traffic-opt-out--managed-settingsd70-vendor-telemetryjson-trinity-enterprise1093).

---

## Error Handling

| Error Case | HTTP Status | Message |
|------------|-------------|---------|
| Disallowed file path | 400 | "Disallowed file path(s): [...]. Allowed: [...]" |
| Agent not running | 400 | "Agent is not running" |
| No encrypted file | 404 | "No .credentials.enc file found" |
| Decryption failed | 400 | "Failed to decrypt credentials" |
| Agent unreachable | 503 | "Failed to connect to agent" — applied symmetrically across `inject_credentials`, `import_credentials` (#35d4e78), and `export_credentials` (#35d4e78). Triggered when the agent container is running but its internal FastAPI server isn't bound to port 8000 yet (`httpx.ConnectError` / `TimeoutException` / `ReadError`). Mirrors the pattern in `routers/agent_files.py:82`. |

---

## Testing

### Prerequisites
- Trinity platform running
- Test agent created and running
- User logged in

### Test: Quick Inject
1. Go to Agent Detail → Credentials tab
2. Paste into Quick Inject textarea:
   ```
   HEYGEN_API_KEY=sk-test-123
   ANTHROPIC_API_KEY=sk-ant-test
   ```
3. Click "Inject"
4. Verify: Agent's `.env` file contains the credentials

### Test: Export/Import Cycle
1. Inject credentials as above
2. Click "Export to Git"
3. Verify: `.credentials.enc` appears in agent Files tab
4. Delete `.env` from agent (via Files tab or SSH)
5. Click "Import from Git"
6. Verify: `.env` is restored with original credentials

### Test: Auto-Import on Startup
1. Ensure agent has `.credentials.enc` but no `.env`
2. Restart agent
3. Verify: `.env` is automatically created from encrypted file

### MCP Test
```bash
# Via MCP, with the person's own user-scoped key
export_credentials("my-agent")
inject_credentials("my-agent", {".env": "KEY=value"})
# import_credentials takes a signed-in session: the backend refuses every MCP API
# key, so run it from the agent's Settings > Credentials (Import from Git)
```

---

## Revision History

| Date | Changes |
|------|---------|
| 2026-05-17 | **503 mapping on `import_credentials` / `export_credentials`** (commit 35d4e78e): both endpoints previously surfaced transient agent-server connectivity failures as 500. Now catch `httpx.RequestError` and map to 503 with a warning log, matching the pre-existing pattern in `inject_credentials` and `routers/agent_files.py`. `CredentialsFileNotFoundError(ValueError)` is unaffected — when the agent server is reachable but `.credentials.enc` is missing, the 400 path still fires. |
| 2026-02-16 | **Security Fix (Credential Sanitization Cache Refresh)**: After credential injection, the agent-side credential sanitizer cache is now refreshed via `refresh_credential_values()` (routers/credentials.py:96, 298). This ensures newly injected credentials are immediately added to the sanitization pattern list, preventing them from appearing in subsequent execution logs. See `docker/base-image/agent_server/utils/credential_sanitizer.py`. |
| 2026-02-15 | **Claude Max subscription support**: Added documentation about OAuth session authentication as an alternative to API key injection. When "Authenticate in Terminal" is enabled, user can log in via `/login` in web terminal. The OAuth session stored in `~/.claude.json` is then used for all Claude Code executions (including headless), eliminating the need for `ANTHROPIC_API_KEY`. |
| 2026-02-05 | **Bug fix**: Removed orphaned credential injection loop in `crud.py:312-332` that referenced undefined `agent_credentials` variable. Added comment explaining that credentials are injected post-creation per CRED-002 design. |
| 2026-02-05 | **Complete rewrite for CRED-002**: Replaced Redis-based assignment system with encrypted file injection. Removed all Redis credential management documentation. New flows: Quick Inject, Export, Import, Auto-Import. New MCP tools. |
| 2026-01-23 | Previous version with Redis-based assignment system |

---

## Claude Max Subscription Authentication (Alternative to API Key)

**Added 2026-02-15**

As an alternative to injecting `ANTHROPIC_API_KEY`, agents can use Claude Pro/Max subscription authentication:

### Setup Flow
1. Agent owner sets "Authenticate in Terminal" in Terminal tab (disables platform API key injection)
2. User restarts the agent (container recreated without `ANTHROPIC_API_KEY`)
3. User connects to web terminal and runs `/login` in Claude Code TUI
4. OAuth flow completes, session stored in `~/.claude.json`

### What This Enables
- **Interactive terminal**: Claude Code TUI works with subscription
- **Headless executions**: Scheduled tasks use subscription instead of API billing
- **MCP-triggered calls**: `chat_with_agent` and parallel tasks use subscription
- **Persistence**: OAuth session survives container restarts (in persistent volume)

### Technical Details
- OAuth session stored in `/home/developer/.claude.json` (persistent volume)
- The mandatory `ANTHROPIC_API_KEY` check was removed from:
  - `execute_claude_code()` (line 410-414 removed)
  - `execute_headless_task()` (line 586-590 removed)
- Location: `docker/base-image/agent_server/services/claude_code.py`

### Use Cases
- **Cost management**: Use Claude Max subscription instead of API billing
- **Personal agents**: Each user authenticates with their own subscription
- **Development**: Test agents without platform API key configured

---

## Related Flows

- **Agent Lifecycle** - Credentials auto-imported on agent start
- **Subscription Management** - SUB-001: Centralized Claude Max/Pro subscription credentials. See [subscription-management.md](subscription-management.md). Subscriptions are a separate system from CRED-002 credentials - subscriptions inject `~/.claude/.credentials.json` OAuth tokens, while CRED-002 handles `.env` and `.mcp.json` files.
- **Template Processing** - Templates may include `.mcp.json.template` files
- **Settings Management** - Platform API keys in system_settings table
- **Agent Terminal** - OAuth login flow via `/login` command

---

## Legacy System (Removed)

**As of 2026-02-05**, the old Redis-based credential system has been completely removed:

| Removed Feature | Replacement |
|-----------------|-------------|
| Global `/credentials` page | Per-agent CredentialsPanel only |
| Redis credential storage (`credentials.py`) | Direct file injection |
| Credential assignments | No assignments - inject directly |
| `reload_credentials` MCP tool | `import_credentials` tool |
| Template substitution | Direct `.mcp.json` editing |
| OAuth token storage | Use external OAuth flows, inject tokens |
| `initialize_github_pat()` | GitHub PAT read directly from env/settings |
| Legacy credential injection loop in `create_agent` | Removed - credentials injected post-creation |

### Bug Fix: Orphaned Credential Loop (2026-02-05)

During the CRED-002 refactor (commit `6821f0d`), an orphaned code block was left behind in `src/backend/services/agent_service/crud.py` (lines 312-332). This code attempted to iterate over an undefined `agent_credentials` variable that had been removed earlier in the same refactor.

**The bug**: The variable `agent_credentials` was removed from lines ~183-192, but a loop that tried to iterate over `agent_credentials.items()` to inject credentials as Docker environment variables was left behind.

**The fix**: The orphaned loop was removed. Per CRED-002 design, credentials are NOT injected during agent creation. They are injected after creation via:
- `inject_credentials` endpoint (Quick Inject in Credentials tab)
- `.credentials.enc` auto-import on agent startup

**Location**: `src/backend/services/agent_service/crud.py:312-315` now contains a comment explaining the design decision.

### New MCP Tool: get_credential_encryption_key

For local agents that need to encrypt/decrypt `.credentials.enc` files locally:

```typescript
{
  name: "get_credential_encryption_key",
  description: "Get the platform's credential encryption key for local agents",
  inputSchema: {
    type: "object",
    properties: {}
  }
}
```

Returns:
```json
{
  "key": "64-character-hex-string",
  "algorithm": "AES-256-GCM",
  "key_format": "hex (64 characters)",
  "note": "Store securely. Never commit to git."
}
```

---

## Related Flows

- [guided-credential-setup.md](guided-credential-setup.md) — ent#127: which credentials an
  agent needs, which are actually set, and where to get each. It writes through the Flow 1
  path documented above (one writer, no new backend write surface) and is the reason both
  of that path's latent defects were fixed.
- [template-processing.md](template-processing.md) — where `credentials:` / `credential_setup:`
  are declared and staged at creation time.
