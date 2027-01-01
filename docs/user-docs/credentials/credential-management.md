# Credential Management

Add, edit, and hot-reload credentials on agents without restarting them.

## Concepts

- **Credential Injection** -- Direct file injection system. Credentials are written as `.env` (KEY=VALUE) and other allow-listed credential files directly to the agent container. `.mcp.json` is rendered from `.mcp.json.template` when the agent starts.
- **Credential Vault** -- A platform-level store of named, encrypted credentials that an admin grants to agents, so an agent can fetch a shared secret by name at runtime instead of carrying its own injected copy. Additive to file injection. The vault itself is an enterprise capability; the MCP tools and the transcript scrub described below ship in every build.
- **Credential Declaration** -- A template says which credentials its agent needs in `template.yaml`: `credentials:` lists the variable **names**, and the optional sibling `credential_setup:` describes each one.
- **Setup Checklist** -- The per-variable view under Settings › Credentials: what this agent needs, which are already set, and where to get the missing ones.
- **Encrypted Storage** -- Credentials can be exported to `.credentials.enc` files (AES-256-GCM encryption) for backup and import.

## How It Works

### The Setup Checklist

Open the agent detail page, click the **Settings** tab and pick **Credentials** in the rail, directly under General (`?tab=settings&section=credentials`; an old `?tab=credentials` link lands there too). The pane holds the checklist, which answers three questions per credential:

| Column | Where it comes from |
|--------|---------------------|
| **What does this agent need?** | The declaration in the agent's *live* workspace `template.yaml` — so a forked or hand-edited agent reports its actual requirements, not its original template's |
| **Is it set?** | A bounded probe of the agent's own `.env`, reporting key **names** that have a non-empty value. Values are never read or transmitted. |
| **Where do I get it?** | The template author's `setup_url`, rendered with a canonical host so the link's label can never disagree with its destination |

Fill in the values you have and submit — the checklist writes through the same owner-gated injection path as everything else in this section.

The checklist renders even when the agent is stopped: you can see what an agent will need before starting it, with the live-status column honestly reported as unavailable. If the status probe fails, you are told so — a failed probe is never shown as "nothing configured".

Reading this checklist is **owner-only and human-only**: it is an operator surface, and agent-scoped API keys are rejected.

### Declaring credentials in a template

```yaml
credentials:
  env_file:
    - OPENAI_API_KEY
  mcp_servers:
    slack:
      env_vars:
        - SLACK_BOT_TOKEN

credential_setup:
  - name: OPENAI_API_KEY
    title: OpenAI API key
    description: Lets the agent call OpenAI models directly.
    required: true
    secret: true
    setup_url: https://platform.openai.com/api-keys
```

`credentials:` is names-only and will never accept per-variable objects — that is what keeps older Trinity versions able to read a newer template. All the human-facing detail lives in `credential_setup:`, where each entry may carry `title`, `description`, `required`, `secret`, `format`, `setup_url`, and a non-secret `default`.

Two rules make the pair safe:

- Every `credential_setup:` entry **must** name a variable that `credentials:` declares. An entry naming anything else is dropped with a named error; its valid siblings survive.
- Both keys are read tolerantly. A malformed block produces named errors in the template catalogue and the compatibility report rather than emptying the catalogue or failing the agent's creation.

`secret` defaults to **true** and `setup_url` must be `https` with no embedded userinfo, so a credential is masked until an author says otherwise and a setup link cannot impersonate a vendor domain.

The full contract is published at [`docs/schemas/trinity-agent-credentials.schema.json`](../../schemas/trinity-agent-credentials.schema.json).

### Adding credentials

Add credentials using one of four methods in **Settings › Credentials**:

