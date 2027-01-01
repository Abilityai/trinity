# Trinity Compatible Agent Guide

> **Comprehensive guide** for creating and deploying Trinity-compatible agents.
>
> This document covers template structure, inter-agent collaboration, and best practices.

---

## Table of Contents

1. [Overview](#overview)
2. [Required Files](#required-files)
3. [Directory Structure](#directory-structure)
4. [template.yaml Schema](#templateyaml-schema)
5. [Declaring Credentials](#declaring-credentials)
6. [CLAUDE.md Requirements](#claudemd-requirements)
7. [Runtime Options](#runtime-options)
8. [Credential Management](#credential-management)
9. [Inter-Agent Collaboration](#inter-agent-collaboration)
10. [Shared Folders](#shared-folders)
11. [Platform Skills](#platform-skills)
12. [Custom Metrics](#custom-metrics)
13. [Agent Dashboard](#agent-dashboard)
14. [Operator Communication Is Asynchronous](#operator-communication-is-asynchronous-fire-and-park--1402)
15. [Memory Management](#memory-management)
16. [Content Folder Convention](#content-folder-convention)
17. [Package Persistence](#package-persistence)
18. [Compatibility Checklist](#compatibility-checklist)
19. [Migration Guide](#migration-guide)
20. [Best Practices](#best-practices)
21. [Autonomous Agent Design](#autonomous-agent-design)

---

## Overview

Trinity deploys agents from GitHub repositories or local directories. The platform reads template metadata, extracts credential requirements, injects secrets and platform capabilities at runtime, and starts the agent container.

**What makes an agent "Trinity-compatible"?**

- Follows the required file structure (`template.yaml`, `CLAUDE.md`, etc.)
- Uses placeholder syntax for credentials (`${VAR}` in `.mcp.json.template`)
- Keeps domain-specific logic in agent, lets platform handle orchestration
- Never commits secrets to the repository

---

## Required Files

### 1. `template.yaml` (Required)

Metadata file that Trinity reads to understand your agent.

```yaml
# Required fields
name: my-agent                    # Unique identifier (lowercase, hyphens ok)
display_name: "My Agent"          # Human-readable name for UI
description: "What this agent does"

# Resource limits (optional — omit to inherit the platform default that the
# instance admin sets under Settings; declare them only when this agent needs
# something other than that default, since a value here OVERRIDES what a
# manifest or API caller asks for)
resources:
  cpu: "2"                        # 1, 2, 4, 8 or 16 (string)
  memory: "4g"                    # 1g, 2g, 4g, 8g, 16g or 32g
```

See [template.yaml Schema](#templateyaml-schema) for complete field reference.

### 2. `CLAUDE.md` (Required)

Agent instructions that Claude Code reads. This is your agent's "brain" - it defines behavior, workflows, available tools, and constraints.

```markdown
# Agent Name

## Purpose
What this agent does...

## Available Tools
- Tool 1: description
- Tool 2: description

## Workflows
How the agent should approach tasks...

## Constraints
What the agent should NOT do...
```

See [CLAUDE.md Requirements](#claudemd-requirements) for guidelines.

### 3. `.mcp.json.template` (Required if using MCP servers)

MCP server configuration with credential placeholders. At container startup Trinity renders this file into `.mcp.json`, replacing `${VAR}` with values from the credential store (#2007).

```json
{
  "mcpServers": {
    "server-name": {
      "command": "npx",
      "args": ["-y", "@org/mcp-server"],
      "env": {
        "API_KEY": "${API_KEY}",
        "API_SECRET": "${API_SECRET}"
      }
    }
  }
}
```

**Important:**
- Use `${VAR_NAME}` syntax for credential placeholders — **inside `env` blocks only**
- `${VAR:-default}` is also supported (the default is used when the credential is unset)
- Never commit actual secrets
- Server names must match `credentials.mcp_servers` keys in `template.yaml`

**Where substitution happens, and what happens when it can't**

Trinity substitutes **only inside `env`**. A `${VAR}` in `args` or `command` is
**not** expanded, because the MCP config validator rejects both: a bare `$` in
`args` reads as a shell metacharacter, and `command` must be a literal entry
from the runtime allowlist (`npx`, `uvx`, `python`, `python3`, `node`, `bun`,
`deno`, `docker`). Letting a credential value become the executed command is the
config-injection class Trinity closed deliberately — so if you need a path,
pass it through `env` and read it in your server, or use `uvx <package>` rather
than an absolute interpreter path.

Rendering is **merge-only and refuse-on-doubt**:

- A server already present in `.mcp.json` is left untouched — including the
  `trinity` entry Trinity injects, and anything you edited by hand. Re-running
  is a no-op, so a restart never reverts your changes.
- A server whose placeholders cannot be resolved (no such credential, or the
  value is empty) is **withheld**, not configured with a blank value. The
  reason is logged to the agent's container output, one line per withheld
  server.
- A server the validator rejects is withheld the same way, with the validator's
  own reason — so `"command": "uv"` tells you `uv` is not in the allowlist
  rather than failing later at exec time.

The rest of the servers install normally: one bad entry never costs you the
good ones.

### 4. `.env.example` (Recommended)

Documents all required environment variables. Helps users understand what credentials are needed.

```bash
# MCP Server Credentials
API_KEY=your-api-key-here
API_SECRET=your-api-secret-here

# Script/Tool Credentials
OTHER_VAR=value
```

### 5. `.gitignore` (Required)

Must exclude secrets, instance-specific files, and large content.

> **Source of truth**: this list mirrors `_GITIGNORE_PATTERNS` in
> `src/backend/services/git_service.py`. The Python constant is the
> source of truth — the platform reconciles your `.gitignore` against it on
> init, at creation, and again on every Push. A unit test
> (`tests/unit/test_github_init_gitignore.py::test_doc_and_constant_in_sync`)
> asserts the two are the same set, in both directions.

```gitignore
# Shell init / history (instance-specific)
.bash_logout
.bashrc
.profile
.bash_history
.sudo_as_admin_successful

# Credentials - NEVER COMMIT
.env
.env.*
.mcp.json
.gemini/settings.json
.gemini/oauth_creds.json
.gemini/installation_id
.gemini/google_accounts.json
.gemini/gemini-credentials.json
.gemini/mcp-oauth-tokens.json
.gemini/a2a-oauth-tokens.json
.codex/auth.json
.codex/.credentials.json
credentials.json
*.pem
*.key

# Instance-specific directories - DO NOT COMMIT
.cache/
.local/
.npm/
.ssh/
.trinity/*
!.trinity/pre-check
!.trinity/post-check
!.trinity/pre-snapshot
!.trinity/setup.sh
!.trinity/persistent-processes.allow
!.trinity/brain-orb/
!.trinity/pipelines/
!.trinity/plugins.yaml
.tmp/
.trinity-clone-tmp/

# Large generated content - DO NOT COMMIT
content/

# Documents people hand the agent - DO NOT COMMIT (abilityai/trinity-enterprise#1373)
# One folder per person under inbox/, one per session under uploads/.
# Subfolders only. Keep one with !inbox/<folder>/<file> (no leading slash).
/inbox/*/**
/uploads/*/**

# Bulk data / deps / cache / index dirs - DO NOT COMMIT (#1596)
# These churn on every run and bloat .git unboundedly under auto-sync.
# Git sync is for code + state, not datasets/indexes/deps — those belong
# in data_paths (#1169). Negate per-repo if genuinely needed (e.g. !keep.db).
node_modules/
.venv/
venv/
__pycache__/
*.pyc
*.pyo
.pytest_cache/
.mypy_cache/
.ruff_cache/
.ipynb_checkpoints/
*.sqlite
*.sqlite3
*.db

# Claude Code - commit commands/skills/agents, exclude runtime data
.claude.json
.claude.json.backup
.claude/projects/
.claude/statsig/
.claude/todos/
.claude/debug/
.claude/sessions/
.claude/shell-snapshots/
# Conversations the runtimes keep (abilityai/trinity-enterprise#1845). GEMINI.md
# and .gemini/commands/ stay committable; .gemini/tmp/ includes the Gemini CLI's
# private project memory.
.gemini/tmp/
.gemini/history/
.claude/history.jsonl
.codex/sessions/
.codex/history.jsonl
.claude/projects/**/*.jsonl
.claude/plugins/
# .claude/settings.json is NOT ignored: it is your project settings and may be
# committed (ent#708). Trinity keeps it out of a commit only when it carries
# container paths (/opt/trinity/ hooks, which brick a clone made outside the
# container, #2036) or credential-bearing keys (env, apiKeyHelper, awsAuthRefresh,
# awsCredentialExport, gcpAuthRefresh, otelHeadersHelper) — on disk either way.
.claude/remote-settings.json
.claude/policy-limits.json
.claude/policy-limits.json.stamp.json
.claude/backups/
.claude/.last-cleanup
# Keep: .claude/commands/, .claude/skills/, .claude/agents/

# Temporary files
*.log
*.tmp
.DS_Store

# Local overrides
*.local.md
*.local.json
!.env.example
!.mcp.json.template
```

**What to commit from `.claude/`:**
- ✅ `.claude/commands/` - Slash commands
- ✅ `.claude/skills/` - Skills (seeded to platform library on first deploy)
- ✅ `.claude/agents/` - Sub-agents
- ✅ `.claude/settings.local.json` - Claude Code settings

**What NOT to commit from `.claude/`:**
- ❌ `.claude/projects/` - Session data
- ❌ `.claude/statsig/` - Analytics
- ❌ `.claude/todos/` - Temporary todo lists
- ❌ `.claude/debug/` - Debug logs
- ❌ `.claude/sessions/` - Per-session state
- ❌ `.claude/shell-snapshots/` - Shell environment snapshots

#### How the platform merges this list into your `.gitignore` (#2529)

Every sync **rewrites** your `.gitignore` into three parts, in this order:

```
# >>> Trinity default ignore rules — managed; your own rules go BELOW and win (#2529) >>>
   ... the list above, minus the protected ones ...
# <<< Trinity default ignore rules <<<

   ... YOUR rules, in the order you wrote them ...

# >>> Trinity protected rules — managed; NOT overridable (...) >>>
   ... credentials + stored conversations + platform-authored .trinity/ paths ...
# <<< Trinity protected rules <<<
```

Both managed regions are rewritten on every sync. Do not edit inside them —
edit between them.

**Overriding a default.** Git is last-match-wins, so a negation you write in the
middle region beats the defaults block above it. Since #2529 it **no longer has
to be the last line of the file** — anything below the defaults block wins.
Write, for example:

```gitignore
!keep.db          # override the canonical *.db
!important.log    # override the canonical *.log
```

**What you cannot override.** The protected floor sits *below* your rules, so
these win no matter what you write:

- the credential patterns (`.env`, `.env.*`, `.mcp.json`, `credentials.json`,
  `*.pem`, `*.key`, `.ssh/`) — an inert `!.env` or `!.ssh` that suddenly went live
  on an unattended 15-minute auto-sync would push a live secret (or an SSH private
  key) into your own repo, so the platform refuses;
- the conversations the runtimes store (`.gemini/tmp/`, `.gemini/history/`,
  `.codex/sessions/`, `.codex/history.jsonl`, `.claude/history.jsonl` and the
  `.jsonl` files under `.claude/projects/`) — what people wrote to your agent. The
  rest of `.claude/projects/` is an ordinary default. To sync Claude Code's memory
  notes, and nothing else in there, write:

  ```gitignore
  !.claude/projects/
  .claude/projects/*/*
  !.claude/projects/*/memory/
  ```
- `.trinity/*` and the `!` re-includes for the paths the platform itself authors
  and reads back (`pre-check`, `post-check`, `pre-snapshot`, `setup.sh`,
  `persistent-processes.allow`, `brain-orb/`, `pipelines/`, `plugins.yaml`) — a
  broad rule of yours (`*.sh`, `*.yaml`, `*.json`) must not silently stop your
  own hooks from being committed.

`!.env.example` and `!.mcp.json.template` are *in* the floor, so those two files
are always committable — which is what compatibility check **F-004** requires.

**One honest git limitation.** A negation cannot re-include a file whose
**parent directory** is excluded: git never descends into an excluded directory,
so the negation is inert *wherever* you put it. This applies to every dir-form
rule in the list above — `content/`, `node_modules/`, `.venv/`,
`.claude/projects/`, `.claude/plugins/`, `.cache/`, and the rest:

```gitignore
content/            # canonical
!content/keep.md    # INERT — git never looked inside content/
```

The workaround is to keep the file outside the excluded directory. When this
bites you, the sync now **tells you**: its result carries
`shadowed_negations`, e.g. `"!content/keep.md -> content/"`.

**Documents people send you** (abilityai/trinity-enterprise#1373). The platform
writes a person's Workspace drops to `inbox/<person>/` and chat, public-link
and channel attachments to `uploads/<session>/`, inside your repository root.
`/inbox/*/**` and `/uploads/*/**` keep them out of git — the subfolders only,
so a file you write directly under `inbox/` still syncs. Being ignored also
spares them from a force-replace pull, which deletes untracked files that are
not ignored. These rules are contents-form, so a per-file negation works; write
it **without** a leading slash, and for a file one folder deeper re-include the
folder first:

```gitignore
!inbox/ada-1a2b3c4d/contract.pdf
!inbox/ada-1a2b3c4d/signed/
!inbox/ada-1a2b3c4d/signed/final.pdf
```

The simpler way to keep one is to copy it into a folder you commit (`docs/`,
`knowledge/`, …). A folder of your own under `inbox/` or `uploads/` is ignored
too, and if it was committed it is untracked like a person's drop (see below),
with an alert naming it; negate it as above to keep it. `uploads/` files live
only on the agent's volume; they do not survive a re-clone onto a fresh host.

*Documents committed before these rules.* On the agent's next **start**, if it
auto-syncs, or its next **Push**, the platform untracks them (index only — the
files stay on disk), and the next sync commits the deletion; the operator queue
gets an alert naming the paths. The untrack at start covers these two patterns
and nothing else: it is the one exception to the rule that starting an agent
only merges `.gitignore` and leaves untracking to a Push (#2069), because a
never-Pushed auto-sync agent would otherwise re-commit a re-dropped document of
the same name on every cycle. A `git pull` in any other clone of the repo then
deletes those files from that clone's working tree. **History is not
rewritten**: copies already pushed stay in the repo's history. Removing them is
the owner's call — rewrite the history (`git filter-repo` or BFG, then a
force-push), or make the repository private — and Trinity never does it for
you.

**Recovering a file a sync already untracked.** The sweep only touches the
index, so the file is still on disk. Two steps:

```bash
# 1. Negate it in your .gitignore. Appending is fine — the next sync moves the
#    line into the user region for you, where it beats the defaults block.
echo '!path/to/file' >> .gitignore

# 2. Re-add it once — it was ignored, so a plain `git add` will skip it
git add -f path/to/file
```

After that the next sync keeps it: once the negation is effective, the file is
no longer "tracked but ignored", so nothing untracks it again. If step 1 does
not take effect, the file's parent directory is excluded — see the limitation
above.

**Knowing it happened at all.** A sync's result names what it removed
(`removed_paths`), what it newly un-ignored and is about to commit
(`unignored_paths`), and which of your negations a managed rule defeated
(`shadowed_negations`). A sync that changes what is tracked — in **either**
direction, untracked *or* newly committed — also files an operator-queue entry,
so an unattended 15-minute cycle is not silent. Watch `unignored_paths` in
particular: those files were ignored before this sync and are now in your
repository's history, so if one turns out to be a secret, rotate it rather than
just deleting the file.

**Note on Skills**: Skills in templates are seeded to the **Platform Skills Library** on first deployment, then managed centrally. See [Platform Skills](#platform-skills).

---

## Directory Structure

This is a convention, not a mechanism. The platform reads and writes a fixed set of paths by name; everything else is yours to arrange. Two facts shape it: inside the container the git repo root is `/home/developer` (`$HOME`, #1703), and that directory is a durable volume that outlives the container (it survives stop/start, recreate and image upgrades). So the useful question for any folder is not "where does it go in the tree" but "which zone is it in".

### Recommended workspace layout

Three zones: **Ⓟ platform-owned** (the platform reads or writes it by path — do not rename or reorganise it), **Ⓒ committed** (your agent, versioned in git) and **Ⓥ volume-only** (lives on the durable volume, never committed).

```text
/home/developer/                   # repo root = $HOME (#1703); a durable volume
├── .gitignore               Ⓒ     # derived from the zones, see below
├── CLAUDE.md                Ⓒ     # agent instructions
├── README.md                Ⓒ     # human documentation
├── template.yaml            Ⓒ     # Trinity metadata + credential schema
├── .mcp.json.template       Ⓒ     # MCP config with ${VAR} placeholders (.mcp.json is derived, never committed)
├── .env.example             Ⓒ     # documents required credentials (.env itself is never committed)
├── dashboard.yaml           Ⓒ     # optional; see Agent Dashboard
│
├── .claude/
│   ├── skills/<name>/       Ⓒ     # your own skills and the library skills assigned to you
│   ├── agents/              Ⓒ     # sub-agents (optional)
│   └── commands/            Ⓒ     # slash commands (optional)
│
├── memory/                  Ⓒ     # the agent's memory — one named directory, committed
├── docs/                    Ⓒ     # agent documentation, including intent docs
├── reports/<kind>/          Ⓒ     # dated, append-only: reports/<kind>/YYYY-MM-DD-<slug>.md
├── project_files/<slug>/    Ⓒ     # one folder per managed project (inside follows the project standard)
├── scripts/                 Ⓒ     # helper scripts (optional)
│
├── data/                    Ⓟ Ⓥ   # runtime state; the export/import boundary (data_paths)
├── public/                  Ⓟ     # the only folder share_file reads
├── uploads/<session>/       Ⓟ     # files people attach in chat or through the API; gitignored
├── inbox/<person>/          Ⓟ     # files people send from the Workspace; gitignored
├── shared-out/              Ⓟ     # shared folder you expose (when enabled)
├── shared-in/<agent>/       Ⓟ     # shared folders you consume (when enabled)
├── content/                 Ⓟ Ⓥ   # large generated media; created at start, gitignored
├── .trinity/                Ⓟ     # shared with the platform — see the zone table
│
├── .tmp/                    Ⓥ     # $TMPDIR — the one scratch directory
└── <role>/                  Ⓥ     # a side clone of another repo, e.g. canon/
```

| Zone | What lives there | Committed? | Who writes it |
|------|------------------|------------|---------------|
| Ⓟ Platform-owned | `data/`, `public/`, `uploads/`, `inbox/<person>/`, `shared-out/`, `shared-in/<agent>/`, `content/`, `.trinity/` | `data/` never (gitignored once you declare `data_paths`); `content/`, `uploads/<session>/` and `inbox/<person>/` never ([documents people send you](#5-gitignore-required)). Of `.trinity/`, only the re-includes in the [`.gitignore` list](#5-gitignore-required) (`setup.sh`, `pipelines/`, `plugins.yaml`, …) | The platform and the agent. `.trinity/` is reserved by the platform, but the agent itself writes `operator-queue.json`, `persistent-state.yaml` and `pipelines/` there; people cannot edit it from the Files tab |
| Ⓒ Committed workspace | Identity and config files at the root, `.claude/{skills,agents,commands}/`, `memory/`, `docs/`, `reports/<kind>/`, `project_files/<slug>/`, `scripts/` | Yes | The author and the agent |
| Ⓥ Volume-only runtime | `data/`, `content/`, `$TMPDIR` (`~/.tmp/`), side clones | No — they persist on the volume, not in git | The agent |

Notes on individual entries:

- **`project_files/<slug>/`** is the managed-project folder; its inside (charter, tasks, log) is defined by the project standard in the [agent-dev plugin](user-docs/abilities/agent-dev-plugin.md), not here. A *shared* project lives in the fleet's canon repo at `projects/<slug>/` instead, which is why the agent-repo folder is not called `projects/`.
- **`reports/<kind>/`** holds dated, append-only files (`reports/weekly/2026-10-19-summary.md`). Never rewrite last period's file; add the next one.
- **Scratch goes in `$TMPDIR`** (`~/.tmp/`), which the platform sets, creates and gitignores, and which is exec-capable because it is on the volume. Work in one subdirectory per job (`~/.tmp/<job>/`) and remove only that subdirectory; never clear `~/.tmp` wholesale — `~/.tmp/codex/` holds the Codex login, and pip/npm use it too. Do not use `/tmp`: it is a small RAM-backed `noexec` tmpfs, sized by the operator, and lost on recreate.
- **`.claude/skills/<name>/`** is a plain directory per skill: your own skills and the library skills assigned to you both land there (see [Platform Skills](#platform-skills)).

### Three rules that matter more than the tree

1. **The root holds only identity and config files.** `CLAUDE.md`, `README.md`, `template.yaml`, `.mcp.json.template`, `.env.example`, `.gitignore`, and `dashboard.yaml` if you have one. Work products go in a named folder (`reports/`, `docs/`, `project_files/<slug>/`), never loose at the root.
2. **Derived files are regenerated, never hand-edited.** `.mcp.json` is written from `.mcp.json.template` by credential injection; `dashboard.yaml` is written by its `/update-dashboard` playbook if you have one; the two managed regions of `.gitignore` are rewritten on every sync. Change the source, then regenerate.
3. **Memory goes in one named directory: the repo-level `memory/`, committed** so it travels with the agent to every instance. It is also shared across all users of the agent and committed to git, so no user's personal details go there — use `write_user_memory` for per-person facts. Claude Code's auto-memory under `~/.claude/projects/` (it writes `~/.claude/projects/<cwd-slug>/memory/`) is gitignored, local to this volume and shared across all users of the agent; do not treat it as the agent's memory, and never put personal data there either. See [Memory Management](#memory-management).

### Other repositories in the workspace

When the agent needs another repo's files (a canon, a shared library, a dataset repo), use a **gitignored side clone**: one top-level directory per clone, named for its role (`canon/`, `styleguide/`, …), added to your own `.gitignore` rules. There is no wrapper directory; the fleet's canon layer already clones to `canon/`, and a marketplace installer that clones a repo picks its own directory name the same way.

Keep the clone current from `.trinity/setup.sh`, which runs on every container start:

```bash
# in .trinity/setup.sh — clone if missing, fast-forward if present, print the sha
if [ ! -d "$HOME/canon/.git" ]; then
  git clone https://github.com/your-org/your-canon.git "$HOME/canon"
else
  git -C "$HOME/canon" pull --ff-only || echo "canon: not fast-forwardable, left as is"
fi
echo "canon at $(git -C "$HOME/canon" rev-parse --short HEAD)"
```

- **No token in the URL, and no secret in `setup.sh`.** A token in a clone URL is written into that clone's `.git/config` in plain text and shows up in the process table on every fetch, and `setup.sh` is committed. If the clone needs authentication, let a git credential helper supply it — the platform keeps tokens out of its own remote URLs for the same reason — and put durable credentials through [Credential Management](#credential-management).
- **`git pull --ff-only`, not `fetch` + `reset --hard`.** A reset on every start discards whatever the agent wrote in that clone since the last push. Use `fetch` + `reset --hard origin/<branch>` only for a clone the agent never writes to, and say so in a comment next to it.
- **Present is not current.** Do not skip the refresh when the directory already exists; the volume outlives every restart, so an early exit pins the clone at whatever it was the first time.

**Submodules** are for one case only: you need an exact pin of the other repo recorded in the agent's own history. Know the costs first. Agent creation does not initialise submodules, and the platform's git pull fails when the pinned pointer moves (#2366). A template **reset to main** overwrites tracked files except those listed in `.trinity/persistent-state.yaml` (without that file, a default set: `workspace/`, `.trinity/`, `.mcp.json`, `.claude.json` and `.claude/.credentials.json`; the kept files are snapshotted to `.trinity/backup/<ts>/` first), and never touches untracked ones; it rewrites the submodule pointer but does not re-checkout the submodule, so the checkout is left stale. A force-replace pull (offered when a pull conflicts, and through the MCP `git_pull` tool) is different: it resets to the remote and deletes untracked files that are not gitignored, so keep work you need committed or in a gitignored folder. (An ordinary pull rebases onto the remote and does not reset.) A gitignored side clone is untouched by all of these.

### Why the `.gitignore` looks the way it does

The [`.gitignore` list](#5-gitignore-required) under Required Files is the zones written down. Do not copy it; read it as:

```text
Credentials (.env, .env.*, .mcp.json, *.pem, *.key, .ssh/) -> never committed, by any zone
Shell init / history, .cache/, .local/, .npm/             -> instance-specific; belong to this container
.trinity/* plus its ! re-includes                         -> platform-owned; only the files you author are committed
.tmp/                                                     -> volume-only scratch ($TMPDIR)
content/, *.db/*.sqlite, node_modules/, .venv/, caches    -> volume-only runtime and bulk data
data/ (added when you declare data_paths)                 -> platform-owned, volume-only
.claude/projects/, sessions/, todos/, ...                 -> Claude Code's own runtime state on the volume
```

The one thing the list cannot know is *your* volume-only directories. Add one line per side clone (`canon/`) to your own rules, between the two managed regions. Everything else in the committed zone is committed by default.

### Sources

- [Runtime Data (`data_paths`)](#runtime-data-data_paths--1169) and [Agent data](user-docs/agents/agent-data.md) — `data/`
- [Shared Folders](#shared-folders) and [Agent network](user-docs/collaboration/agent-network.md) — `shared-out/`, `shared-in/`
- [Agent files](user-docs/agents/agent-files.md) — `public/`, `share_file`, uploads
- [Content Folder Convention](#content-folder-convention) — `content/`
- [Package Persistence](#package-persistence) — `.trinity/setup.sh`
- [Memory Management](#memory-management) — `memory/`
- [Agent-dev plugin](user-docs/abilities/agent-dev-plugin.md) — `project_files/<slug>/` and the project standard
- The platform instructions injected into every agent's system prompt, whose "Your environment" block names the same platform-owned paths

---

## Runtime Data (`data_paths`) — #1169

If your agent accumulates **runtime data** — a SQLite database, a scraped dataset, an embeddings index — put it under **`data/`** (i.e. `/home/developer/data/...` inside the container) and declare it in `template.yaml`:

```yaml
data_paths:
  - data/**            # everything under data/
  # or be specific:
  # - data/app.sqlite
  # - data/datasets/**
```

Why this matters:

- **It's already durable.** `/home/developer` is a persistent Docker volume that survives container restarts, recreation, image upgrades, template pulls and a reset to the template's main (`git reset --hard` touches only tracked files, and `data/` is untracked). The exception is a force-replace pull (offered when a pull conflicts, and through the MCP `git_pull` tool): it also runs `git clean -fd`, which deletes untracked `data/` unless you declare `data_paths`, so that `data/` is gitignored. You do **not** need a separate volume.
- **It stays out of git.** When you declare `data_paths`, Trinity appends `data/` to your agent's `.gitignore` at creation, so runtime data is never committed (no repo bloat, no accidental data leak). A template shipping its own `.gitignore` should pre-include `data/`.
- **It's portable.** The owner can export the data as a tar and import it into another agent/instance:
  - `POST /api/agents/{name}/data/export` — download a tar of `data/` (or `?format=base64` for small data inline).
  - `POST /api/agents/{name}/data/import` — restore a tar back into `data/` (only `data/**` entries are written; path traversal is rejected).
  - MCP tools `export_agent_data` / `import_agent_data` carry the tar as base64 for small datasets.

Keep `data_paths` entries **under `data/`** — entries that escape the data root (absolute paths, `../`) are never snapshotted. Don't overlap `.trinity/`, `.claude/`, `.env`, `.mcp.json`, `git.commit_paths`, or `persistent_state` — those are managed separately. (Validation checks `DP-001..DP-005` enforce this.)

---

## Declaring Plugins (`plugins`) — #1704

If your agent relies on Claude Code **marketplace plugins** (skills / subagents /
hooks bundled by a marketplace), declare them in `template.yaml`. Trinity writes a
committed, secret-free `~/.trinity/plugins.yaml` manifest at creation and
**re-installs anything missing on every container start** — so the selection is
portable and survives a git-based reconstitution onto a fresh volume or a new
host, not just a plain recreate (which the durable workspace volume already keeps).

```yaml
plugins:
  marketplaces:
    - name: abilityai
      source: abilityai/abilities        # owner/repo shorthand, OR an https:// URL
  installed:
    - trinity@abilityai                    # plugin@marketplace (every entry's
                                           # marketplace must be declared above)
  # Alternatively, mirroring Claude Code's own settings.json shape:
  # enabledPlugins:
  #   trinity@abilityai: true              # value:false entries are dropped
```

Rules and why:

- **Opt-in.** An absent/empty `plugins:` block is a full no-op — no file, no side
  effect. Undeclared agents are unaffected.
- **Committed, so it's portable.** `~/.trinity/plugins.yaml` is committed to your
  agent's repo (unlike `data_paths`/`persistent_state`, which are volume-local).
  Your installed *plugin cache* (`~/.claude/plugins/`) and `~/.claude.json` stay
  gitignored — the manifest is a plugin-only, secret-free declaration, not the
  cache.
- **The `source` must be safe.** Use `owner/repo` shorthand or an `https://` URL.
  A URL **must not embed credentials** (`https://user:token@…` is rejected) —
  Trinity resolves a private marketplace's git credential from the agent's
  `GITHUB_PAT` env at install time, never from the manifest. No `../` traversal,
  no leading `-`.
- **Re-install is idempotent.** On start Trinity reads the current state and
  installs only what's missing — a volume-persisting restart runs zero installs.
  A public marketplace works with network only; a private one needs the agent's
  `GITHUB_PAT`.
- **Trust model.** `plugin@marketplace` pins identity, not a commit — a re-install
  re-fetches the marketplace's *current* content. (A commit-pinned mode is a
  planned follow-up.)

> **Runtime installs.** Plugins you install *after* creation via `/plugin install`
> (not declared in the template) are **not** captured into the manifest yet — put
> anything you want to survive a reconstitution in `template.yaml plugins:`.

---

## Deploy as-is, then onboard in place — ent#411

Everything above assumes you build the agent *first* and deploy it second. The
opposite order also works, and it is the shortest path for a repo that already
exists: **deploy the repo as-is, then let the agent make itself compatible.**

`create_agent(template: github:owner/repo)` already tolerates a repo with **no
`template.yaml`** — it creates exactly as it always has. What used to be missing
was the other half: the deployed agent had no way to *become* compatible without a
human cloning the repo locally, running the wizard, and opening a PR against a
repo they may not even own.

So the Trinity plugin is **pre-installed in the agent base image** and ensured on
every boot, whether or not anything is declared. A bare repo has no
`template.yaml` to declare it in — which is exactly why declaring it cannot be the
condition for having it.

```
create_agent(template: "github:owner/bare-repo")   # no template.yaml, no plugins:
  → agent starts, trinity@abilityai already present
  → /trinity:onboard  (in place, inside the container)
      writes template.yaml (incl. plugins:), .env.example,
             .gitignore, .mcp.json.template
      commits + pushes back with the agent's own PAT
  → get_agent_compatibility_report → 0 HARD findings
```

What to know:

- **Additive, never subtractive.** A `template.yaml plugins:` block that omits
  `trinity@abilityai` does **not** uninstall it. Reconcile means "install what is
  missing", never "make the installed set match the declaration".
- **The platform's marketplace name is pinned.** A manifest may add marketplaces
  freely, but it cannot re-point `abilityai` at another source — the manifest is
  on the agent-writable volume, and a redefinable platform marketplace would be an
  arbitrary-code-fetch primitive rather than a self-healing boot step.
- **Source mode is pull-only.** Files the agent writes inside its container are
  container-local until pushed. In-place onboarding therefore ends in a push (or,
  for a tokenless agent, an honest report that the result is local plus the patch)
  — otherwise the work is lost on the next reset.
- **Opt out with `TRINITY_PLATFORM_PLUGINS=0`** (runtime) or build the image with
  `--build-arg TRINITY_PREINSTALL_PLUGINS=0` (air-gapped builds). Neither is fatal
  on its own: the build still succeeds if the marketplace is unreachable, and the
  boot hook retries.
- **Base-image ordering caveat.** An agent running an image built before this
  change silently lacks the pre-install; its next start installs the plugin
  through the boot hook instead (same caveat as #1704's hook). Rebuild the base
  image (`./scripts/deploy/build-base-image.sh`) to get the zero-subprocess path.
- **How to tell what happened.** The boot reconciler writes
  `~/.trinity/plugins-state.json`, and compatibility check **I-006** reports it:
  installed, withheld *with the reason*, or switched off. "The marketplace was
  unreachable" and "the operator never wanted it" are different facts, and a bare
  presence flag cannot tell them apart.

---

## template.yaml Schema

Complete schema with all available fields:

```yaml
# === REQUIRED FIELDS ===
name: my-agent                    # Unique identifier (lowercase, hyphens ok)
display_name: "My Agent"          # Human-readable name for UI
description: |
  Multi-line description of what this agent does.

# Resource limits (optional — omit to inherit the platform default that the
# instance admin sets under Settings; declare them only when this agent needs
# something other than that default, since a value here OVERRIDES what a
# manifest or API caller asks for)
resources:
  cpu: "2"                        # 1, 2, 4, 8 or 16 (string)
  memory: "4g"                    # 1g, 2g, 4g, 8g, 16g or 32g

# === RUNTIME CONFIGURATION (Optional) ===
# Defaults to Claude Code if not specified
runtime:
  type: claude-code               # "claude-code" or "gemini-cli"
  model: sonnet                   # Optional model override (e.g., "gemini-2.5-pro")

# === CREDENTIAL SCHEMA ===
# Trinity uses this to inject secrets
credentials:
  # MCP server credentials - extracted from .mcp.json.template
  mcp_servers:
    server-name:                  # Must match server name in .mcp.json.template
      env_vars:
        - API_KEY
        - API_SECRET

  # Environment variables for scripts/tools
  env_file:
    - OTHER_VAR
    - ANOTHER_VAR

# === OPTIONAL METADATA ===
version: "1.0"
author: "Your Name"
updated: "2025-01-15"
tagline: "Short one-liner for dashboard cards"

# Example prompts (shown in Info tab as "What You Can Ask")
use_cases:
  - "Do something useful"
  - "Ask about [topic]"

# === CAPABILITIES & FEATURES ===

# Capabilities (shown as chips in UI)
capabilities:
  - feature_one
  - feature_two

# Sub-agents with descriptions (displayed in Info tab)
sub_agents:
  - name: helper-agent
    description: "What this sub-agent does"
  - name: another-agent
    description: "Another sub-agent description"

# Slash commands with descriptions
commands:
  - name: my-command
    description: "What this command does"
  - name: another-command
    description: "Another command description"

# MCP servers with descriptions (for Info tab display)
mcp_servers:
  - name: server-name
    description: "What this MCP server provides"

# Skills (for documentation/seeding - managed at platform level)
# Skills in .claude/skills/ are seeded to Platform Skills Library on first deploy
skills:
  - name: my-skill
    description: "What this skill enables"

# Skills from the platform skills library to ASSIGN when an agent is created
# from this template (names only; skill sets are not supported here). Names the
# library does not have are skipped. They are delivered once the agent is up,
# then managed on its Skills tab like any other assignment.
library_skills:
  - research-planning
  - user-research

# Supported platforms (if applicable)
platforms:
  - trinity
  - local

# === GIT CONFIGURATION ===
#
# NOTE (#2137): the `git:` block below is INERT — no Trinity backend code reads
# `push_enabled`, `commit_paths`, or `ignore_paths`, and none of the bundled
# templates declare it. Sync behaviour is decided by source-mode vs working-branch
# at agent creation, `agent_git_config.auto_sync_enabled`, and the agent's own
# `.gitignore`. It is documented here for historical shape only; the compatibility
# checks that used to validate it (T-017, G-003, G-004, G-005) were retired for
# gating on a field nothing consumes. Do not write it expecting an effect.
#
# Two sync modes are available:
#
# SOURCE MODE (default): Pull-only from GitHub
#   - Agent tracks the source branch (main) directly
#   - Changes are pulled from GitHub, never pushed back
#   - Use when developing locally and pushing to GitHub
#   - git.push_enabled is ignored in this mode
#
# WORKING BRANCH MODE (legacy): Bidirectional sync
#   - Agent creates unique branch: trinity/{agent}/{instance-id}
#   - Changes can be pushed back to GitHub
#   - Set source_mode=false when creating agent to enable
#
git:
  push_enabled: true              # Only applies to Working Branch Mode
  commit_paths:                   # Paths auto-committed on sync (Working Branch Mode only)
    - memory/
    - reports/
    - CLAUDE.md
  ignore_paths:
    - .mcp.json
    - .env
    - "*.log"

# === SHARED FOLDERS ===
# File-based collaboration between agents
# These are DEFAULT values when agent is created from template
shared_folders:
  expose: false                   # Expose /home/developer/shared-out
  consume: false                  # Mount shared folders from permitted agents

# === FILES THE AGENT RUNS ===
# Folders (or script files) whose code this agent's skills and commands run.
# People the agent is shared with, and agent keys, can read them but cannot
# change them; only the owner or an admin can.
#
# A top-level `scripts/` folder is always held. Trinity also looks for the
# scripts your skills, commands, instruction files and MCP/hook configuration
# run (`python3 tools/report.py` holds `tools/`) and holds the folders it
# finds, but that reading is best effort and does not recognise every way a
# command can be written. To make sure a folder is held, list it here. List in
# particular what no text shows:
#   - a project a build command runs (`npm run build`, `make`): the whole tree
#   - a folder a script loads code or settings from, or another script it starts
#
# A folder is held with everything under it. A script file holds the folder it
# is in. `.` holds the whole home (below the owner only uploads/ and .tmp/ stay
# writable), and so does a script kept directly in the home: keep scripts in a
# folder of their own, and write the folder out in your skills.
#
# Must be a plain list of paths inside the agent's home, as a block list or on
# one line (`runs: [scripts/, sites/]`). `runs: []` declares none. Anything
# else under this key, `runs:` with nothing after it included, is read as
# "cannot tell", and the whole home is held until it is fixed. While the list
# names any path, this file is held too: only the owner changes the list.
runs:
  - scripts/
  - sites/

# === CUSTOM METRICS ===
# Agent-specific KPIs displayed in Trinity UI
# See "Custom Metrics" section for complete documentation
metrics:
  - name: metric_name             # Required: internal identifier (snake_case)
    type: counter                 # Required: counter|gauge|percentage|status|duration|bytes
    label: "Display Label"        # Required: shown in UI
    description: "What this tracks"  # Optional: tooltip
    unit: "items"                 # Optional: unit label (gauge type)
    warning_threshold: 80         # Optional (percentage type): yellow if below
    critical_threshold: 50        # Optional (percentage type): red if below
    values:                       # Required for status type only
      - value: "active"           # The value you pass to record_metrics
        color: "green"            # green|red|yellow|gray|blue|orange
        label: "Active"           # Display label in UI

# === RUNTIME DATA (Optional) — #1169 ===
# Declared runtime-data globs under data/ (durable, gitignored, exportable).
# See the "Runtime Data (data_paths)" section.
data_paths:
  - data/**

# === PLUGINS (Optional) — #1704 ===
# Claude Code marketplace plugins to install + re-install on boot. Committed +
# secret-free. See the "Declaring Plugins (plugins)" section.
plugins:
  marketplaces:
    - name: abilityai
      source: abilityai/abilities   # owner/repo or an https:// URL (no userinfo)
  installed:
    - trinity@abilityai             # plugin@marketplace
```

---

## Declaring Credentials

Machine-readable contract: [`docs/schemas/trinity-agent-credentials.schema.json`](schemas/trinity-agent-credentials.schema.json).

Two keys, one contract:

- **`credentials:`** — *which* variables the agent needs, **by name only**.
- **`credential_setup:`** — *optional*, describes each one so an operator can fill
  it in.

```yaml
credentials:                          # names only, always
  mcp_servers:
    stripe:
      env_vars: [STRIPE_API_KEY]
  env_file: [VAULT_BASE_PATH]

credential_setup:                     # optional; DECORATES the names above
  - name: STRIPE_API_KEY
    title: "Stripe secret key"
    description: "Reads charges and customers for the weekly revenue report."
    required: true
    secret: true
    format: secret
    setup_url: https://dashboard.stripe.com/apikeys

  - name: VAULT_BASE_PATH
    title: "Obsidian vault path"
    description: "Where the agent reads and files notes."
    required: false
    secret: false
    format: dirpath
    default: "./Brain"
```

### The rule that makes two keys safe

**`credential_setup:` can only decorate; it cannot declare.** Every entry's `name`
must already appear in `credentials.mcp_servers.<server>.env_vars` or
`credentials.env_file`. An entry naming anything else is reported as a named error
and dropped — its valid siblings still apply.

That is deliberate. Two places describing the same variable is normally how
documentation rots; here only one of them can *introduce* a variable, so they
cannot drift apart. If you get the error below, the fix is always the same:

```
credential_setup[2].name: 'FOO' is not declared in `credentials:`.
Add it to `credentials.env_file` or `credentials.mcp_servers.<server>.env_vars` —
`credential_setup:` adds setup guidance for variables `credentials:` declares,
it does not declare them.
```

### Why `credentials:` stays names-only

You may not put objects under `credentials.env_file`. A Trinity instance older
than this feature reads that list and then looks each name up as a dictionary
key — hand it a list of mappings and it crashes *while writing the agent's `.env`*.
Enrichment therefore lives in a sibling key that an older instance simply never
reads, which is why you can enrich a template today without waiting for every
instance to upgrade.

### Field reference

| Field | Required | Meaning |
|---|---|---|
| `name` | ✅ | The variable. Must be declared in `credentials:`. |
| `title` | | Short label, e.g. "Stripe secret key". Defaults to `name`. |
| `description` | | One or two sentences: what it is for, what it unlocks. This is what an operator reads while deciding whether to hand over a key. |
| `required` | | `true`/`false`. **Omitting it on an enriched entry means `true`.** |
| `secret` | | Mask in the UI. **Defaults to `true`** — fail-safe. Set `false` for a path, base URL or account id. |
| `format` | | Input hint: `secret`, `filepath`, `dirpath`, `url`, `email`, `number`, `boolean`, `text`. A hint, never validation. |
| `setup_url` | | Where to obtain it. **https only, and no `user@host` form.** |
| `default` | | A safe, non-secret pre-fill. Never a real credential — `template.yaml` is committed. |

Any key you invent is a named error with a "did you mean" suggestion, so an
`is_required:` typo can't silently flip a field's meaning. Use an `x-` prefix
(`x-my-vendor-thing:`) for something Trinity should ignore.

**`required` is near-irreversible in practice.** Once templates are distributed,
tightening a variable from `false` to `true` is a breaking change for anything
downstream that gates on it. Mark conservatively.

### The zero-credential contract

**A Trinity-installable agent must run with nothing configured.** An agent that
needs a key before it can start is not installable — it is a project.

State it explicitly:

```yaml
credentials: {}
```

An absent block and an empty one mean the same thing to Trinity, and neither is an
error. `{}` is better anyway, because *absent* is ambiguous to a human reading your
template — it could equally mean you forgot. `{}` says "considered, and there are
none", and the catalog shows a 0-credential badge an operator can trust.
`scout`, `sage` and `scribe` in `config/agent-templates/` are the reference
examples.

### Degrade, don't demand

If a credential is genuinely optional, the agent must **still work without it**,
with that one capability switched off and an explanation of what is missing. Mark
it `required: false` and check for it at runtime rather than asserting at startup.

An agent that starts, tells you what it can do today, and names what it would need
to do more is installable. An agent that exits non-zero on a missing key is not.

### Don't ask for what Trinity already injects

Trinity sets these on the container itself at creation — an operator has nothing to
paste, and asking makes your setup checklist look longer than it is:

`ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `GEMINI_API_KEY`, `GITHUB_PAT`,
`GITHUB_REPO`, and anything prefixed `TRINITY_`, `GIT_`, `OTEL_` or `CLAUDE_CODE_`.

They are excluded from the catalog's credential count for exactly this reason. You
may still *reference* them in `.mcp.json.template` — just don't declare them as
something an operator supplies.

### Composition with fork-to-own (ent#109)

A template declaring `fork_to_own: required` is copied into a **user-owned** repo at
creation, and the user's own PAT does the create and push. So a fork-to-own template
must not declare `GITHUB_PAT` as an operator-supplied credential — the platform
already resolves it per-agent. Declare only the credentials your agent's *own* work
needs.

### The author cost, stated plainly

Declaring `STRIPE_API_KEY` in `credentials:` is a **separate edit** from
referencing `${STRIPE_API_KEY}` in `.mcp.json.template`, and the compatibility
check T-015 fails if the two disagree.

That is a real cost and we're not pretending otherwise: three of Trinity's own six
default GitHub templates declare **zero** credentials while their
`.mcp.json.template` references between two and six, and their `.env.example`
documents seven to twelve. Those templates are T-015-red today and stay red until
someone does the edit.

We keep it that way on purpose. If `.mcp.json.template` counted as a declaration,
it would become a *second* authority on what your agent needs — which is exactly the
drift this design exists to prevent. The practical order is: seed `credentials:`
from your `.mcp.json.template` first, then enrich.

### Two brace forms Trinity cannot see

Neither is detected by Trinity's `${VAR}` readers, so neither is safe to rely on:

- **`${my-key}`** — a hyphen is in no variable-name charset, so the reference is
  dropped silently.
- **`${VAR:-default}`** — the `:-` default form is **mis-substituted**: the whole
  `VAR:-default` string is looked up as a key, misses, and your argument becomes an
  empty string.

Use a plain `${VAR}` and put the default in `credential_setup[].default`.

---

## CLAUDE.md Requirements

Every Trinity-compatible agent MUST have a CLAUDE.md with **domain-specific** content.

### Recommended Structure

```markdown
# Agent Name

## Identity
Who this agent is and what it does.
Your role, expertise, and personality.

## Domain Expertise
What you specialize in. Your knowledge areas.

## Available Tools
What MCP servers and integrations you have access to.

## Workflows
Domain-specific processes you follow.
How you approach tasks in your specialty.

## Constraints
- Domain-specific rules
- Safety constraints for your area
- Things you should NOT do
```

### Imports

CLAUDE.md files can import other files using `@path/to/file` syntax:

```markdown
See @README.md for project overview and @package.json for npm commands.

# Additional Instructions
- Git workflow: @docs/git-instructions.md
- Individual preferences: @~/.claude/my-project-instructions.md
```

Imports support relative paths, absolute paths, and `~` for home directory. Not evaluated inside code blocks.

### Best Practices

| ✅ Include | ❌ Exclude |
|-----------|-----------|
| Bash commands Claude can't guess | Anything Claude can infer from code |
| Code style rules differing from defaults | Standard language conventions |
| Testing instructions and runners | Detailed API docs (link instead) |
| Repository etiquette (branch naming, PRs) | Information that changes frequently |
| Architectural decisions | Long explanations or tutorials |
| Common gotchas | Self-evident practices ("write clean code") |

**If Claude ignores rules**, the file is probably too long. Use emphasis for critical rules: `IMPORTANT: Always run tests before committing`

---

## Runtime Options

Trinity supports multiple AI runtimes, allowing you to choose the best provider for each agent's use case.

### Available Runtimes

| Runtime | Provider | Context Window | Pricing | Best For |
|---------|----------|----------------|---------|----------|
| `claude-code` | Anthropic | 200K tokens | Pay-per-use | Complex reasoning, code quality |
| `gemini-cli` | Google | 1M tokens | Free tier | Large codebases, data processing |

### Configuring Runtime in template.yaml

```yaml
# Option 1: Simple runtime selection
runtime:
  type: gemini-cli

# Option 2: With model override
runtime:
  type: gemini-cli
  model: gemini-2.5-pro

# Option 3: Claude with specific model
runtime:
  type: claude-code
  model: opus  # or sonnet, haiku
```

### Default Behavior

If `runtime:` is not specified, agents default to `claude-code` for backward compatibility.

### Environment Requirements

| Runtime | Required Environment Variable |
|---------|------------------------------|
| `claude-code` | `ANTHROPIC_API_KEY` |
| `gemini-cli` | `GOOGLE_API_KEY` |

See [Gemini Support Guide](GEMINI_SUPPORT.md) for detailed setup instructions and cost comparisons.

---

## Long-Running & Background Processes (the orphan sweeper)

Each agent container runs a periodic **orphan sweeper** (`agent_server`,
issue #817). On a fixed interval it reads the container cgroup and
**SIGKILLs every process not on an allowlist** — this is how Trinity
recovers CPU/event-loop starvation from processes a finished execution
leaked behind. A process is **spared** when it is any of:

- the agent-server and its parent chain, and PID 1 (container init);
- an **in-flight platform execution** (chat / task / schedule / loop) and
  every subprocess it spawned — these carry a registered PID;
- an **operator session** — an SSH session **or** a live `docker exec`
  session (PPID 0) and its children (#1153);
- a base-image essential (the keep-alive, sshd wrapper, guardrail writer);
- a process whose argv matches a pattern in
  **`~/.trinity/persistent-processes.allow`**.

**What this means for templates:**

- **Run maintenance work as a platform execution, not a detached background
  job.** A FAISS index build, a data refresh, a migration — launch it as a
  scheduled task, a `run_agent_loop`, or an MCP `chat`/`task`. It then has a
  registered PID (and, under the pull model, a lease) and is never swept.
  A bare `nohup … &` or a process double-forked away from the execution has
  no registered PID and **will be reaped** mid-run.
- **Long-lived daemons started from a `SessionStart` hook** (e.g. a local
  MCP HTTP server) must be declared in
  `~/.trinity/persistent-processes.allow` — one `fnmatch` glob per line,
  `#` for comments:

  ```
  # local MCP server started by SessionStart hook
  *my-mcp-server*
  ```

- **Operator debugging is safe.** A long `docker exec agent-<name> …` or
  `trinity ssh` session survives sweeps (#1153). When the session exits,
  any children it left behind reparent to PID 1 and are reaped on the next
  sweep — as intended.

Each kill is logged at **WARNING** with the victim's `pid` and a
length-capped `cmd=` — `docker logs agent-<name> 2>&1 | grep OrphanSweep`
shows exactly what was reaped if a job disappears unexpectedly.

---

## Credential Management

> **Updated 2026-02-05 (CRED-002)**: Simplified credential system using direct file injection with encrypted git storage.

### Credential Flow

Credentials are managed as files in the agent workspace:

1. **`.env`** — Source of truth for KEY=VALUE credentials
2. **`.mcp.json`** — MCP server configuration (edit directly, no template substitution)
3. **`.credentials.enc`** — Encrypted backup safe for git commits

### Injecting Credentials

- **Via UI**: Agent Detail → **Settings › Credentials** → Quick Inject (paste KEY=VALUE text)
- **Via API**: `POST /api/agents/{name}/credentials/inject`, signed in or with your own user-scoped key
- **Via MCP**: `inject_credentials`, with your own user-scoped key (what `/trinity:onboard` does after a deploy)

Injecting takes a person: a signed-in session or the owner's own user-scoped key. An agent's own key and the system key are refused.

### Export/Import for Git

To persist credentials across deployments:

1. **Export**: Click "Export to Git" → encrypts `.env` and `.mcp.json` → writes `.credentials.enc`
2. **Commit**: The `.credentials.enc` file is safe to commit (AES-256-GCM encrypted)
3. **Import**: `startup.sh` does not decrypt the file. The platform imports a `.credentials.enc` once the agent is ready, except on installs with no encryption key; there an operator first sets `CREDENTIAL_ENCRYPTION_KEY` to the key the archive was written with and restarts the backend, and the platform imports it at the agent's next start, or the owner, signed in, imports it at once with **Import from Git** under the agent's **Settings › Credentials**

### Your Agent Should

- Read MCP credentials from `.mcp.json` (Claude Code does this automatically)
- Read script credentials from `.env` or environment variables
- Never store plaintext credentials in committed files
- Use `.credentials.enc` for secure credential persistence in git

---

## Inter-Agent Collaboration

### MCP Tools for Collaboration

Agents use Trinity MCP for collaboration:

```
mcp__trinity__chat_with_agent(
    agent_name="cornelius",
    message="Research: {topic}"
)
```

### Access Control

Permission checks before any agent-to-agent communication:

- **Same owner**: Allowed
- **Explicit permission granted**: Allowed (via Permissions tab)
- **Admin**: Allowed (bypass)
- **Otherwise**: Denied with error

### 60-Second MCP Call Timeout

> **Design Limitation**: an MCP client gives up on a tool call at its own ceiling (30–60 seconds is typical). Trinity's MCP server stops waiting first — at `MCP_CHAT_TIMEOUT_MS`, 25 seconds by default — and answers a synchronous `chat_with_agent` with a receipt (`status: "queued_timeout"` plus the `execution_id`) while the work keeps running. `timeout_seconds` does not extend that wait.

When designing agents that collaborate with other agents, ensure that:
- A receipt is treated as "running", never as a failure: the outcome is read with `get_execution_result`, and the call is never re-sent unless the outcome is a confirmed `failed` or `cancelled` — then it is re-sent word for word to retry. Every agent is taught this as the delegation contract in its platform prompt (§Agent Collaboration); the `chat_with_agent` tool description carries the same text
- Complex tasks use the async pattern (`parallel=true, async=true`) from the start
- Large data exchanges use shared folders instead of MCP return values

See the [Multi-Agent System Guide](MULTI_AGENT_SYSTEM_GUIDE.md#design-limitation-60-second-mcp-call-timeout) for workaround patterns.

### Delegation Pattern

When an agent needs help from another agent, it can create a delegation task:

```yaml
tasks:
  - id: "task-003"
    name: "Get research from Cornelius"
    status: "active"
    type: "delegation"
    delegate_to: "agent-cornelius"
    delegate_message: "Research AI agent architectures"
```

---

## Direct Git Operations (MCP) — #905

Trinity exposes the agent git surface as **direct, deterministic MCP tools** so an
orchestrator can run git without spending an LLM turn via `chat_with_agent`:

| Tool | What it does |
|------|--------------|
| `get_git_status` | Branch, remote, changed files, pending-sync flag (read-only) |
| `get_git_log` | Recent commits (`limit` clamped 1–100, read-only) |
| `get_git_sync_state` | Persisted sync-health row (last status, consecutive failures) |
| `git_sync` | Stage + commit + push to the working branch |
| `git_pull` | Pull from GitHub (`clean` / `stash_reapply` / `force_reset`) |
| `reset_to_main_preserve_state` | ⚠️ **Destructive** recovery — adopt `origin/main` and force-with-lease, preserving only the persistent-state allowlist |

Guidance:

- **Conflicts stay LLM-mediated.** A `git_sync`/`git_pull` conflict returns a
  structured `409` with `conflict_type`/`conflict_class` and a hint to resolve via
  `chat_with_agent` — the deterministic tools never try to auto-merge.
- **Auth.** `git_sync` and `reset_to_main_preserve_state` are **owner-only**; a
  shared (non-owner) key gets read + `git_pull` only. Agent-scoped keys may act on
  themselves or agents they have explicit permission for.
- **Traceability.** Every mutating call (sync/pull success *and* conflict, and every
  reset path) is audited, and the MCP tool-call row joins the backend git row via a
  shared request id (`GET /api/audit-log?request_id=`).

---

## Shared Folders

Trinity enables file-based collaboration between agents via shared Docker volumes.

### Folder Paths

| Path | Purpose |
|------|---------|
| `/home/developer/shared-out` | **Your agent's shared folder** - accessible to permitted agents |
| `/home/developer/shared-in/{agent-name}` | **Other agents' folders** - read/write access |

### How It Works

1. **Expose**: When enabled, creates a Docker volume (`agent-{name}-shared`) mounted at `/home/developer/shared-out`. Other permitted agents can mount this.

2. **Consume**: When enabled, mounts shared folders of all agents you have permission to call at `/home/developer/shared-in/{agent-name}`.

3. **Permissions**: Access follows the Agent Permissions system. Agent B can only mount Agent A's folder if:
   - Agent A has expose enabled
   - Agent B has consume enabled
   - Agent B has permission to call Agent A


### Declaring from the UI

The agent's owner (or an admin) can declare, edit and retire metrics from the
Dashboard tab; an agent key needs the `instructions.manage` capability, the
same one that edits `CLAUDE.md`. The form:

- writes one entry into `template.yaml metrics:` and re-reads the registry
  from the file it wrote, so the metric appears at once on the tiles and in
  the Workspace project "Add a metric" picker;
- changes only that entry's lines — comments and every other key stay as you
  wrote them — and refuses (`template_not_editable`) a `metrics:` block in a
  layout it cannot edit safely, such as a one-line `[...]` list or anchors;
- asks for the cadence in plain words and requires one, and shows the
  template loader's own errors on the field they belong to;
- stores the optional "Recorded by" note as `x-recorded-by`, shown on the tile;
- locks the name and type after the first save, since points are stored by
  name and read in the type's units;
- needs the agent running (`agent_not_running`), refuses a `template.yaml` it
  cannot parse (`template_unreadable`) without changing anything, and refuses
  a save if the file changed since the form opened (`template_changed`);
- before retiring, lists what still reads the metric — recorded points,
  objectives, `dashboard.yaml` widgets, project links — and asks you to
  confirm. Recorded points are kept.

An agent that edits its own `template.yaml` keeps doing that and calls
`refresh_metric_definitions`; the UI form has no MCP tool on purpose.

### Template Configuration

Set defaults in `template.yaml`:

```yaml
shared_folders:
  expose: true    # Expose /home/developer/shared-out
  consume: true   # Mount shared folders from permitted agents
```

### Example Usage

**Agent A** (exposing):
```bash
echo "Data from Agent A" > /home/developer/shared-out/report.txt
```

**Agent B** (consuming, with permission to call Agent A):
```bash
cat /home/developer/shared-in/agent-a/report.txt
```

**Note**: Changes to shared folder config require an agent restart.

---

## Platform Skills

**Skills are the recommended way to encode reusable knowledge for agents.** A Skill is a markdown file that teaches Claude how to do something specific — like reviewing PRs using your team's standards or generating commit messages in your preferred format. When an agent encounters a task that matches a Skill's purpose, Claude automatically applies it.

Unlike slash commands (which require `/command` to invoke), **skills are model-invoked**: Claude decides which skills to use based on the task at hand. This makes skills ideal for organizational knowledge that should be consistently applied.

### How Trinity Manages Skills

1. **Platform stores skills** in a centralized library (synced from GitHub or created via UI)
2. **Admins manage skills** via the `/skills` page (create, edit, delete)
3. **Owners assign skills** to their agents via the Skills tab
4. **Skills are injected** into `~/.claude/skills/<name>/SKILL.md` on agent start
5. **CLAUDE.md is updated** with a "Platform Skills" section listing available skills

### Skill Types

Use naming conventions to indicate how a skill should be applied:

| Type | Naming Convention | When to Use | Example |
|------|-------------------|-------------|---------|
| `policy` | `policy-*` | Always-active rules that Claude follows implicitly | `policy-code-review`, `policy-security` |
| `procedure` | `procedure-*` | Step-by-step instructions for specific tasks | `procedure-incident-response`, `procedure-deploy` |
| `methodology` | (no prefix) | General guidance for approaches to problems | `verification`, `tdd`, `systematic-debugging` |

### Writing Effective Skills

Every skill needs a `SKILL.md` file with YAML frontmatter and markdown instructions:

```yaml
---
name: code-review
description: Reviews code for quality, security, and best practices. Use when reviewing pull requests, code changes, or asking "is this code good?"
---

# Code Review

## Instructions

When reviewing code, check for:
1. **Security issues** - SQL injection, XSS, exposed secrets
2. **Error handling** - Are all error cases handled?
3. **Performance** - Any obvious N+1 queries or inefficient loops?
4. **Readability** - Is the code self-documenting?

## Output Format

Provide feedback in three sections:
- **Critical**: Must fix before merge
- **Suggestions**: Would improve the code
- **Good**: Highlight what was done well
```

#### Frontmatter Fields

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Skill identifier (lowercase, hyphens, max 64 chars) |
| `description` | Yes | What the skill does and when to use it. **Claude uses this to decide when to apply the skill.** |
| `allowed-tools` | No | Restrict which tools Claude can use (e.g., `Read, Grep, Glob` for read-only) |
| `disable-model-invocation` | No | Set `true` to prevent Claude from auto-invoking. User must invoke with `/skill-name`. Use for workflows with side effects. |
| `user-invocable` | No | Set `false` to hide from `/` menu. Use for background knowledge Claude should apply automatically but users shouldn't invoke directly. |
| `argument-hint` | No | Autocomplete hint (e.g., `[issue-number]`, `[filename] [format]`) |
| `model` | No | Override model for this skill (`sonnet`, `opus`, `haiku`) |
| `context` | No | Set to `fork` to run in isolated subagent context |
| `agent` | No | Subagent type when `context: fork` (`Explore`, `Plan`, or custom agent name) |
| `hooks` | No | Lifecycle hooks scoped to this skill (`PreToolUse`, `PostToolUse`, `Stop`) |

#### Invocation Control

| Frontmatter | User can invoke | Claude can invoke | Context behavior |
|-------------|-----------------|-------------------|------------------|
| (default) | ✅ | ✅ | Description loaded, full skill on invoke |
| `disable-model-invocation: true` | ✅ | ❌ | Not in context until user invokes |
| `user-invocable: false` | ❌ | ✅ | Description loaded, auto-applied when relevant |

#### String Substitutions

Skills support variable substitution:

| Variable | Description |
|----------|-------------|
| `$ARGUMENTS` | All arguments passed when invoking (e.g., `/fix-issue 123` → `123`) |
| `$ARGUMENTS[N]` or `$N` | Specific argument by index (`$0` = first, `$1` = second) |
| `${CLAUDE_SESSION_ID}` | Current session ID (useful for logging, session-specific files) |

```yaml
---
name: fix-issue
description: Fix a GitHub issue
disable-model-invocation: true
---
Fix GitHub issue $ARGUMENTS following our coding standards.
# Or: Migrate the $0 component from $1 to $2.
```

#### Dynamic Context Injection (off on Trinity)

In Claude Code, `` !`command` `` (and a fenced block that opens with ```` ```! ````) runs a shell command while the skill loads and puts its output in the skill's place. **Trinity turns this off** (trinity-enterprise#1492): those commands would run with no guardrail hook, so on a Trinity agent each one is replaced with `[shell command execution disabled by policy]`. Ask for the context as a step instead, so the command goes through the Bash tool and its guardrails:

```yaml
---
name: pr-summary
description: Summarize a pull request
---
1. Run `gh pr diff` and `gh pr diff --name-only` to read the change.
2. Summarize this pull request...
```

See [Agent Guardrails](user-docs/agents/agent-guardrails.md#6-shell-lines-in-skills-and-commands-are-off).

> **On OpenCode agents** a skill run as a command (`/name`) is refused if its text, with its arguments put in, holds a `` !`…` `` line: OpenCode runs it before any guardrail check. Write `` ! `cmd` `` with a space when the line is an example, or have the skill tell the agent to run the command with its shell tool. A skill that names a file with `@` or has a colon in its name is refused on OpenCode for the same reason; have the skill tell the agent to read the file with its read tool. OpenCode looks the name up from the top folder of the agent's git repository, or from `/` when there is none; a folder is only listed, so `@dev` alone is not refused. Remaining limits on OpenCode: an MCP server set in the agent's workspace starts its own program, and the agent's `.env` can set where OpenCode exports telemetry traces.

#### Description Best Practices

The description is critical — Claude uses it to decide whether to apply the skill. A good description:

```yaml
# ❌ Bad - too vague
description: Helps with code

# ✅ Good - specific actions and trigger terms
description: Reviews code for quality, security, and best practices. Use when reviewing pull requests, code changes, or asking "is this code good?"
```

Include:
1. **What it does**: Specific capabilities (reviews, generates, validates)
2. **When to use it**: Trigger phrases users would say ("review this PR", "is this secure?")

### Restricting Tool Access

Use `allowed-tools` to limit what Claude can do when a skill is active:

```yaml
---
name: read-only-analysis
description: Analyze code without making changes
allowed-tools: Read, Grep, Glob
---
```

This is useful for:
- Read-only skills that shouldn't modify files
- Security-sensitive workflows
- Analysis tasks that should never write

### Skill Size Guidelines

- **Keep `SKILL.md` under 500 lines.** Move detailed reference material to separate files.
- **Skill descriptions budget**: ~15,000 characters total across all skills. If you have many skills, some may be excluded from context.
- **Bundled scripts** run without consuming context tokens — only their output does.

### Multi-File Skills

For complex skills, use progressive disclosure — essential info in `SKILL.md`, details in supporting files:

```
my-skill/
├── SKILL.md           # Overview and navigation (<500 lines)
├── reference.md       # Detailed docs (loaded when needed)
├── examples.md        # Usage examples
└── scripts/
    └── validate.py    # Utility script (executed, not loaded)
```

In `SKILL.md`, reference the files:

```markdown
For detailed API reference, see [reference.md](reference.md).

To validate input, run:
```bash
python scripts/validate.py input.txt
```

### Agent Perspective

Agents see assigned skills in the standard Claude Code location:

```
~/.claude/skills/
├── verification/
│   └── SKILL.md
├── systematic-debugging/
│   └── SKILL.md
└── policy-code-review/
    └── SKILL.md
```

The agent's `CLAUDE.md` is also updated with a "Platform Skills" section:

```markdown
## Platform Skills

This agent has the following skills installed in `~/.claude/skills/`:

- `/verification` - Use with /verification command
- `/systematic-debugging` - Use with /systematic-debugging command
- `/policy-code-review` - Use with /policy-code-review command
```

This allows agents to answer "what skills do you have?" without scanning the filesystem.

### What This Means for Templates

**Templates should NOT include `.claude/skills/`** — skills are managed at the platform level and assigned per-agent. If your template includes skills in `.claude/skills/`, they will be seeded to the platform library on first deployment, then managed centrally.

### Syncing Skills

When skills are updated at the platform level, agents receive updates:
- **On next start**: Skills automatically injected
- **While running**: Use "Inject to Agent" button in Skills tab or MCP `sync_agent_skills` tool

### MCP Tools for Skills

Agents can interact with the skills system programmatically:

| Tool | Description |
|------|-------------|
| `list_skills` | List all platform skills |
| `get_skill` | Get skill details and content |
| `assign_skill_to_agent` | Assign a skill to an agent |
| `sync_agent_skills` | Re-inject skills to running agent |

### Skills vs. Slash Commands vs. CLAUDE.md

| Mechanism | Invoked By | Best For |
|-----------|------------|----------|
| **Skills** | Claude (automatic) | Reusable knowledge that applies across many situations |
| **Slash commands** | User (`/command`) | Specific actions the user explicitly requests |
| **CLAUDE.md** | Always loaded | Project-wide context and constraints |

**Use skills when**: The knowledge should apply automatically based on the task (e.g., always apply security review standards when reviewing code).

**Use slash commands when**: The user needs to explicitly trigger an action (e.g., `/deploy staging`).

---

## Custom Metrics

Agents can define custom KPIs displayed in the Trinity UI Metrics tab. This enables domain-specific observability beyond generic tool call counts.

### Metric Types

| Type | Description | Display | Example |
|------|-------------|---------|---------|
| `counter` | Monotonically increasing | Large number | "42 Messages" |
| `gauge` | Value that can go up/down | Number + optional unit | "12.5 Avg Words" |
| `percentage` | 0-100 with progress bar | Colored bar | "75% Success" |
| `status` | Enum/state value | Colored badge | "Active", "Idle" |
| `duration` | Time in seconds | Formatted time | "2h 15m" |
| `bytes` | Size in bytes | Formatted size | "1.2 MB" |

### How It Works

1. You declare metrics in `template.yaml` under `metrics:` — by editing the
   file, or from the agent's **Dashboard** tab with **Declare metric**
   (trinity-enterprise#1006). Both doors write the same place: the form edits
   the `metrics:` block in the agent's `template.yaml` and nothing is stored
   only in the database, so git sync carries a UI declaration to the repo like
   any hand edit.
2. Trinity reads that block and builds a per-agent **metric registry** — a
   validated, persisted record of what this agent claims to measure
   (trinity-enterprise#477). It is reconciled when the agent is created, when a
   `git pull` / reset / `pull_first` sync brings a new `template.yaml` in, when
   the container starts, and whenever you ask it to.
3. Your agent records **values** against those declarations.
4. Trinity renders them.

Step 3 is the **`record_metrics` MCP tool** (trinity-enterprise#478), and it is
the only write path — there is no second one and there will not be a third:

```
record_metrics(points=[
  {"metric": "cycles_completed", "value": 3},
  {"metric": "revenue", "value": 1240.50, "dims": {"region": "eu"}},
  {"metric": "pipeline_state", "value": "healthy",
   "ts": "2026-09-22T08:00:00Z"},
], execution_id="<from your Execution Context block>")
```

Each point is checked against the registry your declaration built. A batch is
all-or-nothing: if one point is wrong the whole batch is refused and every bad
point comes back with a reason code and a fix, so you can correct and re-send.
Four rules are worth knowing before your first call:

- **Declare first.** An undeclared name is refused with `metric_undeclared`.
  Add it to `metrics:` in `template.yaml` and call
  `refresh_metric_definitions` — the refusal's hint names that tool.
- **Values are not coerced.** `"42"` is not `42`, `true` is not `1`, and a
  `status` metric takes one of its declared labels, not a number.
- **Identity is `(metric, ts, dims)` — the value is not part of it.** Sending
  the same value twice deduplicates instead of double-counting. Sending a
  **different value at the same `(metric, ts, dims)` corrects** the stored point
  in place, and the result counts it as `corrected`. Keep the `ts` of the
  period the number describes (the week's close, say), so the chart stays one
  point per period. Last write wins.
- **Pass `execution_id`.** It links the batch to the turn and makes a
  re-delivered turn replay instead of recording twice. Without it, and without
  your own `ts`, a retry is treated as a new observation. Within one turn,
  re-sending a batch identical to an earlier one replays it (`replayed: true`,
  nothing written) even if you corrected the value in between. To restate it
  back, pass a fresh `idempotency_key`.

The old path — writing `metrics.json` into the workspace — is **retired**
(trinity-enterprise#479). Nothing reads that file any more:
`GET /api/agents/{name}/metrics` keeps its URL but is backed by the point store,
and it does **not** fall back to the file when the store is empty. An agent
still writing one gets compatibility finding **D-010**, which names the file's
keys and, separately, the keys that are declared nowhere. Delete the file once
you have declared its keys and switched to `record_metrics`.

Step 2 is what makes the fields below validated rather than merely documented:
a declaration Trinity cannot read is **dropped** from the registry and reported
as compatibility finding `D-009`, and a point recorded against a metric the
registry does not hold is rejected.

### Objectives name your metrics by name

If your agent has a role and a canon (Tandem framework §3.4), its objective
files set **targets** for these same metrics:

```yaml
# canon/objectives/q4-close-rate.yaml
metrics:
  - name: close_rate       # <- the SAME name as your template.yaml metrics: entry
    direction: up          # up | down | hold
    target: 35
    by: 2026-12-31
guard_metrics:             # optional: numbers that must not move meanwhile
  - name: cost_per_lead
    target: 40             # the level to hold, once you have a baseline
    tolerance: 5
```

`name` is the whole link: an objective does not carry its own copy of the
number, it names a metric you declared and Trinity joins the two
(trinity-enterprise#666). Two consequences worth knowing:

- **A name an objective uses must be declared in your `metrics:` block.** If it
  is not, the objective still shows — with a finding saying so and naming the
  fix, never a blank cell. Add it to `template.yaml` and call
  `refresh_metric_definitions`. (If the metric belongs to the role that *owns*
  the objective and you merely appear in its `supporting_agents`, there is
  nothing for you to fix — you get `metric_not_declared_here` instead.)
- **Declare `direction:` somewhere.** Without it on either the template metric
  or the objective's entry, nothing can say whether you are behind or ahead —
  only what the number is.

Read the join with the **`get_objectives`** MCP tool. It gives you target,
actual, freshness and the gap in one call, so do not compute a gap yourself
from `get_metrics` plus the file: `gap.status` is *position* relative to the
target (`behind` / `on_target` / `ahead`, or `on_target` / `off_target` for
`hold`), and `stale: true` means do not act on that number — record a fresh
point first.

A **guard** row carries `role: "guard"`. It is always judged as a hold —
`on_target` within its `tolerance` or `off_target`, never behind or ahead,
whatever the metric's own direction — and it is counted in `summary.guards`,
apart from the objective's own metrics. A guard with no `target` yet shows the
finding `guard_target_unset`.

### File Locations

- **Definitions**: `/home/developer/template.yaml` — read by the backend into
  the registry; also readable through
  `GET /api/agents/{name}/metrics/definitions`.
- **Values**: the `metric_points` store, written only by `record_metrics`.
  `/home/developer/metrics.json` is **retired** — unread, never served, and
  reported as D-010 if present. The agent-server route that used to serve it,
  `GET /api/metrics` on the container, is retired in place: it still exists but
  reads no file and answers `410` with
  `{has_metrics: false, superseded_by: "record_metrics / GET /api/agents/{name}/metrics", finding: "D-010"}`.

### Keeping the Registry in Sync

The registry is rebuilt from `template.yaml` at creation, on `git pull` /
`reset-to-main-preserve-state` / `git sync --pull_first`, and on container
start. **If your agent edits its own `metrics:` block and pushes** — the common
case, since the in-container auto-sync pushes rather than pulls — nothing on
the backend has seen the change until the agent restarts. Either restart it or
call:

```bash
POST /api/agents/{name}/metrics/definitions/refresh
```

The agent can call this itself with its own Trinity key. It is idempotent, and
it needs the agent to be **running** (409 otherwise). If the template cannot be
read or parsed, the registry is left exactly as it is (503) — Trinity never
retires a definition because it failed to read the file.

### Reading your own metrics back

`get_metrics(metric?, window?, since?, until?)` (trinity-enterprise#479) returns
your declarations joined to your recorded points, with a freshness verdict on
each. It is **self-scoped**: your key reads your own metrics and no one else's.

```
get_metrics()                      # every declared metric, bucketed, auto window
get_metrics(metric="revenue", window="30d")   # one metric, raw points
```

Two things to know before you interpret the answer:

- **Staleness has one rule, and it is not yours to compute:**
  `stale ⟺ now − last_point_at > 2 × cadence`. A metric with **no declared
  `cadence:`** is **never stale** — there is nothing for it to be late against,
  and `stale` comes back `null` rather than `false`, because "not stale" and
  "unanswerable" are different answers. If you want Trinity to be able to tell
  an operator that your number has gone quiet, declare a cadence.
- **`series` is bounded.** The default read gives you buckets (≤ 120 per
  series), not every point. Raw points come back only when you ask for one
  metric by name, capped, newest first.

An undeclared name comes back as `{success: false, undeclared: true}` with a
hint naming `refresh_metric_definitions` — the tool never throws, so a metric
read cannot end your turn.

Your declared metrics also render as **tiles on your Dashboard tab with no
`dashboard.yaml` at all**, and they render even when you are stopped. Each tile
shows when its point was recorded; a stale one is visibly marked rather than
shown as current. That is the payoff for declaring a cadence.

### template.yaml Metric Definitions

```yaml
metrics:
  # Counter - monotonically increasing value
  - name: messages_processed        # Internal identifier (snake_case)
    type: counter
    label: "Messages"               # Display label
    description: "Total messages"   # Tooltip text

  # Gauge - value that goes up and down
  - name: avg_response_time
    type: gauge
    label: "Avg Response"
    unit: "ms"                      # Optional unit label

  # Percentage - with color thresholds
  - name: success_rate
    type: percentage
    label: "Success Rate"
    warning_threshold: 80           # Yellow if below 80%
    critical_threshold: 50          # Red if below 50%

  # Status - enum with colored badges
  - name: current_state
    type: status
    label: "State"
    values:                         # Required for status type
      - value: "active"             # The value you pass to record_metrics
        color: "green"              # green, red, yellow, gray, blue, orange
        label: "Active"             # Display label
      - value: "idle"
        color: "gray"
        label: "Idle"
      - value: "error"
        color: "red"
        label: "Error"

  # Duration - time in seconds
  - name: last_cycle_duration
    type: duration
    label: "Last Cycle"
    description: "Duration of last processing cycle"

  # Bytes - size in bytes
  - name: cache_size
    type: bytes
    label: "Cache Size"
```

#### Additional fields

Four optional fields make a declaration useful to the platform rather than only
to a human reading it:

```yaml
metrics:
  - name: research_cycles
    type: counter
    label: "Research Cycles"
    cadence: 1h                     # how often you expect to record a point
    direction: up_good              # up_good | down_good | neutral (default)
    aggregation: sum                # last (default) | sum | avg
    dimensions: [region, source]    # the dimension keys a point may carry
    x-owner: research-team          # `x-` keys pass through untouched
```

| Field | What it is for |
|-------|----------------|
| `cadence` | The expected interval between points. Freshness is judged against it ("no point within 2× cadence"), so `1h` means a gap over two hours is worth surfacing. Written as `<n>s`/`m`/`h`/`d`/`w` or an ISO 8601 duration (`PT15M`, `P1D`, `P1DT12H`, `P1W`). Must be between 60 seconds and 366 days. **Years and months are rejected** — `1y` and `P1M` are not fixed durations, so they cannot be compared against a timestamp. |
| `direction` | Which way is good, so a rise can be rendered as an improvement rather than just a change. |
| `aggregation` | How a window of points collapses into one number. |
| `dimensions` | The dimension keys a recorded point is allowed to carry. Each follows the `name` charset; at most 10. |
| `x-…` | Your own annotations. Preserved verbatim (up to 20 keys / 1 KB per metric) and never interpreted. |

#### Rules Trinity enforces

- `name` must match `^[a-z][a-z0-9_]{0,63}$`. It is the key your points are
  stored under, so `Cycles` and `cycles` are not two metrics — the first is
  simply invalid.
- `type` must be one of the six above. `values:` is required for `status` and
  refused for everything else.
- Thresholds must be numbers (`true` is not a number).
- Status colors come from `green`, `red`, `yellow`, `gray`, `blue`, `orange`,
  `purple`.
- Limits: 50 metrics per agent, 50 status values, 10 dimensions; `label` ≤ 200
  characters, `description` ≤ 1000, `unit` ≤ 32.
- **A malformed entry is dropped, not repaired.** The rest of your block still
  works, and the compatibility report (`D-009`) names exactly what was dropped
  and why.

#### Changing a metric later

Everything except `type` updates in place on the next sync — rename a label,
add a threshold, tighten a cadence.

**Changing a metric's `type` is a new metric name; the old one retires.**
Trinity refuses an in-place type change: points are stored by name, so turning
a `status` into a `gauge` would leave every value already recorded
uninterpretable. The refusal is not silent — the definitions response shows
`type_conflict` with the type you declared, and the refresh summary names it.
Pick a new name and let the old metric retire; that keeps the break visible
instead of corrupting the history.

A metric you delete from `template.yaml` is **retired**, not erased — its
definition is kept so past values can still be read, and re-declaring the same
name brings the original row back.

#### How long values are kept

Points are kept for `metrics_retention_days` (default 365, `0` = forever) and
an agent may record `metrics_daily_point_cap` of them per UTC day (default
100,000, `0` = unlimited). Both are operator-adjustable — an operator sets them
through Settings, or bootstraps them with `METRICS_RETENTION_DAYS` /
`METRICS_DAILY_POINT_CAP` — and both are **enforced**: a sweep prunes past the
window, and crossing the cap is a 429 telling you when to come back. Read the
live numbers from `GET /api/agents/{name}/metrics/definitions` → `policy`
rather than hard-coding them; they now carry `enforced: true` and say which
tier supplied each value.

Two consequences for an author. A backfill older than the window is refused
(`ts_before_retention`) rather than accepted and pruned minutes later. And the
cap counts WRITES, not observation times, so backfilling last year's points
still spends today's budget.

### `metrics.json` — retired, and how to migrate off it

Older guides told you to write current values into
`/home/developer/metrics.json`. **Nothing reads that file.** It is not served,
not used as a fallback, and its presence is reported as compatibility finding
**D-010**: *"metrics.json is superseded and no longer served — record these
values with `record_metrics`"*, with the detail naming its keys and which of
them have no `template.yaml metrics:` entry.

The container's own `GET /api/metrics` no longer reads it either. That route is
kept so nothing 404s, but it parses nothing and answers `410` with
`{has_metrics: false, superseded_by: "record_metrics / GET /api/agents/{name}/metrics", finding: "D-010"}`.
Read your declarations from `GET /api/template-info` and your values from
`GET /api/agents/{name}/metrics` (or the `get_metrics` MCP tool).

Trinity refuses to serve it deliberately rather than as an oversight. Two
sources for one number is the problem this whole area exists to remove, and
"serve the file when there is nothing better" is exactly how two sources drift
apart without anyone noticing.

To migrate, per key:

1. Declare it in `template.yaml` under `metrics:` (with a `cadence:`).
2. Call `refresh_metric_definitions` (or restart the agent).
3. Replace the file write with `record_metrics(points=[...])`.
4. Delete `/home/developer/metrics.json`.

### Complete Example

**template.yaml:**
```yaml
name: research-agent
display_name: Research Agent
description: Autonomous researcher

resources:
  cpu: "1"
  memory: "2g"

metrics:
  - name: research_cycles
    type: counter
    label: "Research Cycles"
    description: "Total research cycles completed"

  - name: findings_discovered
    type: counter
    label: "Findings"
    description: "Total findings discovered"

  - name: research_status
    type: status
    label: "Status"
    values:
      - value: "active"
        color: "green"
        label: "Researching"
      - value: "idle"
        color: "gray"
        label: "Idle"

  - name: last_cycle_duration
    type: duration
    label: "Last Cycle"
```

**Recording values from your agent:**
```
record_metrics(points=[
  {"metric": "research_cycles", "value": 5},
  {"metric": "findings_discovered", "value": 23},
  {"metric": "research_status", "value": "idle"},
  {"metric": "last_cycle_duration", "value": 180},
], execution_id="<from your Execution Context block>")
```

No timestamp is needed — Trinity stamps it. Pass your own `ts` only when you are
recording an observation from a *different* moment: a backfill, or a period
close (a weekly total stamped at the week's end). To correct that figure later,
send the new value with the **same** `ts` and dims. It restates the point
rather than adding a second one.

**In CLAUDE.md instructions:**
```markdown
## Metrics Tracking

After each research cycle, call `record_metrics` with:
- `research_cycles` — the new total
- `findings_discovered` — the new total
- `research_status` — "active" during work, "idle" when done
- `last_cycle_duration` — seconds

Pass the `execution_id` from your Execution Context block so a re-delivered
turn replays instead of double-counting. Never write metrics.json — it is
retired and nothing reads it.
```

---

## Agent Dashboard

Agents can define a custom dashboard displayed in the Trinity UI Dashboard tab.

### You may not need one

If you declare metrics in `template.yaml` and record them with
`record_metrics`, Trinity renders them as **tiles on your Dashboard tab with no
`dashboard.yaml` at all** (trinity-enterprise#479). Each tile carries the value,
the point time and a stale mark, and they render even while you are stopped.

Write a `dashboard.yaml` when you want *more* than your numbers — tables, lists,
markdown, links, images — or when you want to arrange them into sections.

### File Location

Save the dashboard configuration to **`/home/developer/dashboard.yaml`** — the root of the agent's working directory.

If the file does not exist, your declared metrics are still shown as tiles; the
rest of the dashboard simply has nothing to render.

### Basic Structure

```yaml
title: "My Agent Dashboard"
refresh: 30                    # Auto-refresh interval (seconds, min 5)

sections:
  - title: "Status"
    layout: grid               # 'grid' or 'list'
    columns: 3                 # 1-4 columns
    widgets:
      - type: metric
        label: "Total Tasks"
        value: 42
        trend: up

      - type: status
        label: "System"
        value: "Healthy"
        color: green           # green, red, yellow, gray, blue, orange

      - type: progress
        label: "Disk Usage"
        value: 75
        color: yellow
```

### Widget Types

| Type | Required Fields | Description |
|------|----------------|-------------|
| `metric` | label, value¹ | Number with optional trend (up/down) |
| `status` | label, value¹, color¹ | Colored badge |
| `progress` | label, value¹ | Progress bar (0-100) |
| `text` | **content** | Plain text (NOT `text` or `value`) |
| `markdown` | **content** | Rendered markdown |
| `table` | columns, rows | Tabular data |
| `list` | **items** | Bullet/numbered list (NOT `values` or `list`) |
| `link` | label, **url** | Clickable link (NOT `href`) |
| `image` | src, alt | Image display |
| `divider` | - | Horizontal line |
| `spacer` | - | Vertical space |

¹ Not required when the widget carries `metric: <name>` — Trinity fills it from
the declared metric (see below). Older base images still require it; keep a
placeholder there.

This table is the closed set. Anything else — a chart, badge, or countdown widget, for example — is stripped by the agent server before render, appears in the Dashboard tab's warning banner, and fails compatibility check D-002 by name. For trend lines, give `metric`/`progress` widgets a stable `id:` — Trinity records their values on every fetch and draws the sparkline itself.

### Binding a widget to a declared metric

Do **not** hand-write a business number into `dashboard.yaml`. Declare it, record
it, and name it:

```yaml
widgets:
  - type: metric
    label: "Monthly Revenue"
    metric: revenue          # the template.yaml metrics: name
```

Trinity fills `value`, `color`, sparkline `history`, the point time and the
stale mark from the registry on every read, and it **skips** bound widgets when
it snapshots the dashboard — so the number keeps exactly one source.

Works on `metric`, `status` and `progress` widgets. An undeclared name shows the
reason on the widget and **no number**; a metric store outage degrades that one
widget and leaves the rest of the dashboard alone.

> **Older base images: keep a placeholder `value:`.** The relaxed validation
> (`value` — and `color` on a status widget — optional when `metric:` is set)
> ships in the agent base image. An agent running an image built before
> trinity-enterprise#479 still enforces the strict rule, so its `dashboard.yaml`
> fails validation and the tab falls back to the cached copy, which an operator
> reads as "stale" for entirely the wrong reason. Until your agent is on a
> rebuilt image, write both:
>
> ```yaml
>   - type: metric
>     label: "Monthly Revenue"
>     metric: revenue
>     value: 0          # placeholder for older base images; the backend
>                       # OVERWRITES it whenever the binding resolves, so this
>                       # number is never what an operator sees
> ```
>
> Remove it once the agent is rebuilt. Keeping it costs nothing but noise.

**Unbound widgets still work** — an author-written `value:` is read from the file
and snapshotted for history, exactly as before. For a *business* number that path
is deprecated: it has no declaration, no validation and no cadence, so nothing
can say whether what it shows is still current.

### Widget Examples (All Types)

**IMPORTANT**: Use exact field names shown below. Common mistakes:
- `text` widget requires `content` (not `text`, `value`, or `label`)
- `list` widget requires `items` (not `values`, `list`, or `content`)
- `link` widget requires `url` (not `href` or `link`)

```yaml
widgets:
  # METRIC - numeric value with optional trend
  - type: metric
    label: "Total Tasks"        # Required
    value: 42                   # Required (number)
    trend: up                   # Optional: up, down
    trend_value: "+12%"         # Optional
    unit: "tasks"               # Optional
    description: "Since start"  # Optional

  # STATUS - colored badge
  - type: status
    label: "System Status"      # Required
    value: "Healthy"            # Required (string)
    color: green                # Required: green, red, yellow, gray, blue, orange, purple

  # PROGRESS - progress bar (0-100)
  - type: progress
    label: "Disk Usage"         # Required
    value: 75                   # Required (0-100)
    color: yellow               # Optional: green, red, yellow, blue

  # TEXT - plain text (NOT 'text' or 'value'!)
  - type: text
    content: "This is plain text"  # Required - MUST use 'content'
    size: md                       # Optional: xs, sm, md, lg
    color: gray                    # Optional
    align: center                  # Optional: left, center, right

  # MARKDOWN - rendered markdown
  - type: markdown
    content: "**Bold** and *italic* text"  # Required - MUST use 'content'

  # TABLE - tabular data
  - type: table
    title: "Recent Events"      # Optional
    columns:                    # Required
      - { key: date, label: Date }
      - { key: event, label: Event }
    rows:                       # Required
      - { date: "2024-01-01", event: "Started" }
      - { date: "2024-01-02", event: "Completed" }
    max_rows: 5                 # Optional

  # LIST - bullet or numbered list (NOT 'values'!)
  - type: list
    title: "Tasks"              # Optional
    items:                      # Required - MUST use 'items'
      - "Task 1"
      - "Task 2"
      - "Task 3"
    style: bullet               # Optional: bullet, number, none
    max_items: 10               # Optional

  # LINK - clickable link (NOT 'href'!)
  - type: link
    label: "Documentation"      # Required
    url: "https://example.com"  # Required - MUST use 'url'; an http(s) address, a Trinity path like /agents/name, or a mailto:/tel: address (anything else is stripped)
    external: true              # Optional: opens in new tab
    style: button               # Optional: 'button' or omit for text link
    color: blue                 # Optional

  # IMAGE - image display
  - type: image
    src: "/files/chart.png"     # Required (or full URL)
    alt: "Chart description"    # Required
    caption: "Weekly metrics"   # Optional

  # DIVIDER - horizontal line
  - type: divider

  # SPACER - vertical space
  - type: spacer
    size: lg                    # Optional: sm (8px), md (16px), lg (32px)
```

### Updating Dashboard Data

Your agent updates the dashboard by rewriting `dashboard.yaml`. Use dynamic values:

```yaml
widgets:
  - type: metric
    label: "Processed"
    value: 127              # Update this value in your agent
    description: "Last run: 2 min ago"
```

**Note**: Agent must be running for dashboard to display. See `docs/memory/feature-flows/agent-dashboard.md` for complete schema.

---

## Agent-Defined Pipelines (#919)

If your agent runs a long-running, multi-stage pipeline (e.g. perception → incubation → synthesis → publish → measure), you can make its shape and live state **uniformly discoverable** by Trinity — **without** Trinity owning the DAG, the execution, or the recovery. You own all of that (via schedules, events, the operator queue, and the pre-check hook); Trinity only **reads** two files you publish.

### The file contract

Publish two kinds of file inside your container:

```
~/.trinity/pipelines/<pipeline_id>.yaml                  # definition (the DAG)
~/.trinity/pipeline-state/<pipeline_id>/<instance_id>.json  # live state per instance
```

- **`<pipeline_id>`** and **`<instance_id>`** must match `^[A-Za-z0-9._-]+$` (no `/`, no `..`). Trinity interpolates them into read paths and rejects anything else.
- **`<instance_id>` SHOULD be time-sortable.** Trinity selects the *latest* instance by the state file's mtime, tie-broken by `instance_id` lexically.
- Authoritative schemas (validate your files against these):
  - [`docs/schemas/agent-pipeline.schema.json`](schemas/agent-pipeline.schema.json) — the definition
  - [`docs/schemas/agent-pipeline-state.schema.json`](schemas/agent-pipeline-state.schema.json) — the state. **Required:** `instance_id`, `current_stage`, `health`, `updated_at` (ISO-8601), `escalations` (array). Trinity reads exactly these for its summary.

Minimal example:

```yaml
# ~/.trinity/pipelines/research.yaml
id: research
name: Daily Research Pipeline
stages:
  - id: collect
  - id: synthesize
  - id: publish
```

```json
// ~/.trinity/pipeline-state/research/2026-06-26T1200.json
{
  "instance_id": "2026-06-26T1200",
  "pipeline_id": "research",
  "current_stage": "synthesize",
  "health": "green",
  "updated_at": "2026-06-26T12:05:00Z",
  "escalations": []
}
```

### Reading it back (MCP tools)

Two thin, read-only MCP tools wrap the existing agent file-browser surface — no new backend endpoint, no Trinity-side DB:

- **`list_agent_pipelines(agent_name)`** — enumerates `pipelines/*.yaml`, each with a health summary from its latest instance (`current_stage`, `health`, `open_escalations`, `updated_at`). Returns `[]` when you publish no pipelines. A *stopped/unreachable* agent surfaces a real error, not an empty list (the files live in the container).
- **`get_agent_pipeline_state(agent_name, pipeline_id, instance_id?)`** — the full parsed state JSON for one instance; omit `instance_id` for the latest. A missing pipeline/instance returns a clean not-found (never a 500).

`open_escalations` counts `escalations[]` entries that are still open — an entry is open unless it carries `open: false`, `resolved: true`, or `status` in `{resolved, closed, done}`.

### Grouping escalations by pipeline (operator-queue convention)

When you escalate a stuck stage to the **operator queue**, put the pipeline coordinates in the queue item's free-form `context` JSON so escalations group by pipeline in the UI — **no Trinity schema change**:

```json
{ "pipeline_id": "research", "instance_id": "2026-06-26T1200", "stage": "synthesize" }
```

### Driving it (agent-side heartbeat — not Trinity)

Stage advancement, retry, and escalation are owned by your agent: run a single `pipeline-tick` skill on a cron schedule, gated by your `~/.trinity/pre-check` hook so it's near-free when nothing needs attention. That heartbeat ships with the **`agent-dev:add-pipeline`** plugin in [`abilityai/abilities`](https://github.com/abilityai/abilities), **not** with Trinity.

> **Adoption note:** these tools ship as MCP + docs only. Existing agents return `[]` until they adopt this file convention — that's by design, not a bug.

---

## Operator Communication Is Asynchronous (fire-and-park) — #1402

All human/operator communication on Trinity is **asynchronous**, mediated by the operator queue (the Operating Room UI). An agent raises an ask with the **`ask_operator`** MCP tool: the platform validates it at the call, stores it, shows it to the person and returns a receipt. The queue file (`~/.trinity/operator-queue.json`) still works as a fallback for two releases, then it is removed. Design your agent around this from day one:

**The contract: fire-and-park, never block-and-wait.**

1. **Park** the request (approval / question / alert) with `ask_operator`, or, as the fallback, by appending an entry to the queue file.
2. **End the turn.** A turn must never wait, poll, or sleep for a human response — a human may answer in minutes or days, and a blocked turn burns its entire timeout budget while pinning platform capacity. Never assume a synchronous human answer is available mid-turn.
3. **Process the outcome in a later turn.** `get_my_ask` returns how an ask ended (answered, cancelled or expired, with the answer when there is one), and the Execution Context block of the system prompt lists the agent's asks that ended in the last 24 hours and the ones still pending. Do not re-ask what is still pending (#3247): if the facts changed, raise the new ask with `replaces` set to the pending ask's `request_id` — the earlier ask ends as replaced, never edited in place; if a person answered first the replace is refused `replaces_ended` and the answer stands, and repeating a pending ask's `proposal` without `replaces` is refused `already_pending`. For a queue-file entry, check the file for `status: "responded"` items, act on them, then mark them `"acknowledged"`. On an approval the answer is one of the agent's own options or the platform-reserved value `(something else)` (#3242): none of the options is approved — carry out none of them — and the person's instruction is in `response_text`. Never list `(something else)` as an option yourself; `ask_operator` refuses it. Write atomic asks (#3243): one decision per ask, a one-glance title (at most 120 characters), and at most 5 short options that name the choice only — the full rules are in the `ask_operator` tool description, and a queue-file entry over the caps is held as `invalid_options` / `invalid_title`. A queue-file entry with `type: "credential"` is addressed by the platform (the primary person, else the owner when the primary cannot open the agent in their Workspace; `addressed_to_email` is ignored), and one that cannot be filed is held as `role_cannot_open_agent`, `no_person` or `invalid_credential` (#4599): raise it with `ask_for_credential` instead, whose refusal names the reason and the remedy.

**Ask before irreversible actions.** Before an action the platform cannot undo or verify — payments, emails/messages through the agent's own credentials, public posts, destructive deletions — park an `approval` and end the turn when uncertain. Put the exact action in the ask's `proposal`. This matters most under re-delivery: pull-mode coordination (#1081) re-runs a turn whose worker died, so a task you receive may have partially run before. Check your own records and your earlier asks before repeating an irreversible effect; do the reversible parts first and gate only the irreversible step.

**Words in a conversation are not an answer.** An approval is answered only on its card, or with the platform's answer command in a chat channel (in Telegram, `/approvals`). While it is pending, an agent that reads "approved" in a chat must not do the proposed action: the recorded answer may run the proposal itself, so the action would run twice. The platform prompt tells every agent this; it is guidance to the model, not a hold.

**Request IDs must be globally unique.** Derive them from the current execution ID (`approval-{execution_id}-{short-slug}`, execution ID is in the Execution Context block of your system prompt). Asking again with the same ID returns the first ask's receipt instead of making a second ask, which makes a re-park under re-delivery idempotent. The same rule makes date-serial IDs (`req-20260307-001`) dangerous: a second task that picks the same ID gets the first ask's receipt and its own request is never raised.

**Plan for the response's return path.** Only a *future turn* can act on the answer:

- When the receipt says `wakes_on_ending: true` (the owner turned on "Wake this agent when its asks end"), the platform starts a turn when the ask ends.
- An agent with a schedule or heartbeat picks the outcome up on the next run — nothing extra needed.
- An agent with **no** future turn (one-shot webhook/chat tasks) and no wake must include resume instructions in the request itself ("after approving, re-trigger schedule X" / "after answering, send me a chat message") — otherwise an approved action never executes.
- Set `expires_at` on gating requests. An expired ask is denied by timeout: do not proceed, and do not re-ask the same action without new information. A re-ask names the expired ask in `supersedes_expired`; repeating an expired `proposal` without that link is refused.

**This is a compliance contract, not a security boundary.** The agent decides whether to ask at all, so a misbehaving or prompt-injected agent can skip parking; with the queue file it can also forge a response in its own file. Only a person can end an ask raised with `ask_operator` (agent- and system-scoped keys are refused), and `get_my_ask` reads the platform's record rather than a file the agent writes. Even so, operators must not treat "the agent asked for approval" as a guarantee; rails that need a hard guarantee belong behind confined Trinity-owned tools, not agent-side judgment. The queue's value here is disciplined recovery plus an audit trail.

The `ask_operator` tool description documents every field and each named refusal; the fallback queue-file protocol (JSON schema, request types, priorities, hygiene) is in the platform system prompt every agent receives. The escalation-grouping convention for pipelines is in [Agent-Defined Pipelines](#agent-defined-pipelines-919) above.

---

## Memory Management

Agents manage their own memory. Trinity provides storage, not strategy. Each agent can implement memory however it sees fit.

The recommended home is the repo-level `memory/`, committed, so it travels with the agent — see [Directory Structure](#directory-structure); it is shared across every user of the agent, so per-person facts go through `write_user_memory`.

### Example Structure (Optional)

This is a suggested pattern, not a requirement:

```
memory/
├── context.md           # Long-term learned context
├── preferences.json     # Agent preferences (never a person's details — use write_user_memory)
├── session_notes/       # Per-session working notes
│   └── 2025-12-05.md
└── summaries/           # Compressed old context
    └── 2025-11.md       # Monthly summary
```

---

## Content Folder Convention

For agents that generate large files (videos, audio, images, exports), Trinity provides a standard convention to prevent Git repository bloat.

### The Problem

Large generated files:
- Bloat Git repositories (video files can be 100s of MB)
- Slow down GitHub sync operations
- Risk accidental commits

### The Solution

Trinity automatically creates a `content/` directory structure:

```
/home/developer/content/
├── videos/      # Generated video files
├── audio/       # Generated audio files
├── images/      # Generated images
└── exports/     # Data exports, large files
```

**Key Properties:**
- ✅ **Persists** - Files survive container restarts (same Docker volume as workspace)
- ✅ **Excluded from Git** - Automatically added to `.gitignore`
- ✅ **Not synced** - Git sync ignores `content/` directory

### Usage in Your Agent

When generating large assets, save them to `content/`:

```python
# In your agent's scripts
output_path = "/home/developer/content/videos/my-video.mp4"
```

```markdown
# In your CLAUDE.md
When generating videos, save them to `content/videos/`.
When exporting data, save to `content/exports/`.
```

### reports/ vs content/

| Directory | Synced to Git? | Use For |
|-----------|---------------|---------|
| `reports/<kind>/` | ✅ Yes | Small dated files you want versioned (`reports/weekly/2026-10-19-summary.md`; see [Directory Structure](#directory-structure)). Older templates use `outputs/`, which still works |
| `content/` | ❌ No | Large files that shouldn't be in Git (videos, audio) |

---

## Package Persistence

When agents install system packages (via `apt-get`, `npm install -g`, etc.), those packages are lost when the container is updated. Trinity provides a setup script convention to handle this.

### How It Works

1. When an agent installs a system package, it also appends the command to `~/.trinity/setup.sh`
2. On container start, Trinity runs this script automatically
3. Packages are reinstalled, surviving image updates

### Setup Script Location

```
/home/developer/.trinity/setup.sh
```

This file lives in the persistent workspace volume and survives container recreation.

### Usage Pattern

When installing packages, always add them to the setup script:

```bash
# Install the package
sudo apt-get install -y ffmpeg

# Remember it for future container starts
mkdir -p ~/.trinity
echo "sudo apt-get install -y ffmpeg" >> ~/.trinity/setup.sh
```

### Pre-configuring in Templates

Templates can ship with a pre-defined `setup.sh`:

```
my-agent/
├── .trinity/
│   └── setup.sh          # Pre-defined package installations
├── template.yaml
└── CLAUDE.md
```

Example `setup.sh` for a video processing agent:

```bash
#!/bin/bash
# Package persistence script - runs on every container start

# System packages
sudo apt-get update -qq
sudo apt-get install -y -qq ffmpeg imagemagick

# Global npm packages
npm install -g typescript ts-node

# Python packages (user-space)
pip install --user opencv-python moviepy
```

### What Goes Where

| Package Type | Persists Automatically? | Setup Script Needed? |
|--------------|------------------------|---------------------|
| `pip install --user` | ✅ Yes (in ~/.local) | No |
| `npm install` (local) | ✅ Yes (in node_modules/) | No |
| `go install` | ✅ Yes (in ~/go/) | No |
| `apt-get install` | ❌ No | Yes |
| `npm install -g` | ❌ No | Yes |
| System-level configs | ❌ No | Yes |

### Best Practices

1. **Prefer user-space installs**: `pip install --user`, local `npm install` when possible
2. **Keep setup.sh idempotent**: Use `-y` flags, check if already installed
3. **Minimize apt-get**: Each install adds startup time
4. **Document dependencies**: List required packages in README.md
5. **Do not `exec` the last step**: the platform protects the running `setup.sh` from the orphan sweep by its command line, and `exec` replaces that command line, so a long final install can be killed
6. **Never write credentials or shell-init files from setup.sh**: `setup.sh` installs packages and system dependencies. Don't put a token in it, and don't have it write `~/.profile`, `~/.bashrc` or another shell startup file to make a variable survive restarts. `$HOME` is the repo root, so that file lands in the working tree and runs in any shell that reads it at startup. The platform's own credential writes refuse shell startup files for that reason (`DENY_GLOBS` in `src/backend/services/credential_paths.py`). For a credential that has to persist, put it in `.env` through [Credential Management](#credential-management)

---

## Compatibility Checklist

An agent is Trinity-compatible if:

### Required Files
- [ ] Has `template.yaml` with required fields (name, display_name, description, version); `resources` is optional and inherits the instance default when omitted
- [ ] Has `CLAUDE.md` with identity and domain-specific instructions
- [ ] Has `.mcp.json.template` with `${VAR}` placeholders (if using MCP servers)
- [ ] Has `.env.example` documenting required credentials
- [ ] Has `.gitignore` excluding secrets and large content

### Directory Structure
- [ ] (Optional) Has `docs/` directory for documentation

### Security
- [ ] No credentials stored in repository
- [ ] `.mcp.json` and `.env` are gitignored
- [ ] Sensitive files excluded from git sync paths

### Credentials (see "Declaring Credentials")
- [ ] Every `${VAR}` in `.mcp.json.template` is declared in `credentials:` (T-015 checks this)
- [ ] Every declared variable is documented in `.env.example` (K-001 checks this)
- [ ] `credentials: {}` is stated explicitly if the agent needs nothing
- [ ] No platform-injected variable (`GEMINI_API_KEY`, `GITHUB_PAT`, `TRINITY_*`, …) is
      declared as something an operator supplies
- [ ] (Optional) `credential_setup:` describes each variable, and every `name` in it is
      declared in `credentials:`
- [ ] No `${my-key}` or `${VAR:-default}` — neither form is visible to Trinity's readers

### Behavior
- [ ] Agent CLAUDE.md focuses on domain-specific instructions
- [ ] Can run both locally and on Trinity platform
- [ ] Starts and reports what it can do with NO credentials configured

---

## Migration Guide

To convert an existing agent to Trinity-compatible:

1. **Create repository structure** matching the directory layout above
2. **Extract CLAUDE.md** from current instructions (domain-specific only)
3. **Create template.yaml** with metadata and credentials
4. **Create .mcp.json.template** from current .mcp.json (replace values with ${VAR})
5. **Create .env.example** listing all required variables
6. **Add .gitignore** excluding secrets and platform directories
7. **Deploy to Trinity** and verify

---

## Best Practices

### Security
- Never commit secrets to the repository
- Use `.env.example` with placeholder values, not real credentials
- Add `.env` and `.mcp.json` to `.gitignore`
- Review git diffs before committing

### Credential Naming
Use descriptive names that indicate the service:
```
TWITTER_API_KEY          # Good
CLOUDINARY_API_SECRET    # Good
API_KEY                  # Bad - too generic
KEY1                     # Bad - meaningless
```

### Template Validation
Before publishing, verify:
- [ ] `template.yaml` has all required fields
- [ ] All `${VAR}` placeholders in `.mcp.json.template` are listed in `credentials`
- [ ] `.env.example` documents all variables
- [ ] No secrets are committed anywhere

### Domain Focus
- Keep CLAUDE.md focused on your agent's specialty
- Let Trinity handle collaboration and infrastructure
- Put versioned work products in named folders (`reports/<kind>/`, `docs/`); large media in `content/`

### Documentation
- Keep documentation in a `docs/` folder
- Use README.md for quick-start and overview
- Document workflows, integrations, and constraints

---

## Autonomous Agent Design

Trinity agents achieve autonomy through a three-phase lifecycle:

```
DEVELOP → PACKAGE → SCHEDULE
```

1. **Develop** — Refine procedures interactively until they consistently produce good results
2. **Package** — Codify proven procedures as slash commands in `.claude/commands/`
3. **Schedule** — Run commands on cron via `schedules:` in template.yaml or the UI

### Autonomy Design Principles

| Principle | Description |
|-----------|-------------|
| **Self-contained** | No user input during execution |
| **Deterministic output** | Consistent format for parsing/alerts |
| **Graceful degradation** | Partial results better than failure |
| **Bounded scope** | Predictable runtime and cost |
| **Idempotent** | Safe to run multiple times |

### Quick Example

```yaml
# template.yaml
schedules:
  - name: Morning Health Check
    cron: "0 8 * * *"
    message: "/health-check"
    timezone: "UTC"
    enabled: true
```

```markdown
# .claude/commands/health-check.md
---
description: Automated fleet health check
allowed-tools: mcp__trinity__list_agents, mcp__trinity__get_agent
---

# Health Check
1. List all agents using `mcp__trinity__list_agents`
2. Evaluate context usage and last activity
3. Generate structured report
```

→ **Full guide**: [Autonomous Agent Design Guide](AUTONOMOUS_AGENT_DESIGN.md)

---

## Stop hook authoring — release inherited stdout

The Trinity platform reads the agent's `{"type":"result"}` JSON from Claude
Code's stdout pipe. Stop hooks inherit that pipe FD by default. If a hook
spawns a long-running subprocess that calls `setsid()` (`ssh` from
`git push` is the canonical case — see [#586](https://github.com/abilityai/trinity/issues/586) /
[#618](https://github.com/abilityai/trinity/pull/618)), the subprocess can
hold the pipe open during network I/O even after Claude exits. The
platform catches this via the `kill_cgroup_orphans()` sweep in
`drain_reader_threads` (SIGKILLs anything in the container cgroup outside
the allowlist) so your agent still completes, but the
slow path adds drain latency and shows up in `[METRIC] drain_outcome` log
lines with `outcome=natural` or `outcome=force_close`. Defensive hooks
avoid the slow path by releasing the inherited stdout FD before any
blocking I/O:

```bash
#!/bin/bash
exec 1>/dev/null    # release stdout pipe FD; keep stderr for diagnostics
set +e
git push origin HEAD
```

Closing stdout only (not stderr) preserves error messages from a failing
`git push`. Non-shell hook runtimes need the equivalent:

- **Python**: `sys.stdout = open(os.devnull, "w")` before spawning.
- **Node**: `process.stdout.destroy()` (or redirect with `stdio` when
  spawning child processes).

---

## Revision History

| Date | Changes |
|------|---------|
| 2026-10-19 | **Recommended workspace layout (#3797)**: Directory Structure restated as three zones (platform-owned / committed / volume-only), with three rules (root holds identity and config only; derived files are regenerated; memory goes in the committed `memory/`), `project_files/<slug>/`, `$TMPDIR` scratch, gitignored side clones vs submodules (#2366), and the `.gitignore` read as a consequence of the zones. Removes the stale `.claude/skills-library/` mount line |
| 2026-09-22 | **Reading metrics (ent#479)**: added `get_metrics` and the one `2 x cadence` staleness rule (declare a `cadence:` or your metric can never be called stale); declared metrics render as Dashboard tiles with no `dashboard.yaml`; `dashboard.yaml` widgets may bind `metric: <name>`, with the placeholder-`value:` rule for agents on a pre-#479 base image, and a binding to a **retired** metric is refused (`metric_retired`) rather than shown as current. **`metrics.json` is retired** — unread, never served, reported as D-010, with migration steps; the container's `GET /api/metrics` is retired in place and answers `410` with the superseded payload |
| 2026-09-06 | **Widget Types**: stated as a closed set; no chart/badge/countdown widget exists (#2110) |
| 2026-02-05 | **Credential System Refactor (CRED-002)**: Updated Credential Management section for new simplified system; Direct file injection replaces Redis-based assignments; Export/Import with encrypted `.credentials.enc` for git storage; Auto-import on agent startup |
| 2026-01-27 | **Advanced Skills & CLAUDE.md**: Added 8 new skill frontmatter fields (`disable-model-invocation`, `user-invocable`, `argument-hint`, `model`, `context`, `agent`, `hooks`); Added invocation control table; Added string substitutions (`$ARGUMENTS`, `$N`, `${CLAUDE_SESSION_ID}`); Added dynamic context injection (`!`command``); Added skill size guidelines; Added CLAUDE.md imports (`@path` syntax) and best practices table |
| 2026-01-26 | **Platform Skills Best Practices**: Expanded Platform Skills section with comprehensive skill writing guidance; Added SKILL.md format, frontmatter fields, description best practices, `allowed-tools` for restricting tool access, multi-file skill patterns, Skills vs Commands vs CLAUDE.md comparison table; Emphasized skills as the recommended way to encode reusable knowledge |
| 2026-01-25 | **Platform Skills**: Added new section documenting centralized Skills Library; Skills managed at platform level, mounted read-only into agents; Three skill types (policy, procedure, methodology); Updated directory structure and .gitignore notes |
| 2026-01-13 | **Dashboard widget examples**: Added complete examples for ALL 11 widget types with required field names highlighted; Added warning box about common field name mistakes (`content` not `text`, `items` not `values`, `url` not `href`) |
| 2026-01-13 | Added Agent Dashboard section with YAML schema and widget types reference |
| 2026-01-12 | Expanded Custom Metrics section: added file locations, complete template.yaml examples for all 6 metric types (counter, gauge, percentage, status, duration, bytes), metrics.json format with last_updated field, complete working example, and CLAUDE.md integration guidance |
| 2026-01-12 | Updated .gitignore: added instance-specific files (.npm, .ssh, .trinity, .cache, .claude.json, .sudo_as_admin_successful); clarified what to commit vs exclude from .claude/ directory |
| 2026-01-12 | Added Package Persistence section with setup.sh convention for surviving container updates |
| 2026-01-12 | Simplified guide: removed Platform Injection, Testing Locally, Troubleshooting, Registering with Trinity, Multi-Agent Systems sections; Made memory/ optional; Added docs/ best practice |
| 2026-01-01 | Added Autonomous Agent Design section with lifecycle overview; Reference to detailed guide |
| 2025-12-30 | Documented Source Mode (default) vs Working Branch Mode (legacy) in Git Configuration; Removed Task DAG/workplan content (feature removed 2025-12-23) |
| 2025-12-27 | Added Content Folder Convention for large generated assets (videos, audio, images) |
| 2025-12-24 | Removed Chroma MCP integration - templates should include their own vector memory if needed |
| 2025-12-18 | Added Multi-Agent Systems section with System Manifest deployment reference |
| 2025-12-14 | Consolidated from AGENT_TEMPLATE_SPEC.md and trinity-compatible-agent.md |
| 2025-12-13 | Added shared folders |
| 2025-12-10 | Added custom metrics specification |

---

*This document is the single source of truth for Trinity-compatible agent development.*
