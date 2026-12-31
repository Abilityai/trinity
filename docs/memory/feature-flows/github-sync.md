# Feature: GitHub Sync (Phase 7)

## Overview

GitHub-native agents can synchronize with GitHub repositories in two modes:

### Which mode a new agent gets (trinity-enterprise#705)

`POST /api/agents` / MCP `create_agent` take `kind`: `agent` (default) or
`deployment`. An explicit `source_mode` always wins. Otherwise
`crud.py::_apply_agent_kind_default` decides before validation and branch
reservation:

| Case | Mode | Why |
|---|---|---|
| `kind=agent`, the creator's own token (tier `per_user`; `per_agent` accepted for future callers), a non-catalog repo whose owner is the token's GitHub login, and the #2107 probe says `ok` | **working branch** + auto-sync + freeze-on-failure | the repository is the agent |
| `kind=agent`, a catalog template | source, never probed | shared by definition |
| `kind=agent`, repo owner ≠ the token's login (or the login can't be read) | source, never probed | a pushable token is not ownership — a classic `repo` PAT or org-wide token can write an org's shared template (ent#162 class) |
| `kind=agent`, probe refused | source (pull-only) | a template someone else owns never receives an agent's branches; fork-to-own is the durable path |
| `kind=agent`, probe unverifiable | source | fail safe |
| `kind=agent`, no token | source | nothing pushes anonymously (ent#123) |
| `kind=agent`, only the platform-wide token (tier `global`) | source, never probed | being able to push is not owning the repo — the admin's token can write shared template repos (ent#162 class) |
| `kind=agent`, a repo the registered repo-token provider covers (tier `app`, trinity-enterprise#1279), installation grants `contents: write`, no other agent bound to the repo, not a catalog template, probe `ok` | **working branch**, container in broker mode | `GET /user` answers 403 for an installation token, and the owner always equals the installation account, so what the installation grants and whether the repo is shared decide |
| `kind=agent`, tier `app`, installation read-only / repo shared / catalog / probe refused | source | named reason; another agent's name is never shown |
| explicit `source_mode=false`, tier `app`, catalog or shared repo | 400 `GITHUB_APP_SHARED_REPO` | the provider needs no credential from the creator |
| explicit `source_mode=false`, tier `app`, installation without `contents: write` | 400 `GITHUB_APP_NO_WRITE` | every push would fail |
| tier `app` working branch, another agent bound to the repo once the row is inserted | 409 `GITHUB_APP_SHARED_REPO` | two creates at once both pass the first check |
| ephemeral ghost | source | its workspace is throwaway (ent#69) |
| `kind=deployment` | source | a deployment of a codebase |
| fork-to-own | fork's own trio | it owns its fork |

Create-time GitHub reads (template, access and ref checks, push probe, avatar,
copy snapshot) use `crud._create_time_token`: the PAT ladder, with the provider
between the per-user and the platform tier. A covered repo whose token cannot
be produced fails the create with 503 `GITHUB_APP_TOKEN_UNAVAILABLE` and never
falls back to the platform PAT. An app installed on "All repositories" fails it
with 400 `GITHUB_APP_ALL_REPOSITORIES`. A provider that does not report the
selection is not used for the create, which gets the PAT ladder's answer. Requirements: `requirements/github.md` §11.22.

The decision is logged (`[ent#705] git mode for …`) and returned as
`git_mode` on the create response only, never on the `/ws` broadcast (#918).
Cornelius is pinned `kind=deployment`: it is built from a shared public upstream.

**Where `kind` is chosen (trinity-enterprise#704):**

- **Create modal:** `CreateAgentModal.vue` shows `AgentKindPicker.vue` only
  for a custom repo with the *clone* intent — the one path where "an agent"
  can produce a working branch. A GitHub template from the list is a catalog
  entry, which `_apply_agent_kind_default` always makes pull-only, so it is
  not asked. The answer rides the payload as `kind`; otherwise nothing is sent.
- **After create:** `ImportValidationStep.vue` renders `GitModeNotice.vue` from
  the response's `git_mode`. It warns when an agent fell back to pull-only.
- **Git panel:** `GitPanel.vue` renders `GitBindingBadge.vue` (`Agent · own
  branch` / `Agent · own repo` / `Pull-only`) from `db_config.pushes` and
  `db_config.source_mode` on `GET /api/agents/{name}/git/status`.
- **Both key on `pushes`, never on `source_mode` alone:** fork-to-own is
  source-mode on its own fork AND auto-pushes there. `git_mode.pushes` is the
  `_git_auto_sync_baked` predicate the container env is baked from;
  `db_config.pushes` is `not source_mode or auto_sync_enabled` (a source-mode
  row with auto-sync on is the fork-to-own population; a working branch pushes
  even while its auto-sync is paused).
- **System manifest:** a per-agent `kind:` key (`system_service.parse_manifest`)
  is passed to create by `deploy_manifest`, and `export_manifest` writes
  `kind: deployment` for a pull-only git member so it round-trips.

### Source Mode
**Unidirectional pull-only sync**: Agent tracks a source branch (default: `main`) and can pull updates on demand. Changes made in the agent are local only and not pushed back. This is ideal for agents developed locally and deployed to Trinity. **Public** templates need no GitHub PAT at all — see [Tokenless (Anonymous) Clone of Public Templates](#tokenless-anonymous-clone-of-public-templates-ent123) (ent#123).

### Working Branch Mode
**Bidirectional sync**: Agent gets a unique working branch (`trinity/{agent-name}/{instance-id}`) and can push changes back to GitHub. This is the original Phase 7 implementation, now available as an opt-in feature.

## User Stories

**Source Mode**: As a developer, I want to develop agents locally, push to GitHub, and have Trinity pull updates so I can iterate quickly without merge conflicts.

**Working Branch Mode**: As a team using Trinity-native development, I want agent changes synced to a working branch so I can review them via pull requests.

---

## Entry Points

| Type | Location | Description |
|------|----------|-------------|
| **UI** | Agent Detail header | Pull/Push buttons (blue Pull with commits behind count, orange Push with local changes count) |
| **UI** | Git tab in agent detail | Git log/history view |
| **API** | `POST /api/agents/{name}/git/pull` | Pull latest from source branch |
| **API** | `POST /api/agents/{name}/git/sync` | Push changes to GitHub (working branch mode) |
| **API** | `GET /api/agents/{name}/git/status` | Get git repository status |
| **API** | `GET /api/agents/{name}/git/config` | Get stored git config |
| **API** | `POST /api/agents/{name}/git/reset-to-main-preserve-state` | Adopt `origin/main`, preserve persistent-state allowlist (S3, #384) |

---

## Source Mode (Default)

### Configuration

When creating an agent from a GitHub template:

```python
# AgentConfig defaults (src/backend/models.py)
source_branch: Optional[str] = "main"    # Branch to pull from
source_mode: Optional[bool] = True       # True = source mode (pull only)
```

#### Branch Selection (GIT-002)

**URL Syntax** (recommended): Specify branch directly in template URL:
```python
# Via MCP tool or API
create_agent(name="my-agent", template="github:owner/repo@develop")

# Via system manifest
agents:
  my-agent:
    template: "github:owner/repo@feature-branch"
```

**Explicit Parameter**: Pass `source_branch` separately:
```python
create_agent(name="my-agent", template="github:owner/repo", source_branch="develop")
```

**Precedence**: URL syntax (`@branch`) takes precedence if both are provided:
```python
# Uses "develop" branch (URL wins)
create_agent(name="my-agent", template="github:owner/repo@develop", source_branch="main")
```

#### GIT-002 Implementation Details

**Data Flow**: MCP Tool -> Backend CRUD -> Template Service -> startup.sh

| Step | File | Line | Description |
|------|------|------|-------------|
| 1. MCP Parameter | `src/mcp-server/src/types.ts` | 29 | `source_branch?: string` in AgentConfig interface |
| 2. Zod Schema | `src/mcp-server/src/tools/agents.ts` | 201-207 | `source_branch` parameter with description |
| 3. URL Parsing | `src/backend/services/agent_service/crud.py` | 102-113 | Parse `@branch` from template URL, validate alphanumeric + `-_/` |
| 4. Template Lookup | `src/backend/services/agent_service/crud.py` | 115-117 | Reconstruct URL without branch for template lookup |
| 5. Env Var Set | `src/backend/services/agent_service/crud.py` | 328 | `GIT_SOURCE_BRANCH` set from `config.source_branch` |
| 6. Template Clone | — | — | `clone_github_repo()` was **deleted** by ent#615: it built `https://oauth2:<pat>@github.com/…` and passed it as **argv** to `subprocess.run` on the backend host, and it had no production callers. Branch selection reaches the container as `GIT_SOURCE_BRANCH` (step 7). |
| 7. Container Clone | `docker/base-image/startup.sh` | 38-45 | Uses `GIT_SOURCE_BRANCH` in `git clone -b` command |
| 8. Branch Checkout | `docker/base-image/startup.sh` | 57-67 | Source mode checks out and tracks the specified branch |

**Branch Validation** (`crud.py:109`):
```python
# Only alphanumeric, hyphen, underscore, and slash allowed
if url_branch.replace("-", "").replace("_", "").replace("/", "").isalnum():
```

**Clone Command** (`startup.sh:42`):
```bash
CLONE_CMD="git clone -b ${CLONE_BRANCH} ${CLONE_URL} /home/developer"
```

#### Testing Checklist (GIT-002)

| Test Case | Expected Result |
|-----------|-----------------|
| URL syntax: `github:owner/repo@feature-branch` | Agent cloned from `feature-branch` |
| Explicit param: `source_branch: "develop"` | Agent cloned from `develop` |
| Container restart | Branch persists via `GIT_SOURCE_BRANCH` env var |
| Pull operation | Pulls from configured branch, not `main` |
| Invalid branch name | Graceful error: "Could not checkout branch-name" |
| Repo name with `@`: `github:owner/my@repo@branch` | Uses `rsplit("@", 1)` - last `@` is branch separator |
| Both URL and param | URL syntax wins (precedence rule) |

### Environment Variables

```bash
GITHUB_REPO=Owner/repo
GITHUB_PAT=ghp_xxx             # Omitted entirely for tokenless agents (ent#123)
GH_TOKEN=ghp_xxx               # #1574 mirror of GITHUB_PAT (gh CLI / REST) — same gating
GITHUB_TOKEN=ghp_xxx           # #1574 mirror — same gating
GIT_SYNC_ENABLED=true
GIT_SOURCE_MODE=true           # Enables source mode
GIT_SOURCE_BRANCH=main         # Branch to track (default: main)
```

> **ent#123**: `GITHUB_PAT`/`GH_TOKEN`/`GITHUB_TOKEN` are baked only when a PAT
> resolved at creation. A source-mode agent created from a **public** template
> with no PAT at any tier gets repo + sync flags only and clones anonymously —
> see [Tokenless (Anonymous) Clone of Public Templates](#tokenless-anonymous-clone-of-public-templates-ent123).

### Startup Behavior (`docker/base-image/startup.sh`)

The clone gate is `[ -n "${GITHUB_REPO}" ]` only (ent#123 — previously the
block also required a PAT). `CLONE_URL` has **one** form and it is
credential-less (ent#615 — see [Credential-free remotes](#credential-free-remotes-ent615)
below; the PAT-bearing branch is gone, and the credential arrives per
operation from the `trinity` git credential helper), and
`GIT_TERMINAL_PROMPT=0` is exported so any auth challenge fails fast instead
of hanging on a prompt. After clone/restart, `retemplate_origin()` rewrites
the remote — **conditionally**, never stripping userinfo it has not already
replaced — and `configure_push_remote()` sets or clears the tokenless push
blackhole (see the ent#123 section below).

```bash
# SOURCE MODE (lines 41-54): Track the source branch directly (unidirectional pull only)
if [ "${GIT_SOURCE_MODE}" = "true" ]; then
    SOURCE_BRANCH="${GIT_SOURCE_BRANCH:-main}"
    echo "Source mode enabled - tracking branch: ${SOURCE_BRANCH}"

    # Checkout the source branch
    git checkout "${SOURCE_BRANCH}" 2>&1 || git checkout -b "${SOURCE_BRANCH}" "origin/${SOURCE_BRANCH}"

    # Set up tracking for pull operations
    git branch --set-upstream-to="origin/${SOURCE_BRANCH}" "${SOURCE_BRANCH}"

    echo "Source mode ready - pull updates with 'git pull'"

# LEGACY WORKING BRANCH MODE (lines 55-71): Create unique working branch
elif [ -n "${GIT_WORKING_BRANCH}" ]; then
    # Check if branch exists on remote
    if git ls-remote --heads origin "${GIT_WORKING_BRANCH}" | grep -q "${GIT_WORKING_BRANCH}"; then
        git checkout "${GIT_WORKING_BRANCH}"
    else
        git checkout -b "${GIT_WORKING_BRANCH}"
        git push -u origin "${GIT_WORKING_BRANCH}"
    fi
fi
```

### Sequence Diagram: Pull from GitHub

```mermaid
sequenceDiagram
    participant User
    participant UI
    participant Backend
    participant Container

    User->>UI: Click "Pull" button
    UI->>Backend: POST /api/agents/{name}/git/pull
    Backend->>Container: POST /api/git/pull
    Container->>Container: git fetch origin
    Container->>Container: _get_pull_branch() → "main" for trinity/* branches
    Container->>Container: git pull --rebase origin {pull_branch}
    Container->>Backend: Return result
    Backend->>UI: Show notification
```

### Workflow

```
+-----------+      push       +--------------+      pull       +-------------+
|   Local   |  ----------->   |    GitHub    |   <-----------  |   Trinity   |
|   Dev     |                 |    (main)    |                 |   Agent     |
+-----------+                 +--------------+                 +-------------+
```

1. Develop agent locally
2. Push to GitHub (main branch)
3. Create agent in Trinity from `github:Owner/repo`
4. Agent clones and stays on `main` branch
5. Click "Pull" button to fetch latest changes

### Content Folder Convention

Large generated files (videos, audio, images, exports) should go in `content/` which is automatically gitignored:

```bash
# Created by startup.sh (lines 279-285)
mkdir -p /home/developer/content/{videos,audio,images,exports}

# Ensure content/ is in .gitignore (prevents large files from bloating Git repos)
grep -q "^content/$" /home/developer/.gitignore || echo "content/" >> /home/developer/.gitignore
```

---

## Working Branch Mode (Legacy)

### Configuration

To use working branch mode, explicitly disable source mode:

```python
AgentConfig(
    github_repo="Owner/repo",
    source_mode=False,  # Disable source mode
    # working_branch auto-generated: trinity/{agent-name}/{instance-id}
)
```

### Environment Variables

```bash
GITHUB_REPO=Owner/repo
GITHUB_PAT=ghp_xxx             # REQUIRED — a tokenless working-branch create is rejected 400 (ent#123)
GIT_SYNC_ENABLED=true
GIT_WORKING_BRANCH=trinity/my-agent/a1b2c3d4  # Auto-generated
```

Working-branch mode pushes a new branch at container boot, which is impossible
anonymously — a create with no resolvable PAT and `source_mode` falsy fails at
`crud.py::_gate_tokenless_request` with 400 "Bidirectional git sync requires
write credentials…" (ent#123).

### Startup Behavior

```bash
# Working branch mode: create unique branch
if [ -n "${GIT_WORKING_BRANCH}" ]; then
    git checkout -b "${GIT_WORKING_BRANCH}"
    git push -u origin "${GIT_WORKING_BRANCH}"
fi
```

### Sequence Diagram: Sync to GitHub

```mermaid
sequenceDiagram
    participant User
    participant UI
    participant Backend
    participant Container

    User->>UI: Click "Sync" button
    UI->>Backend: POST /api/agents/{name}/git/sync
    Backend->>Container: docker exec — rebuild .gitignore: [defaults][user rules][protected floor] (#462, #2529)
    Backend->>Container: docker exec — git rm --cached newly-ignored tracked files + report probes (#2529)
    Backend->>Backend: parse GitignoreSweep (removed / unignored / shadowed)
    Backend->>Backend: file gitignore_untracked operator-queue entry if anything was removed OR newly un-ignored
    Backend->>Container: POST /api/git/sync (commit message names the removals)
    Container->>Container: git add -A
    Container->>Container: git commit -m "Trinity sync: {timestamp}"
    Container->>Container: git push --force-with-lease={branch}:{expected-sha}
    Container->>Backend: Return commit SHA (or 409 on stale lease)
    Backend->>UI: Response + removed_paths / unignored_paths / shadowed_negations
    Backend->>UI: Show notification (or branch_ownership_collision modal)
```

### Per-Push Gitignore Migration (#462, #2529)

Before forwarding to the agent's `/api/git/sync`, the platform calls
`_migrate_workspace_gitignore(agent_name)` in `services/git_service.py`.
This runs two `docker exec` steps inside the agent container:

1. **Rebuild the file around two managed regions** (#2529):
   `_build_gitignore_merge_command` strips every managed line *wherever* it
   appears and rewrites `/home/developer/.gitignore` as

   ```
   # >>> Trinity default ignore rules — managed; your own rules go BELOW and win (#2529) >>>
      <canonical patterns, minus the protected ones>
   # <<< Trinity default ignore rules <<<
      <the agent's own rules, in their ORIGINAL order>
   # >>> Trinity protected rules — managed; NOT overridable (...) >>>
      <credentials + `.trinity/*` and its 8 derived `!` re-includes>
   # <<< Trinity protected rules <<<
   ```

   It used to *append*, and git is last-match-wins — so the canonical block
   landed BELOW every `!negation` the agent had written and silently reversed
   it, after which step 2 untracked the files those negations were protecting.
   That is #2529, twice confirmed in the field.

   **Why two regions and not one hoisted block.** Hoisting a single block would
   reverse the platform's *own* negations instead: a user's currently-INERT
   `!.env` (inert because the old merge appended `.env` below it) would go live
   fleet-wide in one Push and the unattended 15-minute `git add -A` would commit
   the credential to the user's repo; and a user `*.sh` would beat
   `!.trinity/setup.sh`, reintroducing trinity-enterprise#76 / #1704 *quietly*
   (the rm-cached pathspec still exempts the path, so nothing is untracked — the
   hook is simply never staged again). `_GITIGNORE_PROTECTED` is a filter over
   `_GITIGNORE_PATTERNS`, not a second list, so the floor cannot drift from it.

   **Idempotent by content**: a second run computes byte-identical output and
   `cmp` then leaves the file — and its mtime — untouched, so the auto-sync loop
   has nothing to re-commit.

2. **Untrack newly-ignored files**: `_build_rm_cached_ignored_command`
   runs `git ls-files -ci --exclude-standard | xargs -0 git rm --cached`
   so files that were force-tracked before a pattern was added (e.g.
   `.cache/foo` from an old agent) are removed from the index. Working-tree
   files are left on disk; only the index changes. A file with Git's skip-worktree
   flag goes too (`--sparse`) on an image with the untracked-file guard; without
   the guard only Codex's login files do, because there the flag is what keeps the
   live file. File names are read literally (`--literal-pathspecs`). The Push
   reports the files that left the index, and logs a line when one did not. Because the canonical block
   now sits ABOVE the agent's rules, `git ls-files -ci` no longer lists a path
   an **effective** negation covers — git itself enforces "untrack only when no
   agent-authored negation covers it", with no allowlist and no second exemption
   mechanism beside #2070's.

**Reporting (#2529).** Both `docker exec`s carry per-line-tagged probes (a
per-line tag, not begin/end markers: `container_exec_run` does not pass
`demux=True`, so stdout and stderr arrive as one blob and a region parser would
swallow a stray `grep: ...` line as a path). `_parse_gitignore_sweep` turns them
into a `GitignoreSweep`:

| Field | Meaning |
|---|---|
| `removed_paths` | tracked → untracked by this Push |
| `unignored_paths` | newly un-ignored and still untracked — an inverted user duplicate the same Push's `git add -A` is about to commit. Advisory: it is `after − before` across two execs against a LIVE container, so a file the agent's own session creates in that window lands here too |
| `shadowed_negations` | `"!rule -> deciding managed pattern"`. The verdict comes from `git check-ignore -v` — never a reimplemented matcher — and from the deciding PATTERN TEXT, never the exit code, which is 0 even when the deciding rule is itself a negation |

The sweep reaches five surfaces: the API response, the `git_sync` MCP result,
the UI toast, the commit message, and a `gitignore_untracked` **operator-queue**
entry. All five gate on `GitignoreSweep.changed_tracking` — `removed` **or**
`unignored`, never `removed` alone: the rebuild changes what is in the repo in
both directions, and the addition is the worse half (a removal is recoverable
from the working tree; a newly un-ignored path is already in the remote's
history and may need a credential rotated). `shadowed` is not in the gate — it
is standing advice about the file, not a change this Push made. The entry is
filed through the #1677 **budget** (`platform_alerts.observe`, kind
`gitignore_untracked`), unlike its unbudgeted `git_bloat`/`sync_failing` siblings, because those fire
on the 60-second platform poller's cadence while this one fires from
`sync_to_github`, which the `git_sync` MCP tool lets an agent drive on itself.
Each Push's entry carries its own `push_id` (a material key): a repeat of the
same change set collapses onto a pending row, and after a person ends the row
the next untracking Push, the same set included, files a new row at once.
The last surface is the point: both field incidents were unattended
15-minute cycles and surfaced two months late, and every other surface is read
only by whoever ran the Push. The commit-message half is explicitly
**best-effort** — `git rm --cached` only *stages*, and the backend's
`docker exec` runs outside the agent server's `_REPO_LOCK`, so if the auto-sync
loop commits first the deletions ride in someone else's commit. That is exactly
what `47efd80` was.

**Known residual, reported rather than fixed.** 23 of the canonical patterns are
dir-form (`content/`, `node_modules/`, `.claude/projects/`, …). Git does not
descend into an excluded directory, so a negation beneath one is inert at *any*
position — the trap #2070 fixed for `.trinity/` by going contents-only.
Contents-form conversion was costed and rejected (it would force git to stat
`node_modules/`-sized trees on every `status`/`add`, which is the whole reason
dir-form exists), so the case is surfaced via `shadowed_negations` and
documented in the agent guide instead.

The migration is **best effort** — failures are caught, logged at WARNING,
and Push proceeds against whatever `.gitignore` already exists. Rationale:
a transient docker exec glitch must not break an operator's Push. Every failure
path returns the empty sweep, so the reporting can never break a Push either.

This is the **REMEDIATE** half (merge + untrack). As of #2069 the same
canonical merge (merge-only, PREVENT — never the untrack sweep) also runs at
**agent creation** for the `GIT_SYNC_AUTO` set, so a fresh `github:` agent no
longer auto-commits `.trinity/`/`.env`/`.mcp.json` before its first Push — see
[git-sync-health.md](git-sync-health.md) § *Creation-time canonical `.gitignore`
seed*. Push migration remains the backstop and its behaviour is unchanged.

This means existing agents pick up new exclusion patterns automatically on
their next Push, with no re-init or container rebuild required. The same
shared `_detect_git_dir` helper used by `initialize_git_in_container`
guarantees the migration targets the same path as init (`/home/developer`,
or `/home/developer/workspace` for legacy pre-2026-02 agents). Since #2075
that path comes from git itself (`rev-parse --show-toplevel`), not from a
`workspace/`-content heuristic — the heuristic made this migration's
`[ -d <dir>/.git ]` guard test the wrong directory on agents with a populated
non-git `workspace/`, so the whole #462 migration silently no-op'd for them.
**Operator note**: on such an agent the next Push finally appends the
fleet-wide patterns and `git rm --cached`s files that now match a rule —
working-tree files are untouched and history is **not** rewritten, so anything
already pushed stays in history (credential rotation is separate work).

---

## Hooks During Platform Syncs (trinity-enterprise#1770)

No git hook runs when the platform runs git in the agent: not the repository's
`.git/hooks`, not a `core.hooksPath` folder, not husky's `.husky/_` or the
pre-commit framework's hook. Each platform git command that can run a hook
carries `core.hooksPath=/dev/null` as a command-line option (`-c`) or as
`GIT_CONFIG_PARAMETERS` in the exec's own environment, which outranks every
config file (an included one too) and the environment the command inherits.
Commands that touch no ref and no index (`rev-parse`, `ls-files`,
`remote get-url`, ...) run no hook and do not carry it.

| Where | Git it runs | How the setting rides |
|-------|-------------|-----------------------|
| Agent server, `utils/registered_run.py::run_registered` | auto-sync cycle, scheduled pull, git status, maintenance, the `clean` pull, every git child it spawns | `GIT_NO_HOOKS` spliced into the child's argv |
| Agent server, `routers/git.py` | `sync_to_github`, `pull_from_github`, `_git` (reset-to-main) | `*GIT_NO_HOOKS` on each `subprocess.run` argv |
| `startup.sh` GitHub block | clone, fetch, checkout, push at container start | a `git` shell function with `-c`, unset after the block |
| Backend `git_service/provisioning.py` | enabling GitHub sync: init, first commit, push, working branch | `environment=gitignore.GIT_NO_HOOKS_ENV` on the execs |
| Backend `git_service/remotes.py` | the bind-to-your-repository push | `-c` (the exec's `GIT_CONFIG_*` already carry the credential) |
| Backend sweeps (`gitignore.py`, `gitignore_clone.py`, `personal_files.py`), `skill_service.py`, `script_playbook_service.py` | `git rm --cached`, `git update-index` (the freeze of people's files), `git status` | `-c` |
| Backend `gitignore.CONTAINER_ONLY_SETTINGS_GUARD`, `git_credential_helper` scrub script | `git reset`/`git rm` of `.claude/settings.json`; the scrub's `git` wrapper | `-c` |

Git the agent runs in a turn, and git an owner runs in the terminal, is
unchanged: the agent server's own environment does not carry the setting, and
`startup.sh` removes its `git` function before it starts the agent server.

Tests: `tests/unit/test_ent1770_platform_git_no_hooks.py` (agent server and
`startup.sh`, real repositories), `tests/unit/test_ent1770_backend_git_no_hooks.py`
(the backend's in-container git, run for real on a local repository), and
`tests/unit/test_ent1770_git_no_hooks_guard.py` (reads the base image's Python
and shell scripts and the backend; fails when a git call that can run a hook
lacks the option).

---

## Tokenless (Anonymous) Clone of Public Templates (ent#123)

A `github:owner/repo` create no longer hard-fails when NO GitHub PAT resolves
at any tier (per-agent → owner's per-user → global). A **public** template in
**source mode** (pull-only) is cloned anonymously; the resulting agent is
read-only toward GitHub by construction. Requirements:
`docs/memory/requirements/github.md` §11.11. Tests:
`tests/unit/test_ent123_tokenless_clone.py` (50 cases). Ships with a
**base-image rebuild** (startup.sh changed).

### Creation gate — `crud.py::_gate_tokenless_request`

- `resolve_github_pat` returns `("", "none")` when no tier has a token; the
  helper normalizes the empty string to `None` so every downstream consumer
  can rely on truthiness.
- Tokenless + falsy `source_mode` (explicit `False` **or** `None` — it's
  `Optional[bool]`) → **400** "Bidirectional git sync requires write
  credentials — add your GitHub token in Settings (or ask an admin to
  configure the platform token), or create the agent in source mode
  (pull-only)."
- Fork-to-own passes through (the user's own PAT becomes the write identity
  later, in `_apply_fork_to_own`).
- Both former hard-fail branches in `crud.py::_resolve_github_repo_and_pat`
  (predefined catalog entry AND dynamic `owner/repo`) now route through this
  helper — a tokenless source-mode create proceeds with `github_pat=None`.
- The public-vs-private decision is deliberately NOT made here (the helper is
  sync); it happens in `_validate_github_access` via the anonymous probe.

### Repo-path charset guard — `crud.py::_parse_github_ref`

`_GITHUB_REPO_PATH_RE` (`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`) → 400 on any
other charset. The repo path is interpolated into startup.sh's eval-built
clone command; the PAT-ful REST validation used to reject garbage
incidentally, but the tokenless path fail-opens past REST, so the barrier is
now explicit. GitHub's own charset is a subset of the pattern.

### Anonymous reachability probe — `crud.py::_validate_github_access` → `git_service.probe_anonymous_repo_access`

When no PAT resolved, the pre-create validation (#218) swaps the REST probe
for a credential-less `git ls-remote <url> HEAD` (`GIT_TERMINAL_PROMPT=0`) —
the **same transport** the container's anonymous clone uses (success here ≈
the clone will succeed), and immune to the anonymous REST 60/hr cap that makes
`GitHubService.check_repo_exists` raise on 403. Stderr classified against
`git_service._ANON_PROBE_DEFINITIVE_PATTERNS` ("could not read username",
"repository not found", …).

| Probe outcome | Meaning | Create result |
|---------------|---------|---------------|
| `ok` | Remote answered; public and reachable | Proceed; the source ref (a branch or a tag, trinity#4165) is then verified anonymously via `check_remote_branch_exists` — missing → 400 "Branch or tag '…' not found in public repository '…'" |
| `unavailable` | Remote answered with auth-challenge / not-found (anonymous GitHub deliberately cannot distinguish private from nonexistent) | 400 combined message: "was not found or is private. If it is private, add your GitHub token…" |
| `transient` | GitHub itself unreachable (timeout / DNS / no git binary) | **502 — FAIL-CLOSED.** The clone would fail too, and with monitoring default-off (#1121) a fail-open would produce a silently empty agent |

The PAT-ful validation path is otherwise unchanged (REST probe;
`GitHubError` → 502; other transient errors logged, non-blocking).

### Push-access probe — `crud.py::_validate_push_access` → `git_service.probe_push_access` (#2107)

READ access is not enough for an agent that will auto-push (`will_push` = the
`_git_auto_sync_baked` predicate: working-branch mode, or fork-to-own, with a
PAT). Neither earlier check can see a read-only token: `ls-remote` talks to
upload-pack, and the REST `permissions.push` field reports the **user's role on
the repo**, not what a fine-grained token was granted — a Contents: read-only
PAT passed both and then failed every 15-minute sync for its agent's whole life
(64 in the reported case, `remote: Write access to repository not granted.`).
The probe asks receive-pack, where GitHub enforces write: `git push --dry-run
--porcelain <url> HEAD:refs/heads/__trinity_write_probe` from an empty scratch
repo on the backend host, the PAT carried by `git_auth_env` (an
`http.extraHeader` in the child's env, never argv). `--dry-run` negotiates auth
and permissions and creates nothing.

| Probe outcome | Create result |
|---------------|---------------|
| `ok` | Proceed |
| `denied` (stderr matches `git_service.is_push_denied`) | **400**, naming GitHub's own reason and the fix (fine-grained: Contents: Read and write; classic: `repo`; or source mode) — before any branch is reserved or container created |
| `transient` (timeout, 5xx, unreachable, unrecognised) | Logged, non-blocking (the PAT path's policy — it says nothing about the token) |

Source-mode (pull-only) agents are not probed: they never push.

### Env baking — `crud.py::_apply_github_env`

Gate is **repo-only**: a tokenless agent gets `GITHUB_REPO`,
`GIT_SYNC_ENABLED=true`, and `GIT_SOURCE_MODE`/`GIT_SOURCE_BRANCH` — but NO
`GITHUB_PAT`/`GH_TOKEN`/`GITHUB_TOKEN`. `GIT_SYNC_AUTO` additionally requires
a PAT (belt — tokenless is provably source-mode+non-fork today, but auto-push
must never engage without credentials if that restriction is ever relaxed).
The post-create `db.set_git_auto_sync_enabled` opt-in in
`crud.py::_materialize_agent_files` carries the same PAT requirement (new
`github_pat_for_agent` param threaded from the orchestrator).

### Container-rebuild env — `lifecycle.py::_apply_git_env_from_db` (#1559, ent#109)

Gate flipped from `if pat and repo:` to `if repo:` — a tokenless agent rebuilt
after container loss still gets `GITHUB_REPO` + `GIT_SYNC_ENABLED`
(previously the clone was never attempted → silently empty agent with green
health, the #843/#1439 class). The PAT is injected only when present;
source-mode rows also re-derive `GIT_SOURCE_MODE`/`GIT_SOURCE_BRANCH` so a
volume-loss rebuild re-clones the right branch.

**ent#109 — one owner, two rebuild paths.** That block used to live *only* in
`_apply_persisted_auth_env` (`recreate_missing_container`, the
rebuild-from-nothing path). The other rebuild path,
`recreate_container_with_updated_config`, seeds `env_vars` from the **old
container** and re-derived only `GITHUB_PAT` — so it replayed whatever
`GITHUB_REPO` / `GIT_SYNC_*` that container happened to be carrying. Its one
production caller is `start_agent_internal`, fired by nine config-drift
predicates **and by base-image drift at cold start**, so a base-image rebuild
arms the replay for the whole fleet. `_apply_git_env_from_db` is now the sole
writer for both, over the `_GIT_ENV_KEYS` set (`GITHUB_REPO`, `GITHUB_PAT`,
`GIT_SYNC_ENABLED`, `GIT_SOURCE_MODE`, `GIT_SOURCE_BRANCH`, `GIT_SYNC_AUTO`,
`TRINITY_GIT_BASE_URL`).

| Property | Behaviour |
|---|---|
| **PAT gate** | A **required keyword parameter**, never a shared default. `recreate_missing_container` passes `pat_gate="effective"` (2-tier per-agent → global — there is no old container to inherit a token from). The config-drift recreate passes `pat_gate="per_agent_only"`, which preserves #211 verbatim: resolve only when the container **already carries** a token or a **per-agent** PAT row exists. Sharing one gate would bake the global platform PAT into every tokenless container; `configure_push_remote` then clears the push blackhole (below) and a private KB can reach the shared public upstream — the ent#162 class. A static guard in `tests/unit/test_ent109_git_env_seam.py` fails CI if either call site flips. |
| **Correct, never introduce** | Config-drift path only. The block is repo-gated (ent#123) while the PAT is per-agent-gated (#211), and those two disagree for one real row shape: an agent bound post-creation via `POST /{agent}/git/initialize` on the **global** platform PAT. That path writes an `agent_git_config` row and pushes, but never recreates the container, never bakes any git env, never persists a per-agent PAT row, and never writes the token into the workspace `.env` — so its only credential is the one embedded in `.git/config`'s origin URL, and startup.sh's #1264 `.env` fallback does not cover it. Handing startup.sh `GIT_SYNC_ENABLED=true` with **no** `GITHUB_PAT` is exactly what it reads as "deliberately tokenless": the restart branch rewrites origin to the credential-less `CLONE_URL` (destroying that token) and `configure_push_remote` blackholes the push remote — silently, fleet-wide, on the same base-image drift this helper exists to fix. So `per_agent_only` writes the block only when the old container already carried `GITHUB_REPO` **or** a PAT resolves; it corrects a stale repo, a flipped `source_mode` or a deleted row (every case the fix is about — a tokenless ent#123 agent carries `GITHUB_REPO` from creation, so the flagship is unaffected). `effective` is exempt: with no old container, *not* introducing the block is the #843/#1439 silently-empty-agent bug. |
| **Set-or-clear** | Every repo-derived var is cleared when it stops applying, because the config-drift path writes into a carried-forward dict. No `agent_git_config` row (reachable from the `routers/git.py` orphan cleanup and `_rollback_failed_creation`) ⇒ the whole set pops, including an orphaned `GITHUB_PAT` — the per-agent token is a column *on* that row, so no row means no per-agent credential and no repo to push to. A `source_mode` flip clears the mode/branch pair. While a repo **is** bound, `GITHUB_PAT` stays set-only. |
| **`GIT_SYNC_AUTO`** | `DB auto_sync_enabled` alone (#3010) — derive-only, **never written back** (the recreate runs through Start, `AuthorizedAgentByName`; the flag's writer is `OwnedAgentByName`). Only the agent loop's fallback: the loop reads the flag live each cycle. See [git-sync-health.md](git-sync-health.md). |
| **Not owned** | `GIT_WORKING_BRANCH` (only read by startup.sh's *clone* branch, which a recreate never reaches — the volume and its `.git` are carried forward; `GIT_SOURCE_MODE=true` outranks it there anyway) and `GIT_UPSTREAM_REPO` (no DB column — the `upstream` remote lives in `.git/config` on the pinned workspace volume and survives every recreate). |

### Container start — `docker/base-image/startup.sh`

- **Clone gate is `[ -n "${GITHUB_REPO}" ]` only** (was PAT-gated).
  `CLONE_URL`: one credential-less form for every agent (ent#615).
- `export GIT_TERMINAL_PROMPT=0` in the git block — an auth challenge (repo
  goes private later, PAT revoked) is a deterministic fail-fast "could not
  read Username" instead of a hang on a prompt.
- **`configure_push_remote()`** (new, called at both origin `set-url` sites —
  fresh clone and restart): tokenless → blackholes the push URL with a
  self-describing invalid URL
  (`no-write-credentials--this-agent-is-read-only--fork-to-own-or-add-a-github-token-to-push`)
  so ANY in-container `git push` (Claude turns, gh, skills) fails immediately
  with readable text instead of a cryptic anonymous-auth failure an LLM will
  retry-loop on; with a PAT it clears any leftover blackhole
  (`git config --unset remote.origin.pushurl`) so a token added later
  restores pushes. **ent#615 widened the gate** from `GITHUB_PAT` to "a
  credential resolves" — narrowly: the helper reads `.env`, baked env, and the
  ent#615 harvest file, which only ever exists for an agent whose own remote
  URL already carried a push credential. An ent#123 tokenless agent resolves
  nothing and stays blackholed, which is what this function is for.
- **Workspace `.env` PAT fallback** (top of file): when the baked env lacks
  `GITHUB_PAT`, it is read from `/home/developer/.env` — a per-agent PAT
  configured AFTER creation is live-injected there (#1264) while the baked env
  stays tokenless until the next recreate, and an ops-path raw restart re-runs
  startup.sh with the tokenless baked env. Baked env wins when both are set.
- **Restart-path `git remote set-url origin` is CONDITIONAL (ent#615)** — it
  still scrubs a stale embedded token on every restart, but only once
  something else can authenticate. Unconditional was safe while the
  replacement URL also carried a token; it no longer does, and one class of
  agent has its only credential inside that URL (`POST /{agent}/git/initialize`
  — see the `per_agent_only` row above, which describes exactly this row
  shape). For that agent an unconditional rewrite is not a scrub, it is
  destruction of its last credential — at container start, before any backend
  sweep could harvest it. When it declines, it says so:
  `TRINITY_GIT_CREDENTIAL_PRESERVED`.
- Clone-failure causes text gains "Repository is private and no GitHub token
  is configured".

### Push-path guards — `git_service.py`

`_agent_can_push(agent_name, container)` — the CHEAP tiers first
(`_agent_has_write_credentials`: the container's baked `GITHUB_PAT` env **OR**
`db.get_agent_github_pat`; the OR covers the #1264 live-injection window where
the PAT reaches the workspace `.env` before any recreate), then the credential
helper's own ladder, asked in the container **by exit code** and only for an
agent the cheap tiers call tokenless. **ent#615 is why the second tier
exists**: that predicate's stated premise — "never global, a global PAT never
reaches a tokenless container's remote" — became false when the helper started
resolving `.env` and the harvest file, neither of which the cheap tiers can
see, and answering `no_write_credentials` to an agent that CAN push is a lie.
**Fail-open** throughout: any error returns `True`, so the guard can only ever
produce a clearer message, never block a working push.

- `sync_to_github` returns a named failure **before contacting the agent**:
  `conflict_type: "no_write_credentials"`, `conflict_class: "AUTH_FAILURE"`,
  message `NO_WRITE_CREDENTIALS_MESSAGE` ("This agent has no write
  credentials — it tracks a public template read-only. Use 'Bind to your own
  repo' in this agent's Git tab to point it at a GitHub repository you own
  (keeping everything it has learned), or add a GitHub token."). **ent#109**
  retired the workaround this used to teach (create a new agent with
  fork-to-own and import your data), which discarded the agent's identity,
  its 180-day name reservation and its history — the retrofit now exists in
  place; see [agent-repo-binding.md](agent-repo-binding.md).
- `reset_to_main_preserve_state` refuses up front with
  `{"error": "no_write_credentials", "message": NO_WRITE_CREDENTIALS_MESSAGE}`
  (the recovery ends in a force-with-lease push); `routers/git.py` maps it
  into the 409 `X-Conflict-Type` set alongside
  `agent_busy`/`no_git_config`/`no_remote_main`.

### Error Handling (ent#123 paths)

| Error case | Where | HTTP | Signal |
|------------|-------|------|--------|
| Tokenless + working-branch mode | `crud.py::_gate_tokenless_request` | 400 | "Bidirectional git sync requires write credentials…" |
| Repo path charset garbage | `crud.py::_parse_github_ref` | 400 | "Invalid GitHub repository reference…" |
| Repo private or nonexistent (anonymous) | `crud.py::_validate_github_access` | 400 | Combined "not found or is private — add a GitHub token" |
| GitHub unreachable during tokenless create | `crud.py::_validate_github_access` | **502 (fail-closed)** | "GitHub is unreachable — could not verify anonymous access…" |
| Source branch missing (anonymous) | `crud.py::_validate_github_access` | 400 | "Branch '…' not found in public repository…" |
| Token can read but not push (auto-pushing agent) | `crud.py::_validate_push_access` (#2107) | 400 | "The GitHub token can read '…' but is not allowed to push to it (…)" |
| Push from a tokenless agent | `git_service.sync_to_github` | 409 | `X-Conflict-Type: no_write_credentials`, class `AUTH_FAILURE` |
| Reset-to-main on a tokenless agent | `git_service.reset_to_main_preserve_state` | 409 | `X-Conflict-Type: no_write_credentials` |

---

## Recovery: Reset-to-Main-Preserve-State (S3, #384)

### Purpose

A first-class recovery path for the **parallel-history deadlock** — when an
agent's `trinity/<agent>/<id>` working branch and `origin/main` share no
common ancestor (e.g., agent was initialised from a state older than a
subsequent rewrite of `main`). Neither "Pull First" nor "Force Push" fixes
this: pull re-applies the conflicting commit and fails identically; force
push overwrites remote with stale parallel history.

The correct recovery — and the only one safe for data — is: **adopt
`origin/main` as the new baseline, overlay instance-specific state, push
with `--force-with-lease`.** This operation exposes that as a first-class
endpoint so operators with UI-only access can recover without SSH-ing into
the container.

Paired with the [persistent-state allowlist](../architecture.md) from S4
(#383) — the allowlist names which paths survive the reset.

### API contract

```
POST /api/agents/{name}/git/reset-to-main-preserve-state
  Auth: OwnedAgentByName (owner or admin)
  Body: none

  200 -> {
    success: true,
    snapshot_dir: ".trinity/backup/2026-04-18T120000Z/",
    files_preserved: ["workspace/decisions.csv", ".trinity/config.yaml", ...],
    commit_sha: "abc1234...",
    working_branch: "trinity/my-agent/abcd1234"
  }
  409 (X-Conflict-Type: agent_busy)           -> agent currently executing a task
  409 (X-Conflict-Type: no_write_credentials) -> tokenless agent — recovery ends in a push (ent#123)
  409 (X-Conflict-Type: no_git_config)        -> .git missing or origin unset
  409 (X-Conflict-Type: no_remote_main)       -> origin has no `main` branch
  500 -> snapshot/reset/push failure (detail includes the failing step)
```

### Sequence Diagram

```mermaid
sequenceDiagram
    participant Op as Operator
    participant Backend
    participant AS as Agent-Server
    participant GH as GitHub

    Op->>Backend: POST .../git/reset-to-main-preserve-state
    Backend->>Backend: activity_service.get_current_activities(agent_name)
    alt agent is busy
        Backend-->>Op: 409 X-Conflict-Type: agent_busy
    else agent is idle
        Backend->>AS: POST /api/git/reset-to-main-preserve-state
        AS->>AS: _read_persistent_state()  (from S4)
        AS->>AS: build_snapshot(home_dir, patterns)
        AS->>AS: write .trinity/backup/<ts>/snapshot.tar + files.txt
        AS->>GH: git fetch origin main
        AS->>AS: git reset --hard origin/main
        AS->>AS: restore_from_tar(home_dir, tar, patterns)
        AS->>AS: git add -A && git commit -m "Adopt main baseline, preserve state"
        AS->>GH: git push --force-with-lease origin HEAD:<working_branch>
        AS-->>Backend: {snapshot_dir, files_preserved, commit_sha, working_branch}
        Backend-->>Op: 200 {success: true, ...}
    end
```

### Guardrails (in order)

1. **Backend: agent_busy** — `activity_service.get_current_activities()`
   returns a non-empty list (chat, schedule, tool-call, collaboration in
   progress). Returned before any HTTP call to the agent-server so the
   agent is never interrupted mid-task.
1b. **Backend: no_write_credentials** (ent#123) — the recovery ends in a
   force-with-lease push, so `git_service._agent_has_write_credentials` is
   checked next (also before any agent-server call); a tokenless agent gets
   the same honest `NO_WRITE_CREDENTIALS_MESSAGE` as Push.
2. **Agent-server: no_git_config** — `/home/developer/.git` missing or
   `git remote get-url origin` fails. Prevents destructive git ops on an
   agent that was never initialised for sync.
3. **Agent-server: no_remote_main** — `git rev-parse --verify origin/main`
   fails after fetch. Prevents resetting to a non-existent baseline.
4. **Always snapshot first** — the compose routine writes the backup tar
   to `.trinity/backup/<iso-ts>/snapshot.tar` *before* `git reset --hard`.
   Even if the push later fails, the operator can pull the tar via the
   Files panel and restore manually.
5. **`--force-with-lease`, never bare `--force`** — aligns with S7 (#382);
   prevents silent clobber of a peer Trinity instance that happens to share
   the working branch.

### Primitives Used

| Component | Purpose | File |
|-----------|---------|------|
| `build_snapshot(home_dir, paths)` | Pure function: walk home_dir, tar files matching allowlist globs | `docker/base-image/agent_server/routers/snapshot.py` |
| `restore_from_tar(home_dir, tar, paths)` | Pure function: extract tar, enforcing allowlist + path-traversal guards | `docker/base-image/agent_server/routers/snapshot.py` |
| `_read_persistent_state()` | S4 reader: load allowlist from `.trinity/persistent-state.yaml` with default fallback | `docker/base-image/agent_server/routers/files.py` |
| `reset_to_main_preserve_state_impl(home_dir, ...)` | Compose routine: snapshot → fetch → reset → overlay → commit → push | `docker/base-image/agent_server/routers/git.py` |
| Backend proxy | Adds `agent_busy` guardrail on top of agent-server response | `src/backend/services/git_service.py` |

### Code References

- Backend endpoint: `src/backend/routers/git.py` (bottom of file)
- Backend service: `src/backend/services/git_service.py::reset_to_main_preserve_state`
- Agent-server endpoint: `docker/base-image/agent_server/routers/git.py` (bottom)
- Agent-server primitives: `docker/base-image/agent_server/routers/snapshot.py`
- Unit tests (mirror pattern):
  - `tests/unit/test_reset_preserve_state_allowlist.py` (snapshot/restore)
  - `tests/unit/test_reset_preserve_state_guardrails.py` (compose + backend proxy)
- Pure-git regression: `tests/git_sync/s3_reset_preserve.sh`
- Integration (opt-in): `tests/test_reset_preserve_state_integration.py`

### Non-goals (owned by other PRs)

- **UI** — the "third modal button" wiring on `GitConflictModal.vue` belongs to S2 (#385 / PR #395).
- **Auto-sync cadence** — S1 (#389).
- **Branch-ownership enforcement** — S7 (#382).
- **`PROTECTED_PATHS` / `EDIT_PROTECTED_PATHS` wiring to the allowlist** — explicitly out of S4/S3 scope.

---

## Data Layer

### Database Model: AgentGitConfig

```python
# src/backend/db_models.py:158-171
class AgentGitConfig(BaseModel):
    """Git configuration for an agent (GitHub-native agents)."""
    id: str
    agent_name: str
    github_repo: str           # e.g., "Owner/repo"
    working_branch: str        # "main" (source mode) or "trinity/{agent}/{id}" (legacy)
    instance_id: str           # 8-char unique identifier
    source_branch: str = "main"  # Branch to pull from (default: main)
    source_mode: bool = False    # If True, track source_branch directly (no working branch)
    created_at: datetime
    last_sync_at: Optional[datetime] = None
    last_commit_sha: Optional[str] = None
    sync_enabled: bool = True
    sync_paths: Optional[str] = None  # JSON array of paths to sync
```

```python
# src/backend/db_models.py:174-182
class GitSyncResult(BaseModel):
    """Result of a git sync operation."""
    success: bool
    commit_sha: Optional[str] = None
    message: str
    files_changed: int = 0
    branch: Optional[str] = None
    sync_time: Optional[datetime] = None
    conflict_type: Optional[str] = None  # "push_rejected", "merge_conflict", etc.
```

### Database Table

```sql
-- src/backend/database.py:418-432
CREATE TABLE IF NOT EXISTS agent_git_config (
    id TEXT PRIMARY KEY,
    agent_name TEXT UNIQUE NOT NULL,
    github_repo TEXT NOT NULL,
    working_branch TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    source_branch TEXT DEFAULT 'main',
    source_mode INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    last_sync_at TEXT,
    last_commit_sha TEXT,
    sync_enabled INTEGER DEFAULT 1,
    sync_paths TEXT,
    FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
);

-- Indexes (src/backend/database.py:620-621)
CREATE INDEX IF NOT EXISTS idx_git_config_agent ON agent_git_config(agent_name);
CREATE INDEX IF NOT EXISTS idx_git_config_repo ON agent_git_config(github_repo);
```

---

## Backend Layer

### Access Control Dependencies

Git endpoints use FastAPI dependencies for access control (defined in `src/backend/dependencies.py:228-295`):

| Dependency | Path Parameter | Access Level | Used By |
|------------|----------------|--------------|---------|
| `AuthorizedAgentByName` | `{agent_name}` | Read access | `get_git_status`, `get_git_log`, `get_git_config`, `pull_from_github` |
| `OwnedAgentByName` | `{agent_name}` | Owner access | `sync_to_github`, `initialize_github_sync` |

> **Updated (2026-01-30)**: `pull_from_github` changed from `OwnedAgentByName` to `AuthorizedAgentByName` - shared users can now pull from GitHub.

**Pattern:**
```python
# src/backend/routers/git.py:43-47
@router.get("/{agent_name}/git/status")
async def get_git_status(
    agent_name: AuthorizedAgentByName,  # Validates user can access agent
    request: Request
):
```

The dependency automatically:
1. Extracts `agent_name` from the path
2. Gets current user from JWT/MCP key
3. Checks access via `db.can_user_access_agent()` or `db.can_user_share_agent()`
4. Returns agent name or raises 403

### Endpoint Signatures

| Endpoint | Line | Dependency | Access Level |
|----------|------|------------|--------------|
| `GET /{agent_name}/git/status` | 43-92 | `AuthorizedAgentByName` | Read |
| `POST /{agent_name}/git/sync` | 95-147 | `OwnedAgentByName` | Owner |
| `GET /{agent_name}/git/log` | 150-174 | `AuthorizedAgentByName` | Read |
| `POST /{agent_name}/git/pull` | 177-211 | `AuthorizedAgentByName` | Authorized (owner, shared, admin) |
| `GET /{agent_name}/git/config` | 214-248 | `AuthorizedAgentByName` | Read |
| `POST /{agent_name}/git/initialize` | 251-389 | `OwnedAgentByName` | Owner |

### Settings Service Integration

There are **two** PAT resolvers, and they are deliberately different ladders (ent#162):

**Recreate / restart / sync-init — 2-tier** (`get_github_pat_for_agent`, per-agent → platform, #735). Relocated from `routers/git.py` into `services/settings_service.py` (Invariant #1: services must not import a router — the router now re-exports it); `sync-init`, `lifecycle` env-rebuild, and `helpers.check_github_pat_env_matches` all call it. It **must never** consult the per-user tier: that comparison drives `needs_recreation`, so re-deriving a live per-user PAT here would force-recreate a running agent (and kill in-flight work) the instant its owner adds/rotates a personal token in Settings.

```python
# src/backend/services/settings_service.py
def get_github_pat_for_agent(agent_name: str) -> str:
    """Per-agent PAT first, then platform PAT (DB then env var)."""
    agent_pat = db.get_agent_github_pat(agent_name)
    if agent_pat:
        return agent_pat
    return get_github_pat()  # platform fallback: DB then GITHUB_PAT env var
```

**Agent creation — 3-tier with provenance** (`resolve_github_pat(agent_name, owner_id)`, per-agent → owner's per-user → global). Called at both `github:` create sites in `services/agent_service/crud.py`; it returns `(pat, tier)` so the creator's own token (`users.github_pat_encrypted`, self-service `/api/users/me/github-pat` — its `PUT`/`DELETE` take `Depends(require_interactive)`, a signed-in session only, #2996) is preferred over the shared admin PAT — a non-admin is no longer confined to the admin's repo scope. The resolved PAT is persisted as the #347 per-agent PAT **only** when `tier ∈ {per_user, fork}`, never `global`: a global-fallback agent keeps `github_pat_encrypted` NULL so `github_pat_propagation_service` still reaches it on admin rotation. Resolution keys on `owner_id` (the creator/owner) only — never a sharee — so a shared agent's git identity can't be hijacked. When NO tier resolves a token (`("", "none")`), the create is no longer an automatic hard-fail: `crud.py::_gate_tokenless_request` admits source-mode public-template creates tokenless and rejects working-branch mode with 400 — see [Tokenless (Anonymous) Clone of Public Templates](#tokenless-anonymous-clone-of-public-templates-ent123) (ent#123).

**Platform PAT** (`src/backend/services/settings_service.py`):
```python
def get_github_pat(self) -> str:
    key = self.get_setting('github_pat')   # DB-stored via PUT /api/settings/api-keys/github
    if key:
        return key
    return os.getenv('GITHUB_PAT', '')     # env var fallback
```

### Per-Agent GitHub PAT (#347)

Agents can optionally have their own GitHub PAT, falling back to the global PAT if not configured.

**Entry Points:**
| Type | Location | Description |
|------|----------|-------------|
| **UI** | Git tab > GitHub Authentication | Status display + Configure button |
| **API** | `GET /api/agents/{name}/github-pat` | Get PAT config status (agent vs global) |
| **API** | `PUT /api/agents/{name}/github-pat` | Set per-agent PAT (validated, encrypted) |
| **API** | `DELETE /api/agents/{name}/github-pat` | Clear per-agent PAT (revert to global) |
| **MCP** | `get_agent_github_pat_status` | Check PAT configuration |
| **MCP** | `set_agent_github_pat` | Set or clear per-agent PAT. Listed to a person's own user-scoped key only (trinity-enterprise#719); setting and clearing both take a person |

**Database Storage:**
- Column: `agent_git_config.github_pat_encrypted` (TEXT, nullable)
- Encryption: AES-256-GCM via `CredentialEncryptionService` (same as Slack bot tokens)
- Migration: `_migrate_agent_git_config_pat` (#33)

**Helper Function** (`src/backend/routers/git.py:390-409`):
```python
def get_github_pat_for_agent(agent_name: str) -> str:
    """Get per-agent PAT if set, otherwise fall back to global PAT."""
    agent_pat = db.get_agent_github_pat(agent_name)
    if agent_pat:
        return agent_pat
    return get_github_pat()  # Global fallback
```

**DB Mixin** (`src/backend/db/agent_settings/git_pat.py`):
- `get_agent_github_pat(agent_name)` - Returns decrypted PAT or None
- `set_agent_github_pat(agent_name, pat)` - Encrypts and stores PAT
- `clear_agent_github_pat(agent_name)` - Removes per-agent PAT
- `has_agent_github_pat(agent_name)` - Boolean check

**Frontend UI** (`src/frontend/src/components/GitPanel.vue`):
- Status display: "Agent-specific PAT" or "Using Global PAT"
- Configure button opens modal for PAT entry
- PAT validated against GitHub API before saving
- Clear button to revert to global PAT

**Security:**
- PAT values never returned in API responses (only `configured: true/false`)
- PAT validated via `GitHubService.validate_token()` before storage
- Encrypted at rest using platform-wide `CREDENTIAL_ENCRYPTION_KEY`
- Per-agent PAT requires agent restart to take effect in git operations; the
  global PAT is auto-propagated to running agents on update (see next section).

### Global PAT Auto-Propagation (#211)

When an admin updates the global GitHub PAT via
`PUT /api/settings/api-keys/github`, the new value is pushed into each eligible
running agent's `.env` so agents pick up the new token without a restart.

**Service:** `src/backend/services/github_pat_propagation_service.py`

**Eligibility (per target agent):**
1. Container status is `running`.
2. Agent does NOT have a per-agent PAT configured
   (`db.has_agent_github_pat(agent_name) == False`). Per-agent PATs override
   the global and are managed separately.
3. Agent's current `.env` already contains a `GITHUB_PAT` key. Agents that
   never set up GitHub are skipped — avoids injecting unused credentials.

**Mechanism:** Reuses existing agent-side endpoints — no new agent surface.
1. `GET http://agent-{name}:8000/api/credentials/read?paths=.env` — fetch
   current `.env`.
2. Regex-patch the `GITHUB_PAT` line (preserves all other keys and matches the
   agent's `KEY="value"` quoting/escaping format).
3. `POST http://agent-{name}:8000/api/credentials/inject` with the merged
   `.env`. The agent-side handler refreshes its credential sanitizer and
   exports the new value to the in-process environment.

Per-agent calls run concurrently via `asyncio.gather(..., return_exceptions=True)`
with a 30s per-call timeout. Per-agent failures are captured and do NOT roll
back the PAT save.

**Response shape** (from `PUT /api/settings/api-keys/github`):
```json
{
  "success": true,
  "masked": "ghp_****abcd",
  "propagation": {
    "total_running": 3,
    "updated": ["agent-a"],
    "skipped": [
      {"agent_name": "agent-b", "status": "skipped_per_agent_pat", "error": null},
      {"agent_name": "agent-c", "status": "skipped_no_pat", "error": null},
      {"agent_name": "agent-d", "status": "skipped_env_unreadable", "error": null}
    ],
    "failed": []
  }
}
```

**`skipped_token_broker`** (trinity-enterprise#1278): the container fetches a
short-lived token per git operation, so the platform PAT is never written to it.
A container that cannot be read may be one of these: it is listed under `failed`
and gets no token.

**`skipped_app_working_branch`** (trinity-enterprise#1279): a working branch
created through the GitHub App (`agent_git_config.via_token_provider`) never
holds the platform PAT, including while its repo is not covered. A running agent
whose git config cannot be read is listed under `failed` and gets no token.

**`skipped_env_unreadable`** (trinity-enterprise#1073): the agent did not hand
`.env` back as text (non-UTF-8 bytes, a read error, or an image too old to
report the file absent), so step 3's whole-file write is skipped rather than
treating the file as empty. The docker-exec path in `update_remote_pat` still
runs: its script edits the `GITHUB_PAT` line in place and itself refuses a file
with NUL bytes or invalid UTF-8 (exit 6) or a grep error (exit 7), never
replacing it with a lone `GITHUB_PAT` line. An agent whose remote was
re-templated that way counts as `updated` (the token landed); only one whose
remote did not land is listed as skipped.

**Delete does NOT propagate** — `DELETE /api/settings/api-keys/github` is
intentionally unchanged; agents keep working with their existing injected PAT
until the next restart.

**Frontend** (`src/frontend/src/views/Settings.vue`): The
`githubPatPropagation` ref renders below the PAT status row — success count,
failed agent list, and skipped reasons.

**Tests:** `tests/test_github_pat_propagation_unit.py` (11 cases: env
patching, per-agent PAT skip, no-GITHUB_PAT skip, stopped-agent skip, merge
preserves other keys, partial-failure isolation).

### GitHub Service Integration

Repository operations use the centralized GitHub service:

```python
# src/backend/routers/git.py:275
from services.github_service import GitHubService, GitHubError

# Used in initialize_github_sync endpoint (lines 311-329)
gh = GitHubService(github_pat)
repo_info = await gh.check_repo_exists(body.repo_owner, body.repo_name)

if not repo_info.exists:
    create_result = await gh.create_repository(
        owner=body.repo_owner,
        name=body.repo_name,
        private=body.private,
        description=body.description
    )
```

**GitHub Service** (`src/backend/services/github_service.py:60-265`):
- `GitHubService.__init__(pat)` - line 70-82
- `check_repo_exists(owner, name)` - line 141-175, returns `GitHubRepoInfo`
- `create_repository(owner, name, private, description)` - line 177-264, returns `GitHubCreateResult`
- `validate_token()` - line 101-118, returns `(is_valid, username)`
- `get_owner_type(owner)` - line 120-139, returns `OwnerType.USER` or `OwnerType.ORGANIZATION`

### Git Service Layer

**Location**: `src/backend/services/git_service.py`

| Function | Line | Description |
|----------|------|-------------|
| `generate_instance_id()` | 22-24 | Create 8-char UUID for agent |
| `generate_working_branch()` | 27-29 | Create `trinity/{agent}/{id}` branch name |
| `create_git_config_for_agent()` | 32-61 | Store config in database |
| `get_git_status()` | 64-85 | Proxy to agent `/api/git/status` |
| `sync_to_github()` | 88-169 | Proxy to agent `/api/git/sync` with conflict handling |
| `get_git_log()` | 172-193 | Proxy to agent `/api/git/log` |
| `pull_from_github()` | 196-236 | Proxy to agent `/api/git/pull` with conflict handling |
| `get_agent_git_config()` | 239-241 | Get config from database |
| `delete_agent_git_config()` | 244-246 | Delete git config when agent is deleted |
| `initialize_git_in_container()` | 262-415 | Initialize git in agent container (preserves remote history via fetch+reset when possible) |
| `check_git_initialized()` | 402-427 | Check if git exists in container |

---

## Frontend Layer

### useGitSync Composable

**Location**: `src/frontend/src/composables/useGitSync.js`

**Reactive State** (lines 11-21):
- `gitStatus` - Current git status from agent
- `gitLoading` / `gitSyncing` / `gitPulling` - Loading states. `gitLoading` is the person's own Refresh only; the poll and the reload after a verb show nothing (#5238)
- `gitConflict` / `showConflictModal` - Conflict handling state

**Computed Properties** (lines 22-31):
- `gitHasChanges` - True if local changes or commits ahead
- `gitChangesCount` - Number of local file changes
- `gitBehind` - Number of commits behind remote

**Polling Behavior** (lines 161-172):
- Git status polled every 60 seconds to detect changes
- Polling starts on component mount, stops on unmount
- Manual refresh available via refresh button

```javascript
// Git status polling (line 161-165)
const startGitStatusPolling = () => {
  if (!hasGitSync.value) return
  loadGitStatus() // Load immediately
  gitStatusInterval = setInterval(loadGitStatus, 60000) // Then every 60 seconds
}

// Pull from GitHub (line 102-136) - supports strategy parameter
const pullFromGithub = async (strategy = 'clean') => {
  const result = await agentsStore.pullFromGithub(agentRef.value.name, { strategy })
  // Handles 409 conflicts by showing GitConflictModal
}

// Sync to GitHub (line 56-96) - supports strategy parameter
const syncToGithub = async (strategy = 'normal') => {
  const result = await agentsStore.syncToGithub(agentRef.value.name, { strategy })
  // Handles 409 conflicts by showing GitConflictModal
}

// Conflict resolution (line 142-151)
const resolveConflict = async (strategy) => {
  // Retries the failed operation with user-selected strategy
}
```

### UI Controls (AgentDetail.vue)

| Button | Color | Display | Action | Mode |
|--------|-------|---------|--------|------|
| Pull | Blue (when behind) / Gray (up to date) | `Pull (N)` showing commits behind | `pullFromGithub()` | Both modes |
| Push | Orange (when changes) / Gray (clean) | `Push (N)` showing local changes count | `syncToGithub()` | Working branch mode |
| Refresh | Gray | Icon only | `refreshGitStatus()` | Both modes |

---

## API Reference

### GET /api/agents/{name}/git/config

Returns git configuration including source mode settings:

```json
{
  "git_enabled": true,
  "github_repo": "Owner/repo",
  "working_branch": "main",
  "source_branch": "main",
  "source_mode": true,
  "instance_id": "a1b2c3d4",
  "created_at": "2025-12-30T12:00:00",
  "last_sync_at": null,
  "sync_enabled": true
}
```

**Below the owner tier, while the owner keeps files for themselves (trinity-enterprise#1636):** `git/status` and `git/pull` leave those paths out of every list, `output` is dropped, and git's own words (`message` of a pull, `last_error_summary` and `last_pull_error` in the status, `git/sync-state` and `GET /api/agents/sync-health`) are replaced by one sentence, because they can name any file. `architecture/security.md` §5h.

### POST /api/agents/{name}/git/pull

Pull latest changes from source branch:

```json
{
  "success": true,
  "message": "Pulled latest changes from main"
}
```

### POST /api/agents/{name}/git/sync

Push changes to working branch (only in working branch mode):

```json
{
  "success": true,
  "commit_sha": "abc123...",
  "files_changed": 3,
  "branch": "trinity/my-agent/a1b2c3d4",
  "sync_time": "2025-12-30T12:00:00"
}
```

---

## Migration from Working Branch to Source Mode

Existing agents using working branch mode will continue to work. To switch an agent to source mode:

1. Delete the agent
2. Recreate with default settings (source_mode=true)

Or, if you want to preserve agent state:
1. Sync any pending changes to GitHub
2. Merge working branch to main
3. Delete and recreate the agent

---

## Conflict Resolution

Both pull and sync operations support automatic conflict detection and resolution strategies.

### Pull Conflict Strategies

When a pull operation fails due to local changes conflicting with remote:

| Strategy | Description | When to Use |
|----------|-------------|-------------|
| `clean` (default) | Pull with rebase, uncommitted edits set aside and put back (trinity-enterprise#1414). | Always — local edits and notes survive |
| `stash_reapply` | Stash local changes, pull, reapply stash | When you want to keep local changes |
| `force_reset` | Hard reset to remote, discard all local changes | When remote is source of truth |

**A pinned agent is never pulled (trinity#4470).** An agent created from `github:owner/repo@<tag>` runs on a detached HEAD (trinity#4165). Every strategy above is refused `400` on it — "pinned to a tag or commit … Nothing was changed" — before anything is fetched, so `force_reset` cannot discard a pinned workspace. The automatic cycle records the same condition as a named skip. A detached HEAD left by a rebase that stopped part-way is not a pin and keeps the conflict handling. Moving a pinned agent to another ref is a recreate. `agent_server/routers/git.py::pull_from_github`; `tests/unit/test_4470_manual_pull_pinned_tag.py`.

**A workspace with notes still takes its template's updates (trinity-enterprise#1414).** `clean` used to run a bare `git pull --rebase`, which git refuses on any dirty tree ("cannot pull with rebase: You have unstaged changes"), so a pull-only agent whose person had written into a tracked file never received a template fix again. It now runs inside `_with_stash` with `keep_local`: tracked edits are stashed and re-applied (merged where the update changed other lines), untracked files are never touched, and a file both sides changed on the same lines keeps the person's whole version (`_keep_stashed_version`) and is named in the reply (`kept_local_files`, plus the message). An update that would overwrite a file the person created is refused `409` naming the file, "Nothing was changed". `GET /api/git/status` adds `incoming_files` (what `origin/<pull_branch>` changed since the common ancestor, capped at 200) and `incoming_overlap` (those the person also changed); the status leader deadline is 100 s to cover that child (`git-sync-health.md`). When the person's version cannot be kept (a file they deleted that the update changed, or a spent stash that will not drop), the pull is undone and the `409` names the files; any reply that leaves edits in `git stash` says so, and "Nothing was changed" is said only when HEAD is back, nothing is stashed and no rebase or merge is in progress. A git child that times out mid-`pull --rebase` aborts the rebase as a killed merge is aborted (shared `_with_stash` path, so the automatic cycle gets it too), and the reply names the subcommand (`git pull timed out`, not `git -c`). `stash_reapply` and the automatic cycle's conflict wording are otherwise unchanged. `tests/unit/test_ent1414_pull_keeps_notes.py`.

### Sync (Push) Conflict Strategies

When a push operation fails because remote has newer changes:

| Strategy | Description | When to Use |
|----------|-------------|-------------|
| `normal` (default) | Stage, commit, push. Fails if remote has changes. | When you expect clean push |
| `pull_first` | Pull latest first, then stage, commit, push | Standard workflow with concurrent changes |
| `force_push` | Force push, overwriting remote | When local is source of truth |

### Conflict Resolution UI

When a conflict is detected (HTTP 409 response), the UI shows a modal with options:

```
+---------------------------------------------+
| Pull Conflict                               |
|                                             |
| Pull failed: merge conflict detected        |
|                                             |
| +-------------------------------------------+
| | Stash & Reapply (Recommended)             |
| | Save local changes, pull, reapply         |
| +-------------------------------------------+
|                                             |
| +-------------------------------------------+
| | Force Replace Local                       |
| | Discard all local changes (destructive)   |
| +-------------------------------------------+
|                                             |
|                              [Cancel]       |
+---------------------------------------------+
```

### Parallel-history modal (S2, #385)

When the agent's branch and `origin/<pull_branch>` have diverged with no recent
common ancestor, the standard Pull First / Force Push options would both lose
data. The frontend detects this at modal-open time (no new endpoint, no extra
round-trip) and renders a different modal variant.

**Predicate** (`src/frontend/src/composables/useGitSync.js:44-55`):

```javascript
const PARALLEL_HISTORY_STALE_DAYS = 30
const isParallelHistory = computed(() => {
  const s = gitStatus.value
  if (!s) return false
  if ((s.behind || 0) <= 0) return false
  const noAncestor = !s.common_ancestor_sha
  const staleAncestor = typeof s.common_ancestor_age_days === 'number'
    && s.common_ancestor_age_days >= PARALLEL_HISTORY_STALE_DAYS
  return noAncestor || staleAncestor
})
```

**Label-agnostic copy**: a sibling `pullBranch` computed
(`useGitSync.js:36-38`) echoes the backend `pull_branch` field; all modal copy
uses `{{ pullBranchLabel }}` so working-branch agents (`trinity/*` -> `main`)
and non-default upstreams (`master`, `trunk`, ...) all render correctly.

**Modal variant** (`src/frontend/src/components/GitConflictModal.vue:106-184`):
purely additive sibling `<div v-if="show && isParallelHistory">`. The original
Pull/Push variant has its outer `v-if` narrowed to
`show && !isParallelHistory` (line 2) so the new variant takes priority — no
existing branches were rewritten.

| Element | Description |
|---------|-------------|
| Title | "Your agent cannot sync" |
| Body | Plain-English divergence explanation, references `{{ pullBranchLabel }}` |
| Primary button | "Adopt latest upstream (preserve my state)" -> emits `resolve('adopt_upstream_preserve_state')` |
| Secondary button | "Force push anyway" with destructive warning -> emits `resolve('force_push')` |

**Recovery dispatch**: `resolveConflict()` in `useGitSync.js:165-182` short-
circuits the `adopt_upstream_preserve_state` strategy to a dedicated resolver,
`adoptUpstreamPreserveState()` (lines 189-220), which calls
`agentsStore.adoptUpstreamPreserveState(agentName)` -> `POST
/api/agents/{name}/git/reset-to-main-preserve-state`.

**Deferred dependency on #384**: the S3 endpoint is not yet live. The resolver
handles two not-yet-wired states explicitly (no silent no-op): if the store
method is missing it surfaces "Adopt-upstream action requires backend endpoint
from issue #384 (not yet available)."; on HTTP 404 it surfaces "Adopt-upstream
endpoint not available yet (blocked on issue #384)."

**Wiring**: `src/frontend/src/views/AgentDetail.vue` forwards `pullBranch` and
`isParallelHistory` from the composable into the `<GitConflictModal>` mount.

### Regression tests (S2, #385)

| File | Scope |
|------|-------|
| `tests/git_sync/test_p2_parallel_history_detection.sh` | Drives the real FastAPI handler in-process and asserts `pull_branch`, `common_ancestor_sha`, `common_ancestor_age_days` are present and well-formed in the `/api/git/status` response. |
| `tests/git_sync/test_s2_usegitsync.test.js` | Vitest scenarios for the `isParallelHistory` predicate (no ancestor, stale ancestor, recent ancestor, behind=0 short-circuit). |

### API Request Format

```json
// Pull with strategy
POST /api/agents/{name}/git/pull
{
  "strategy": "stash_reapply"  // "clean", "stash_reapply", "force_reset"
}

// Sync with strategy
POST /api/agents/{name}/git/sync
{
  "strategy": "pull_first",  // "normal", "pull_first", "force_push"
  "message": "Optional commit message"
}
```

### Error Response (Conflict)

```json
// HTTP 409 Conflict
{
  "detail": "Pull failed: merge conflict detected",
  "conflict_class": "PARALLEL_HISTORY"
}
// Headers:
//   X-Conflict-Type:  merge_conflict | local_uncommitted | push_rejected |
//                     no_write_credentials (tokenless agent, ent#123)
//   X-Conflict-Class: AHEAD_ONLY | BEHIND_ONLY | PARALLEL_HISTORY |
//                     UNCOMMITTED_LOCAL | AUTH_FAILURE |
//                     WORKING_BRANCH_EXTERNAL_WRITE | UNKNOWN
```

The `conflict_class` body field and `X-Conflict-Class` header were added in S5 (#386); the legacy `X-Conflict-Type` header is preserved for backward compatibility. See [Conflict classification (S5, #386)](#conflict-classification-s5-386) below.

### Conflict classification (S5, #386)

Operators staring at `merge_conflict` and a wall of raw git stderr could not tell which of several distinct failure shapes they were looking at. S5 adds a small classifier that maps the stderr + ahead/behind counts to a stable symbolic class, and threads that class through the API surfaces so the modal can render per-class copy.

**Enum** — `ConflictClass` (`src/backend/services/git_service.py:28-43`):

| Member | Meaning |
|--------|---------|
| `AHEAD_ONLY` | Local has unpushed commits, remote has not moved |
| `BEHIND_ONLY` | Remote has new commits, local has none |
| `PARALLEL_HISTORY` | Branches diverged; rebase apply failed (P2 trap) |
| `UNCOMMITTED_LOCAL` | Working tree dirty, git refused the operation |
| `AUTH_FAILURE` | Remote rejected credentials (expired/missing PAT) |
| `WORKING_BRANCH_EXTERNAL_WRITE` | Ref moved under us (P5 clobber signature) |
| `UNKNOWN` | Stderr did not match any known shape |

**Classifier** — `classify_conflict(stderr, ahead, behind, common_ancestor_sha=None) -> ConflictClass` (`src/backend/services/git_service.py:77-130`). Pure function, no IO, regex-only. `common_ancestor_sha` is accepted for forward compatibility (#385 discriminator) but unused today. Decision order: auth → uncommitted → external-write → parallel-history → numeric fallback → `UNKNOWN`. Regex patterns are drawn from `tests/git_sync/fixtures/p2_parallel_history_stderr.txt` and `tests/git_sync/fixtures/p5_clobber_stderr.txt`.

**Agent-server mirror** — `docker/base-image/agent_server/utils/git_conflict.py` (NEW) holds a parallel implementation. The agent-server runs inside the container image and does not import from the backend, so the classifier is duplicated intentionally. The two copies must be kept in sync; the backend copy is canonical. `docker/base-image/agent_server/routers/git.py:41-68` adds a shared `_conflict_response()` helper that replaced 5 prior `raise HTTPException(status_code=409, detail=...)` sites; it returns a `JSONResponse` with `conflict_class` in the body and both `X-Conflict-Type` + `X-Conflict-Class` headers.

**Wire-level field** — `GitSyncResult.conflict_class` added in `src/backend/db_models.py:231`. `src/backend/routers/git.py:134-140` (sync) and `:212-218` (pull) forward it via the `X-Conflict-Class` header alongside `X-Conflict-Type`. The backend git service reads the header or body field from agent responses and propagates it (`src/backend/services/git_service.py:267-276` sync path, `:346-355` pull path).

**Frontend modal** — `src/frontend/src/components/GitConflictModal.vue:150-209` defines a `COPY` lookup table keyed on `conflictClass`; each entry provides `title`, `body` (bullet list), and `recommendation`. Raw stderr is rendered inside an expandable `<details>` block labeled "Git details (for developers)". Resolve buttons and their strategies are unchanged. **Pre-S5 fallback**: when `conflictClass` is absent (older agents), the modal falls back to the pre-S5 generic title ("Pull Conflict" / "Push Conflict") and uses `conflict.message` as the recommendation (`GitConflictModal.vue:195-209`), so older agent images keep working without a forced upgrade.

**Composable plumbing** — `src/frontend/src/composables/useGitSync.js:87-93` (sync branch) and `:131-138` (pull branch) read `err.response?.headers?.['x-conflict-class']` and store it on the existing `gitConflict` ref. No branching logic change; the modal reads the new field directly.

**Regression tests** — `tests/git_sync/test_s5_conflict_classifier.py` (11 pytest cases covering each enum member, the fallback, and the two stderr fixtures) and `tests/git_sync/test_s5_modal.spec.js` (5 Vitest snapshot scenarios for the per-class copy and the pre-S5 fallback).

### Component Files

| Component | File | Line Range | Description |
|-----------|------|------------|-------------|
| Modal | `src/frontend/src/components/GitConflictModal.vue` | - | Conflict resolution UI |
| Composable | `src/frontend/src/composables/useGitSync.js` | 1-202 | State management with conflict handling |
| Agent-Server | `docker/base-image/agent_server/routers/git.py` | 1-854 | Git operations with strategies + S7 Layer 3 lease/collision surfacing |
| Backend Router | `src/backend/routers/git.py` | 1-389 | API endpoints with strategy params |
| Git Service | `src/backend/services/git_service.py` | 1-427 | Proxy to agent with conflict detection |
| Settings Service | `src/backend/services/settings_service.py` | 71-76, 113-115 | GitHub PAT retrieval |
| GitHub Service | `src/backend/services/github_service.py` | 60-265 | GitHub API operations |
| Dependencies | `src/backend/dependencies.py` | 228-295 | Access control for agent routes |
| DB Models | `src/backend/db_models.py` | 158-182 | AgentGitConfig and GitSyncResult |

### Working Branch Pull Logic (docker/base-image/agent_server/routers/git.py)

The `_get_pull_branch()` helper (line 17-30) detects `trinity/*` working branches and redirects pull/status operations to `origin/main`:

```python
def _get_pull_branch(current_branch: str, home_dir: Path) -> str:
    """For trinity/* working branches, pull from main instead."""
    if not current_branch.startswith("trinity/"):
        return current_branch
    # Verify origin/main exists, fall back to current_branch if not
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "origin/main"], ...
    )
    return "main" if result.returncode == 0 else current_branch
```

**Used in:** `get_git_status()` (ahead/behind count), `pull_from_github()` (all strategies), `sync_to_github()` (`pull_first` strategy). Push operations still use `current_branch` (the working branch).

### Agent-Server Endpoints (docker/base-image/agent_server/routers/git.py)

| Endpoint | Line Range | Description |
|----------|------------|-------------|
| `GET /api/git/status` | — | Get repository status, branch, changes, ahead/behind (uses `_get_pull_branch` for behind count); surfaces `pull_branch`, `common_ancestor_sha`, `common_ancestor_age_days` for parallel-history detection (S2, #385); persists last-remote-sha after fetch (S7 Layer 3, #382). **#2742:** the handler is a thin loop-level single-flight over `_compute_git_status()` in one `to_thread` worker, its status read carries `--no-optional-locks` (so it takes no `.git/index.lock`), every child is `run_registered`-wrapped, `remote_url` is unconditionally `redact_url_userinfo`-d, and the payload gains `computed_at` / `lock_recovery` / `index_lock_stuck` — the mechanism and the reasoning live in [git-sync-health.md](git-sync-health.md), this row is a pointer |
| `POST /api/git/sync` | — | Stage, commit, push with strategy support (`pull_first` pulls from `pull_branch`); `force_push` uses `--force-with-lease=<branch>:<expected-sha>` (S7 Layer 3, #382) |
| `GET /api/git/log` | — | Get recent commit history |
| `POST /api/git/pull` | — | Pull from remote with conflict strategies (targets `pull_branch`) |

---

## Branch-Ownership Collision Handling (S7 Layer 3, #382)

When two Trinity instances bind to the same working branch, only one can push without clobbering the other. Layers 0 and 2 (reservation helper + partial UNIQUE index — see [github-repo-initialization.md](github-repo-initialization.md)) prevent the binding from being created in the first place. Layer 3 — the push-time guard documented here — is the last line of defense for instances that already have a stale binding from before those constraints existed.

**2026-04-17 incident reference**: This Layer 3 change is the response to the alpaca-vybe-live silent clobber, where a peer instance's `git push --force` overwrote in-flight work without either side noticing. Tier-1 regression coverage lives at `tests/git_sync/test_p5_branch_ownership.sh`.

### Persisted last-remote-sha (the lease)

After every successful `git fetch`, the agent server records the observed remote SHA to `~/.trinity/last-remote-sha/<branch>` (file path mirrors the branch layout, so `trinity/<agent>/<id>` becomes nested directories). The next push reads that value and passes it as the `expected-sha` argument to `--force-with-lease`.

| Helper | File | Lines | Purpose |
|--------|------|-------|---------|
| `LAST_REMOTE_SHA_DIR` | `docker/base-image/agent_server/routers/git.py` | 18-23 | `~/.trinity/last-remote-sha` (under bind-mounted home, survives restarts) |
| `_sha_file_for_branch()` | `docker/base-image/agent_server/routers/git.py` | 46-53 | Mirrors branch layout as nested dirs |
| `_persist_last_remote_sha()` | `docker/base-image/agent_server/routers/git.py` | 56-94 | Called after fetch; failure is logged, never raised. #2742: its child runs through `run_registered`, so it is sweep-registered on the status path AND on `sync_to_github`'s locked path |
| `_read_last_remote_sha()` | `docker/base-image/agent_server/routers/git.py` | 97-106 | Read on push path; returns `None` if missing |

**Persist call sites** (after every successful fetch):
- `_compute_git_status()` (the status path; the route handler since #2742 is the
  single-flight wrapper `get_git_status()`) — after the status-path fetch
- `sync_to_github()` `pull_first` strategy — line 353-354 (after the pre-sync fetch)

**Failure mode**: if persistence fails (disk full, permission error), the next push has no lease on file and falls back to the unparameterized `git push --force-with-lease`, which uses the remote-tracking ref as the expected-sha. Still safer than plain `--force`; degraded for one push then self-heals on the next fetch.

### Force-push with lease

`sync_to_github()` `force_push` strategy (lines 489-536):

```python
lease_sha = _read_last_remote_sha(current_branch)
push_cmd: list[str] = ["git", "push"]
if lease_sha:
    push_cmd.append(f"--force-with-lease={current_branch}:{lease_sha}")
else:
    push_cmd.append("--force-with-lease")  # remote-tracking-ref fallback
push_cmd += ["origin", current_branch]
```

If a peer instance pushed to the branch since this instance last fetched, `origin/<branch>` is now ahead of `lease_sha`, the lease is stale, and `git push` exits non-zero with `stderr` containing `stale info`. `_is_stale_lease_rejection()` (lines 168-171) detects that signature.

### HTTP 409 + collision header

On lease rejection, the endpoint returns:

```
HTTP/1.1 409 Conflict
X-Conflict-Type: branch_ownership_collision

{"detail": "Force-push rejected: another instance has written to this branch since the last fetch. ..."}
```

(`agent_server/routers/git.py:522-532`.) The new `branch_ownership_collision` value is distinct from the existing `push_rejected` (non-fast-forward without `force_push`) and `merge_conflict` cases, so the frontend can show a dedicated remediation modal instead of offering a "force push again" button (which would fail the same way).

### Operator-queue collision alert

`_record_push_collision()` (lines 109-165) appends a structured `alert` entry to `~/.trinity/operator-queue.json` when the lease is rejected:

```json
{
  "id": "git-collision-<uuid12>",
  "type": "alert",
  "status": "pending",
  "priority": "high",
  "title": "Git push rejected on <branch> — branch binding collision",
  "question": "Another Trinity instance wrote to this working branch since this agent last fetched. ...",
  "options": null,
  "context": {
    "branch": "<branch>",
    "expected_sha": "<lease-sha or null>",
    "git_stderr": "<truncated to 2000 chars>",
    "remediation": "Assign a fresh working branch to one of the colliding agents (Fleet → Branch Bindings → Assign fresh branch)."
  },
  "created_at": "<utc iso>"
}
```

The backend's `OperatorQueueSyncService` (5s polling, see `services/operator_queue_service/`) picks this up on its next sweep and surfaces it in the Operating Room. The losing instance now learns it lost the race, instead of believing its push succeeded — that's the substantive behavior change versus the pre-#382 silent-clobber regime.

Append failures are caught and logged but never raised — surfacing the alert is best-effort; the 409 to the caller is the authoritative signal.

#### `GET /api/git/status` — parallel-history fields (S2, #385)

In addition to the existing `branch`, `ahead`, `behind`, `changes_count`, etc., the
status response now carries three fields used by the frontend to distinguish a
"simple behind" state from parallel histories where neither Pull First nor Force
Push is the right answer:

| Field | Type | Source | Notes |
|-------|------|--------|-------|
| `pull_branch` | string | `_get_pull_branch(current_branch, home_dir)` (line 70-83); returned at line 235 | Effective upstream branch — `main` for `trinity/*` working branches, otherwise the current branch. Lets the frontend keep copy label-agnostic (no hardcoded "main"). |
| `common_ancestor_sha` | string | `git merge-base HEAD origin/<pull_branch>` (line 184-192); returned at line 242 | Empty string when no merge-base exists (truly disjoint histories). |
| `common_ancestor_age_days` | int \| null | `git log -1 --format=%cI <sha>` parsed to days (line 194-213); returned at line 243 | `null` when the ancestor date can't be parsed (logged as a warning). |

`ahead` and `behind` are unchanged — they still come from
`git rev-list --left-right --count origin/<pull_branch>...HEAD` (line 163-176).

---

## Credential-free remotes (ent#615)

**The defect.** Trinity persisted every agent's remote as
`<scheme>://oauth2:<PAT>@<host>/<org>/<repo>.git`. That put the fleet-wide
GitHub token in `.git/config` on the workspace volume — at rest, readable by
the agent's own `Bash` tool for the life of the container — *and*, because git
expands the stored URL into `git-remote-https`'s argv on every fetch and push,
in the container's process table roughly twice a minute from the 60 s
sync-health poll alone. From argv: `ps` → the agent server's orphan-sweep
reaped-cmdline logging → Vector → the host log files → `get_agent_logs` / MCP
→ **another agent's LLM context**. ent#292 closed the last hop of that chain
and was rated P0.

**The mechanism.** A git **credential helper**. Git speaks the credential
protocol to it over stdin/stdout, which never reaches argv and is never
persisted, so remote URLs become credential-less and all four producers stop
building one. The helper needs **zero** changes at the ~42 raw
`subprocess.run(["git", …])` sites in `agent_server/routers/git.py`, and it
covers platform-, agent- and `docker exec`-initiated git identically.

| Piece | Where |
|---|---|
| The helper | `docker/base-image/git-credential-trinity.sh` → `/usr/local/bin/git-credential-trinity` (root:root 0755) |
| Its registration | `/etc/gitconfig`: `credential.helper = trinity` (Dockerfile; re-applied by the sweep for old-image containers) |
| Byte-identical backend mirror + string builders + the sweep | `services/git_credential_helper.py` (Invariant #5; parity test walks **both** trees) |
| The sweep | `git_service.scrub_git_remote_tokens` / `sweep_fleet_git_remote_tokens` / `spawn_git_remote_token_scrub` |

**Three things that each cost a design iteration**, recorded so they are not
re-litigated:

1. **Registered as `trinity`, not as the filename.** Git prepends
   `git-credential-` to any helper value that is not an absolute path, so
   registering `git-credential-trinity` resolves to
   `git-credential-git-credential-trinity` — a command that does not exist.
   The helper silently never runs, and with credential-less URLs that is a
   fleet-wide fetch/push outage no source-only CI can see.
2. **Registered unscoped, host-checked inside.** `TRINITY_GIT_BASE_URL` is a
   *runtime* value, so a `credential.<base>.helper` baked at image-build time
   could only ever name github.com and a self-hosted install would get no
   helper at all. The helper resolves the allowed origin at request time and
   matches protocol + host **exactly, port-inclusive** (git feeds
   `host=trinity-gitea-dev:3000` for the self-hosted harness, so a
   bare-hostname compare silently refuses it — and a suffix compare would be
   an exfiltration primitive).
3. **`.env` → baked env → harvest file**, the INVERSE of `startup.sh`'s
   ladder. `startup.sh` runs at **boot**, where baked `Config.Env` is the
   freshly-recreated truth; the helper runs in **steady state**, where
   `Config.Env` is immutable without a recreate and `.env` carries the token a
   no-restart change (#1264, #1967) just injected. Baked-env-first would make
   a global rotation a silent no-op until the old token is revoked.

**Never strip a credential you have not already replaced.** One class of agent
has its only credential inside its own origin URL — `POST /{agent}/git/initialize`
writes an `agent_git_config` row and pushes with the resolved (often global)
platform PAT, but bakes no git env, persists no per-agent row and writes no
`.env`. So every path that rewrites a remote proves a replacement first:

- the sweep installs the helper, probes it **by exit code** (`git credential
  fill` prints the credential on stdout, and the sweep's output crosses the
  `docker exec` boundary into the platform log and `GitInitResult.error`),
  harvests only when nothing else resolves, and **refuses and reports** —
  raising an operator-queue alert — rather than stripping what it could not
  replace;
- `startup.sh`'s per-restart rewrite is conditional, logging
  `TRINITY_GIT_CREDENTIAL_PRESERVED` when it declines;
- `update_remote_pat` writes `.env` over `docker exec` (which works while the
  agent server is wedged, restarting or OOM — the HTTP write it belts does
  not) before it re-points anything;
- `initialize_git_in_container` **seeds** the credential it already holds
  before any remote is written, which is what stops it creating new orphans.

**The harvest is a relocation, never a grant.** The rescued credential lands
in `/home/developer/.trinity/git-credential` (0600, ignored contents-only by
`.trinity/*` per #2070) — the helper's **last** rung, so it only ever serves an
agent with nothing else. Deliberately **not** `.env` as `GITHUB_PAT`, which
`startup.sh` exports as `GH_TOKEN`/`GITHUB_TOKEN` (authenticating the whole
`gh` CLI and REST API) and which gates the ent#123 push blackhole — writing
that name would be the ent#162 class applied fleet-wide. And not the per-agent
DB row either, which `_apply_git_env_from_db` would bake into `GITHUB_PAT` on
the next recreate, arriving at the same grant one step later.

**Reaching the fleet** — three reachers, no new recurring service (after this
change nothing produces a token URL, so there is no recurring producer to
chase): a leader-locked boot-time one-shot, the `start_agent_internal` hook
(**without** #2069's `auto_sync_enabled` gate — whether an agent auto-syncs
has nothing to do with whether its `.git/config` holds a token), and
`startup.sh`'s conditional per-restart rewrite. The one-shot is the reacher
that covers a `restart: unless-stopped` container the Docker daemon brings
back after a **host reboot**, which never passes through `start_agent_internal`.
Runbook: [`docs/migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md`](../../migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md).

**The scrubbers stay.** `startup.sh`'s clone-log `sed`, `orphan_sweep.py`'s
reaped-cmdline scrub and both `credential_sanitizer` copies are NOT deleted
because their cause was removed: every volume created before this change still
holds a token in `.git/config`, and the sweep only reaches a container it can
exec into.

**Not closed.** An agent reading its own credential. `GITHUB_PAT` stays in the
container env and `.env`; root ownership of the helper is **integrity**, not
confidentiality. Blast radius is unchanged — the credential is still
fleet-wide. Structural fix: **ent#558 (AAuth)**. Cheapest existing lever:
per-agent, repo-scoped PATs via `agent_git_config.github_pat_encrypted`.

---

## Security Considerations

1. **GitHub PAT**: Passed as environment variable, never exposed in logs or API responses, and since ent#615 **never embedded in a remote URL** — see [Credential-free remotes](#credential-free-remotes-ent615). Not required for public source-mode templates — a tokenless agent (ent#123) bakes no `GITHUB_PAT`/`GH_TOKEN`/`GITHUB_TOKEN` at all, clones anonymously, and gets a blackholed push URL (`startup.sh::configure_push_remote`) so it is read-only toward GitHub by construction
2. **Remote URL Sanitization**: Credentials stripped before display
3. **Force Push Protection**: All pushes (normal AND `force_push` strategy) use `--force-with-lease`. `force_push` parameterizes the lease with the persisted last-observed remote SHA so a stale binding cannot clobber a peer (S7 Layer 3, #382). See "Branch-Ownership Collision Handling" above.
4. **Force Operations Warning**: UI shows red destructive warnings for force operations
5. **Infrastructure Files**: `content/`, `.local/` auto-added to `.gitignore`
6. **Access Control**: Read endpoints and pull use `AuthorizedAgentByName` (owner/shared/admin), write endpoints (sync/initialize) use `OwnedAgentByName` (owner/admin only)

---

## Status

Working - credential-free remotes + git credential helper (trinity-enterprise#615, 2026-09-13)

---

## Related Flows

| Direction | Flow | Relationship |
|-----------|------|--------------|
| **Upstream** | [Template Processing](template-processing.md) | GitHub templates trigger git sync setup |
| **Upstream** | [Agent Lifecycle](agent-lifecycle.md) | Agent creation enables git sync |
| **Downstream** | [Git Sync Health](git-sync-health.md) | Auto-sync heartbeat + observability on top of this flow (#389, #390); since ent#706 "healthy" means the agent and its repository agree (divergence age), and the schedule freeze keys on it for work agents |
| **Downstream** | Content generation | Large files go to `content/` folder |
| **Related** | [Async Docker Operations](async-docker-operations.md) | Git commands use async docker exec (DOCKER-001) |

---

## Revision History

| Date | Changes |
|------|---------|
| 2026-12-23 | trinity-enterprise#1770: the platform's own git runs no repository hook (agent server, `startup.sh`, the backend's in-container git); see [Hooks During Platform Syncs](#hooks-during-platform-syncs-trinity-enterprise1770). Git in a turn is unchanged. |
| 2026-09-27 | trinity-enterprise#706 (journey impact): the sync-health dot and the schedule freeze change their definition of "failing". A work agent diverged from origin for more than 24 h is now red and, when its owner opted in, has its schedules paused, not only one whose pushes failed 3 times; the dot renders a backend-owned state and reason. Details: [git-sync-health.md](git-sync-health.md) §2b, §5. |
| 2026-09-22 | #2957: git status reads porcelain -z; first unstaged path no longer loses its first character; rename path = new path + additive orig_path; quoted paths returned raw; decoded with `errors="backslashreplace"` so a non-UTF-8 filename (raw under `-z`) cannot 500 the status. |
| 2026-09-13 | ent#615: remote URLs carry no credential; the `trinity` git credential helper resolves it per operation; conditional restart rewrite + fleet remediation sweep. |
| 2026-09-13 | **The status read stops taking the index lock** (#2742): `git --no-optional-locks status --porcelain` on the `/api/git/status` read path only — the auto-sync commit path and the `sync`/`pull` bodies keep the plain, index-refreshing form because they are lock-serialized and proceed to stage/commit. The three shared helpers `_compute_ahead_behind` / `_get_pull_branch` / `_persist_last_remote_sha` move to `run_registered`, which also sweep-registers their children on the **locked** `sync_to_github` / `pull_from_github` / 409 paths (intended, and pinned by a test). `remote_url` is now unconditionally redacted — the old shape special-cased `@github.com` and returned any other remote's URL verbatim, tokens included. Full reasoning: [git-sync-health.md](git-sync-health.md). |
| 2026-07-23 | **PAT-free clone of public `github:` templates** (trinity-enterprise#123): a tokenless create is admitted in source mode (`crud.py::_gate_tokenless_request` normalizes `resolve_github_pat`'s `("", "none")` to None; working-branch mode → named 400) and validated via a credential-less `git ls-remote` probe (`git_service.probe_anonymous_repo_access`; unavailable → combined 400, transient → FAIL-CLOSED 502; source branch checked anonymously). `_parse_github_ref` gains the `_GITHUB_REPO_PATH_RE` owner/repo charset guard (400). Env baking (`_apply_github_env`) and the #1559 rebuild recovery (`lifecycle.py::_apply_persisted_auth_env`) gate on repo only — token vars/`GIT_SYNC_AUTO`/auto-sync opt-in still require a PAT. startup.sh (base-image rebuild): repo-only clone gate, conditional CLONE_URL, `GIT_TERMINAL_PROMPT=0`, `configure_push_remote()` push-URL blackhole for tokenless agents, workspace-`.env` PAT fallback for the #1264 live-injection window, unconditional restart-path origin rewrite. Push paths refuse honestly: `git_service._agent_has_write_credentials` (fail-open; baked env OR per-agent PAT, never global) → `sync_to_github` 409 `no_write_credentials`/`AUTH_FAILURE`; `reset_to_main_preserve_state` → 409 `X-Conflict-Type: no_write_credentials`. Tests: `tests/unit/test_ent123_tokenless_clone.py` (50). Requirements §11.11. |
| 2026-04-19 | **S7 Layer 3 push-time guard** (#382, PR #396): `sync_to_github()` `force_push` strategy now uses `git push --force-with-lease=<branch>:<expected-sha>` instead of plain `--force` (`docker/base-image/agent_server/routers/git.py`). The expected-sha is the remote value last observed at fetch, persisted to `~/.trinity/last-remote-sha/<branch>` via `_persist_last_remote_sha()` after every successful fetch. Stale-lease rejection returns HTTP 409 with header `X-Conflict-Type: branch_ownership_collision` and appends a structured alert to `~/.trinity/operator-queue.json` (`_record_push_collision()`), which the backend's `OperatorQueueSyncService` surfaces in the Operating Room on its next 5s poll. Persistence/append failures are logged, never raised. Response to the 2026-04-17 alpaca-vybe-live silent clobber; Tier-1 regression at `tests/git_sync/test_p5_branch_ownership.sh`. Layers 0 and 2 (reservation helper + partial UNIQUE index) are documented in `github-repo-initialization.md`. |
| 2026-04-19 | **S5 — operator-readable conflict diagnosis** (#386, PR #397): Added `ConflictClass` enum + pure `classify_conflict()` in `src/backend/services/git_service.py`, mirrored in new `docker/base-image/agent_server/utils/git_conflict.py`. New `conflict_class` field on `GitSyncResult` and `X-Conflict-Class` response header on 409s. Agent-server collapsed 5 `HTTPException` sites behind a shared `_conflict_response()` helper. `GitConflictModal.vue` picks per-class title/body/recommendation from a `COPY` lookup; raw stderr in an expandable `<details>`; pre-S5 fallback preserves old strings. Composable `useGitSync.js` reads the header into the existing `gitConflict` ref. Regression coverage in `tests/git_sync/test_s5_conflict_classifier.py` (11 pytest cases) and `tests/git_sync/test_s5_modal.spec.js` (5 Vitest snapshots). |
| 2026-04-19 | **S2 — Parallel-history detection at modal open** (#385, PR #395): `get_git_status()` in `docker/base-image/agent_server/routers/git.py` now also returns `pull_branch`, `common_ancestor_sha`, and `common_ancestor_age_days`, computed via `git merge-base HEAD origin/<pull_branch>` and `git log -1 --format=%cI`. Existing `ahead`/`behind` are unchanged. Frontend `useGitSync.js` adds `pullBranch`, `isParallelHistory` predicate (threshold 30 days), and an `adoptUpstreamPreserveState()` resolver that POSTs to `/api/agents/{name}/git/reset-to-main-preserve-state` (S3 / #384, not yet live — surfaces a clear "blocked on #384" notification on 404 / missing store method). `GitConflictModal.vue` adds a sibling `<div v-if="show && isParallelHistory">` variant titled "Your agent cannot sync" with primary "Adopt latest upstream (preserve my state)" and secondary "Force push anyway"; the existing variant's outer `v-if` is narrowed to `show && !isParallelHistory` so the new branch takes priority. All copy uses `{{ pullBranchLabel }}` — no hardcoded "main". `AgentDetail.vue` forwards the two new reactives into the modal mount. Regression tests: `tests/git_sync/test_p2_parallel_history_detection.sh` and `tests/git_sync/test_s2_usegitsync.test.js`. |
| 2026-04-19 | **Sync observability** (#389, #390): dual `ahead_main`/`ahead_working` + `behind_main`/`behind_working` in `GET /api/git/status` (fixes P6). New `auto_sync_enabled` and `freeze_schedules_if_sync_failing` columns on `agent_git_config`. Full sync-health feature documented in [git-sync-health.md](git-sync-health.md). |
| 2026-04-18 | **Reset-preserve-state operation** (S3, #384): Added `POST /api/agents/{name}/git/reset-to-main-preserve-state` plus two agent-server primitives (`/api/agent-server/snapshot`, `/api/agent-server/restore` in `routers/snapshot.py`) and a compose routine in `agent_server/routers/git.py`. Recovery path: snapshot allowlist (S4) → `git reset --hard origin/main` → overlay snapshot → commit `Adopt main baseline, preserve state` → `git push --force-with-lease`. Guardrails: 409 `agent_busy` (backend checks activity service), `no_git_config`, `no_remote_main`. Backup always written to `.trinity/backup/<iso-ts>/` before destructive ops. Mirrored unit tests in `tests/unit/test_reset_preserve_state_*.py` plus pure-git regression `tests/git_sync/s3_reset_preserve.sh`. |
| 2026-04-16 | **Per-Agent GitHub PAT** (#347): Added per-agent PAT configuration. Agents can now use their own GitHub PAT instead of the global one. DB column `github_pat_encrypted` in `agent_git_config`, encrypted with AES-256-GCM. 3 new API endpoints (GET/PUT/DELETE), 2 MCP tools, GitPanel.vue settings UI. Helper `get_github_pat_for_agent()` provides fallback logic. |
| 2026-03-26 | **Fix git pull for working branches** (#195): Added `_get_pull_branch()` helper that detects `trinity/*` branches and redirects pull/status to `origin/main`. Fixed `git fetch --dry-run` → `git fetch origin` in status endpoint. Fixed `initialize_git_in_container()` to preserve remote history via `git fetch + reset` instead of `git init + force push`. Tests in `tests/unit/test_git_pull_branch.py`. |
| 2026-02-28 | **Git Branch Support** (GIT-002): Added complete data flow documentation with line numbers. URL syntax (`github:owner/repo@branch`) parses branch in crud.py:102-113. MCP types.ts:29 and agents.ts:201-207 expose `source_branch` parameter. template_service.py:22-41 passes branch to git clone. startup.sh:38-45 uses `-b` flag. Added testing checklist from requirements spec. |
| 2026-02-24 | **Async Docker Operations** (DOCKER-001): `execute_command_in_container()` in docker_service.py now async. All git_service.py calls await this function. `check_git_initialized()` now async. routers/git.py updated to await. |
| 2026-01-30 | **Git pull permission fix**: `POST /{agent_name}/git/pull` changed from `OwnedAgentByName` to `AuthorizedAgentByName` - shared users can now pull from GitHub. Updated Access Control Dependencies, Endpoint Signatures, and Security Considerations sections. |
| 2026-01-23 | **Line number verification**: Updated all line number references to match current implementation. Added GitSyncResult model, delete_agent_git_config function, agent-server endpoint table. Expanded useGitSync composable documentation with reactive state and computed properties. Added database indexes. |
| 2026-01-12 | **Polling interval optimization**: Git status polling changed from 30s to 60s for reduced API load. Added polling behavior documentation to useGitSync composable section. |
| 2026-01-12 | Renamed "Sync" button to "Push" for consistent Pull/Push terminology. Pull button now shows commits behind count when remote has updates. Both buttons use dynamic coloring (active color when action available, gray when up to date). |
| 2025-12-31 | Updated with access control dependencies (`AuthorizedAgentByName`, `OwnedAgentByName`), settings service (`get_github_pat()`), and GitHub service integration. Added line number references. |
| 2025-12-30 | Added conflict resolution with pull/sync strategies and GitConflictModal UI. |
| 2025-12-30 | Added source mode (pull-only) as default. Working branch mode now legacy. |
| 2025-12-06 | Updated agent-server references to modular structure |
| 2025-12-02 | Initial documentation (working branch mode) |