- **Setup checklist** -- Per-variable inputs, with descriptions and setup links.
- **Quick Inject** -- Paste `.env`-style KEY=VALUE pairs; they are merged into the agent's `.env`.
- **Upload Credential File** -- Upload one file to a destination path (service-account JSON, TLS certs and keys, kubeconfig, SSH keys — see [Which Files Can Be Injected](#which-files-can-be-injected)).
- **Import from Git** -- Decrypt and inject the `.credentials.enc` backup in the agent's workspace; **Export to Git** writes it.

The credential file list says what it could actually read. On a stopped agent it says the agent is stopped instead of listing files as *Not present*; a failed first read shows the error with a retry; and an agent with no `.env` yet offers **Quick Inject** or **Add .env** as the next step. If the agent's `.env` is not plain UTF-8 text, the pane will not open it for editing and refuses to save over it, because every save rewrites the whole file and would replace every credential already in it.

Values are stored exactly as you type them, including quotes and backslashes (a Windows path such as `C:\path\new` survives later saves of other credentials unchanged), and an MCP server rendered from `.mcp.json.template` receives the same value the agent's runs see.

**Hot-reload:** paste or edit credentials on a running agent. The `.env` file is updated and the agent's next run sees the new values. No restart needed.

**Restarts keep what you injected.** The `.env` generated from the template at creation is only a seed: on each start the container copies it into the workspace **only if no `.env` is there yet**. Values you added or changed later — and an `.env` you deliberately emptied — are left as they are.

MCP server configuration is different. An `.env` injection does not rewrite `.mcp.json`; to change an MCP server's credential on a running agent, inject an updated `.mcp.json` directly (it is structurally validated first).

### A credential an agent asks for in the chat

Someone who works with an agent only in the Workspace has no Credentials section. When the agent needs a key, it asks for it **by name** with `ask_for_credential`, and the ask appears in the conversation (and in the Inbox) as a **secret field**: the variable's name, a masked input with **Show**/**Hide**, and **Send**.

![A Needs a credential card in a Workspace chat: the credential's name, the agent's reason, a masked field with Show and Send, and a note that the value never appears in the chat](../../screenshots/workspace-credential-ask.webp)

- Type or paste the value and press **Send**. The field empties at once; the value is stored in the agent's `.env` under that name and the agent's next turn reads it from its environment. No restart is needed.
- The conversation then shows **NAME provided**. The value does not appear in the chat, in the ask's answer, in the agent's wake or in the audit log, which records only the name.
- If the agent is stopped, nothing is stored: start it, then send again. Other refusals say what happened in the card.
- An agent can ask only for a secret: the variable's name ends in `_API_KEY`, `_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD`, `_PASSPHRASE`, `_PAT` or `_CREDENTIAL`. A variable that is not a secret, such as a URL, a path or a program option, is set by the agent's owner in **Settings › Credentials**; the agent's request is refused and says so. The same goes for a credential whose name ends another way, such as `AWS_ACCESS_KEY_ID`, `TWILIO_ACCOUNT_SID`, `DB_PASS` or `GOOGLE_APPLICATION_CREDENTIALS`: the owner sets it there. The OpenCode runtime's documented `.env` settings that are not a secret (model lists, image and context switches, the stall watchdog) are the one exception; the secret field still needs a value of at least 8 characters, so a number or a yes/no setting is set by the owner. Names the platform sets itself, such as `GITHUB_PAT` or anything starting with `TRINITY_` or `GIT_`, cannot be asked for, nor can a name the agent's own tools read to sign in: `GH_TOKEN`, `GITHUB_TOKEN`, anything starting with `ANTHROPIC_`, `CLAUDE_`, `CODEX_` or `GEMINI_`, the agent's own model key (`OPENAI_API_KEY` on a Codex or OpenCode agent, `GOOGLE_API_KEY` on a Gemini agent, an OpenCode provider's key), and on an OpenCode agent the web search accounts (`EXA_API_KEY`, `PARALLEL_API_KEY`). The owner sets those in **Settings › Credentials**. Such a request is normally refused before anyone is asked; if a card for one reaches you anyway, it says so, turns its field off, and you can dismiss it.
- The field opens for one person: the agent's primary contact when the agent is in their Workspace (shared with them, or their own), otherwise the agent's owner. A deactivated account, or a person blocked from the Workspace, cannot open the field. If neither can open the agent, the agent's request is refused and nothing waits unseen. The refusal tells the agent what to ask for: an admin makes sure the agent is shared with its primary contact and that they can sign in, assigns a primary contact when there is none, or checks the owner's access to the Workspace when the owner is the primary contact; then the agent asks again. A system agent is in nobody's Workspace, so an admin sets its credential directly. When Trinity could not check who can open the agent, the refusal says so and the agent tries again in a few minutes.
- A credential request written to the agent's queue file (`type: "credential"`) follows the same rule: Trinity picks the person, and an address the agent wrote is ignored. A request nobody can fill is not filed; it stays in the file until someone can open the agent (see [Approvals](../automation/approvals.md#authoring-limits)).
- **A credential for an agent on another Trinity.** An agent can ask for a key that belongs to another agent on a different Trinity instance. The field then says where the value goes — *for the agent `<name>` on the Trinity at `<host>`* — and **Send** delivers it straight there: it is merged into that agent's `.env` on the other instance, and nothing is kept on this one. The asking agent is told only that it was delivered. See [Delivering to another Trinity](#delivering-a-credential-to-another-trinity) below.
- A credential ask can only be answered through this field. The Operations page shows it without a reply box, and **Dismiss** still ends it without giving the value.
- **Do not paste a secret into the chat as a message.** The Workspace refuses a message that looks like a key or token (*That looks like a secret. Nothing was stored.*), keeps no copy of it — not in the conversation, not as a draft — and points you to the secret field. Ask the agent to request the credential so the field opens.

### Delivering a credential to another Trinity

`ask_for_credential` takes an optional `destination` naming an agent on another Trinity instance. The recommended form names an instance an admin has registered:

```
ask_for_credential(name="OP_SERVICE_ACCOUNT_TOKEN", why="...",
                   destination={"instance": "partner-trinity", "agent_name": "billing-agent"})
```

- `instance` is the **name** of an entry in **Settings → Integrations → Outbound A2A endpoints** (see [A2A Protocol → Outbound endpoints](../integrations/a2a-protocol.md#outbound-endpoints)). Outbound A2A must be switched on, and the entry must hold a bearer credential: the platform delivers under that stored key, and the asking agent never sees it.
- **The stored key needs inject rights on the receiving instance.** Delivery calls that instance's `POST /api/agents/{agent}/credentials/inject` with `mode: "merge"`, which is owner-only there, so the key must be a user-scoped key of that agent's owner (or an admin) on the other instance. A key without that right refuses every delivery with `destination_key_refused`.
- **Whoever holds the entry reaches with its key.** Any agent on this instance that may use the registered entry can ask for a credential to be delivered under it, so register only Trinity instances you trust, with a key no broader than the job needs.
- An older form, `{instance_url, agent_name, key_env}`, names a variable in the asking agent's own `.env` that holds its key to the other instance. It still works; use the registered-instance form for new agents.

Refusals when the ask is raised come back to the agent as a `422` naming the reason: `destination_invalid` (both forms or neither), `destination_outbound_disabled`, `destination_not_approved` (no registered instance by that name), `destination_instance_no_credential` (the entry has no stored key), and for the older form `destination_key_env_invalid` (the variable named by `key_env` must end in `_API_KEY`, `_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD`, `_PASSPHRASE`, `_PAT` or `_CREDENTIAL`, and cannot be one the platform sets or a tool reads for its own account, including the asking agent's own model key, such as `OPENAI_API_KEY` on a Codex agent), `destination_key_env_missing` / `destination_key_invalid`. Refusals at delivery are shown to the person in the card, and nothing is stored: `destination_not_approved` with the reason `instance_moved` (the entry now points somewhere else — the agent should ask again), `destination_key_env_invalid` (the variable the agent named for its key cannot carry one; dismiss the ask), `destination_key_refused`, `destination_agent_missing`, `destination_name_refused` (the other instance will not set that variable for its agent, for example the agent's own model key there: sending again cannot change it, so the card turns its field off and you dismiss the ask), and `destination_unreachable` or `destination_unconfirmed` when the other instance did not answer clearly. Each delivery is written to the audit log with the credential's name, the destination host and agent, and the outcome — never the value.

### Who can read credential files

Reading an agent's credential files — `.env`, `.mcp.json`, key and certificate files, SSH and cloud credentials, the runtimes' login files — is for the agent's **owner** or an **admin**, signed in or with their own `user` key. Someone the agent is shared with keeps chatting with it, and the agent keeps using its credentials, but opening one of these files shows a message saying who to ask. Agent, system and connector keys cannot read them. When the Credentials section cannot read a file it shows the server's message beside the file list and does not open the editor. The full list of files and the Files tab's behaviour are in [Agent Files → Reading credential files](../agents/agent-files.md#reading-credential-files).

### Credential Pattern in the Agent

```
.env                    # Source of truth (KEY=VALUE)
.mcp.json.template      # Template with ${VAR} placeholders (in `env` blocks only)
.mcp.json               # Rendered at agent start from template + .env
```

When the agent starts, Trinity adds each server declared in `.mcp.json.template` that is **missing** from `.mcp.json`, filling `${VAR}` placeholders inside the server's `env` block from `.env`. Three rules apply:

- **Merge, never overwrite.** A server already in `.mcp.json` is left exactly as it is, including one you edited and the platform's own `trinity` entry. Rotating a value in `.env` therefore does not update an MCP server that was already rendered; inject an updated `.mcp.json`, or remove that server entry and restart the agent.
- **Missing values withhold the server.** A server whose placeholders cannot be resolved is left out, with the reason in the agent's logs. It is never written with blank values.
- **Each server is validated on its own.** One invalid server does not cost the agent the others.

### Which Files Can Be Injected

Injection accepts a curated set of credential file types, not just `.env`. Anything outside the allow-list — and anything on the deny-list — is rejected with a 400.

**Allowed:**

| Path | Typical use |
|------|-------------|
| `.env`, `.credentials.enc`, `.mcp.json` | Core credential files (workspace root only) |
| `.config/gcloud/**` | Google Cloud SDK credentials / service-account JSON |
| `.kube/config` | Kubernetes kubeconfig |
| `*.pem`, `*.key`, `*.crt`, `*.cert`, `*.p12`, `*.pfx` | TLS certificates and private keys |
| `.ssh/id_*` | SSH key pairs (keys only — not `authorized_keys` or `config`) |

**Always blocked** (deny takes precedence): anything executed or sourced at startup — shell startup files (`.bashrc`, `.profile`, `.zshrc`, …), agent instruction files (`CLAUDE.md`, `AGENTS.md`, `.claude/**`), `.mcp.json.template`, `.ssh/authorized_keys` / `.ssh/config`, `.git/**` and `.gitconfig`, anything under `bin/`, plus absolute paths and `..` traversal. `.mcp.json` content is structurally validated before it is written.

**Binary credentials** (certificates, keystores, service-account bundles) round-trip as base64 via the `files_b64` field on the inject endpoint.

### Export and Import

- **Export** creates an encrypted `.credentials.enc` file for backup. It captures the **full injected credential set** — every allow-listed credential file present in the agent (discovered live), text and binary alike — not just `.env` and `.mcp.json`.
- **Import** decrypts and injects credentials from an encrypted file. The archive is re-validated against the same path policy on the way in.
- **A committed `.credentials.enc` is imported by the platform, not by the agent's startup script.** The platform decrypts it once the agent is ready. It does not do so on installs with no encryption key; then the startup log says "Found .credentials.enc but no .env: this script does not decrypt it." An operator first sets `CREDENTIAL_ENCRYPTION_KEY` to the key the archive was written with and restarts the backend; the platform then imports it at the agent's next start, or the owner, signed in, imports it at once with **Import from Git** under Settings › Credentials. The credentials persist from then on.

### Rotating the Encryption Key

The platform encryption key (`CREDENTIAL_ENCRYPTION_KEY`) can be rotated online, with zero downtime and no data loss:

1. Back up the database (`scripts/deploy/backup-database.sh`).
2. Generate a new key: `python3 -c "import secrets; print(secrets.token_hex(32))"`.
3. In `.env`, set the new key as `CREDENTIAL_ENCRYPTION_KEY` and move the previous key to `CREDENTIAL_ENCRYPTION_KEY_SECONDARY` (a decrypt-only fallback).
4. Restart the backend — existing secrets keep decrypting via the secondary key; all new writes use the new key.
5. Re-encrypt persisted secrets onto the new key: `docker compose exec backend python scripts/deploy/rotate-credential-key.py` (dry-run), then re-run with `--apply`.
6. Remove `CREDENTIAL_ENCRYPTION_KEY_SECONDARY` from `.env` and restart.

The sweep re-encrypts every database-persisted token (subscriptions, channel bot tokens, GitHub PATs, payment credentials). Per-agent `.credentials.enc` files re-encrypt onto the new key on their next credential operation; they keep opening via the secondary key until then. Full runbook: `docs/migrations/CREDENTIAL_KEY_ROTATION.md`.

### Credential Vault

The vault holds named credentials once, encrypted (AES-256-GCM), and grants them per agent. An agent asks for a granted value by name at runtime; nothing is written into its `.env`.

**As an admin**, open **Settings → Vault** (the tab appears only on an instance where the vault is enabled). Click **Add a credential**, then open its **Grants** and **Grant** it to the agents that may read it; **Revoke** takes a grant back and **Delete** removes the entry. Values are never shown again after you save them. After rotating the platform encryption key, the **Key-rotation maintenance** disclosure re-encrypts every entry; entries encrypted under a key the instance no longer has are counted so you can restore the previous key as `CREDENTIAL_ENCRYPTION_KEY_SECONDARY` and re-encrypt. Managing entries and grants requires an administrator signed in interactively — an API key of any scope is refused.

**From inside an agent**, two MCP tools exist in every build:

- `list_available_credentials()` — the names, descriptions, and kinds this agent has been granted. Never a value. An empty list means nothing has been granted.
- `fetch_credential(name, execution_id?)` — the plaintext value of one granted credential. Deny-by-default: an ungranted or unknown name returns `not_granted: true`, and there is no way to discover names you were not granted.

Where the vault is not available — an instance without the entitlement, or a call made without an agent-scoped key — the tools do not error. `list_available_credentials` returns `enabled: false` with a reason, and `fetch_credential` returns `success: false` with a flag that distinguishes *not granted*, *needs an agent key*, and *not available on this platform*.

**What happens to the value.** The credential reaches the agent live, as a plain tool result, because that is what the agent needs to do its work. Trinity then scrubs that value out of everything it persists from the turn — the transcript, the execution log, the response and error columns, notifications, channel completion reports, and the cached response replayed to duplicate requests — replacing every occurrence (raw, JSON-escaped, and base64) with `***REDACTED***`. The scrub runs alongside the existing pattern-based sanitizer, not instead of it. Two honest limits: it covers what the platform stores, not the agent's own in-container session files, and it applies to values fetched within the last 24 hours.

### Platform-level credentials

The credentials the platform itself holds — the Anthropic API key, platform GitHub PAT, Resend email key and Gemini key (**Settings → Integrations → API Keys**; see [Platform Keys](platform-keys.md)), and the Slack app token, client secret, and signing secret (**Settings → Integrations → Slack Integration**) — are stored AES-256-GCM encrypted at rest, never in cleartext. An install upgraded from an older release re-encrypts a leftover cleartext row the first time it is read and deletes the cleartext copy, so a restored old backup or a direct database write cannot leave a plaintext value behind for long.

The generic settings route refuses to store a secret in the clear: `PUT /api/settings/{key}` for any of those keys, or for any credential-shaped key (`*_api_key`, `*_token`, `*_secret`, `*_pat`, `*_password`, `*_credentials`), answers `422` and names the dedicated route to use. The Slack **client ID** is a reviewed exemption — it is a public OAuth identifier that appears verbatim in the authorize URL.

Encryption protects the database going forward only. Backups taken before the upgrade still hold the plaintext values, so an upgrading install should rotate those tokens — runbook: [`SECRET_SETTINGS_ENCRYPTION_2026-08.md`](../../migrations/SECRET_SETTINGS_ENCRYPTION_2026-08.md).

### Security

Credential values are never logged. All operations use structured logging with values masked.

The agent's output sanitizer also removes the values of its own credential variables from replies, logs and execution records. Plain configuration values are left visible: a variable whose name ends in a non-secret suffix (`_HOST`, `_DOMAIN`, `_PORT`, `_REPO`, `_BRANCH`, `_ORG`, `_WORKSPACE`, `_REGION`, `_PROJECT`, `_URL`, `_URI`, `_ENDPOINT` and similar) is not redacted when its value is a plain hostname, name or URL, so a link the agent writes keeps its host. A name that also contains a secret word (`KEY`, `TOKEN`, `SECRET`, `PASS`, `AUTH`, `HOOK`, …), such as `SLACK_WEBHOOK_URL`, is still redacted, and so is a value carrying credentials or a token-shaped path.

## For Agents

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/credential-requirements` | GET | Per-variable checklist: declaration joined against live set/missing status. Owner-only and human-only; rate-limited. Returns a degraded body (not an error) for a stopped agent. |
| `/api/agents/{name}/credentials/status` | GET | Check credential files |
| `/api/agents/{name}/credentials/inject` | POST | Inject files directly. `mode: "merge"` with `env: {NAME: value}` instead sets just those `.env` variables and keeps every other line |
| `/api/agents/{name}/credentials/export` | POST | Export to `.credentials.enc` |
| `/api/agents/{name}/credentials/import` | POST | Import from encrypted file |
| `/api/agents/{name}/credentials/env-drift` | GET | Per-variable drift between the agent's `.env` and the environment its running process actually has (variable names only). Owner-only and human-only; a stopped agent returns `agent_not_running` rather than an error. On an OpenCode agent each row also says whether the agent's runs leave the name out (`refused_for_spawn`, `last_refused_at`); see [Agent runtimes](../agents/agent-runtimes.md). |
| `/api/credentials/encryption-key` | GET | The platform encryption key, for decrypting an exported `.credentials.enc` elsewhere. Admin-only |

The inject, export, import, checklist, and drift routes are owner-only **and human-only** — an agent-scoped API key is rejected, so a prompt-injected agent cannot read or rewrite its own credential set.

### MCP Tools

- `get_credential_status(name)` -- Check credential file status.
- `inject_credentials(name, credentials)` -- Inject credentials into the agent. The agent's owner or an admin only, signed in or with their own user-scoped key; an agent's own key and the system key are refused.
- `export_credentials(name)` -- Export credentials to encrypted file. The agent's owner or an admin only, signed in or with their own user-scoped key.
- `import_credentials(name)` -- Import credentials from encrypted file. Importing takes a signed-in session, so an MCP API key is refused: use **Import from Git** under Settings › Credentials.
- `get_credential_encryption_key()` -- Retrieve the encryption key. An administrator only, with a user-scoped or system-scoped key.
- `list_available_credentials()` / `fetch_credential(name)` -- Read a granted vault credential at runtime (see [Credential Vault](#credential-vault)).
- `ask_for_credential(name, why, destination?)` -- The calling agent asks for a secret by name. Trinity picks who is asked (the agent's primary contact, or its owner when the primary contact cannot open the agent in their Workspace); they fill a masked field in their Workspace (see [A credential an agent asks for in the chat](#a-credential-an-agent-asks-for-in-the-chat)). With `destination`, the value is delivered to an agent on another Trinity instead (see [Delivering a credential to another Trinity](#delivering-a-credential-to-another-trinity)).

The credential tools are human-only, and each is listed only to the key scopes its route admits: `inject_credentials` and `export_credentials` to your own user-scoped key, `get_credential_encryption_key` to a user-scoped or system-scoped key (the backend then admits an administrator only), and `import_credentials` to no key, because it takes a signed-in session. An agent-scoped key is shown none of them. If one of them is refused, the tool returns `{"success": false, "error": "…"}` with `human_only`, `admin_only` or `not_authorized` set, rather than an error string.

## See Also

- [Agent Configuration](../agents/agent-configuration.md)
- [Platform Keys](platform-keys.md) — the Claude, GitHub, email and Gemini keys the platform itself holds
- [Subscription Credentials](subscription-credentials.md)
- [OAuth Credentials](oauth-credentials.md)
