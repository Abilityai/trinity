#!/bin/bash

echo "Starting Trinity Agent (Secure Mode)..."

# === Guardrails: render runtime config (GUARD-002/003) ===
# Merge the image-baked baseline with the AGENT_GUARDRAILS env var (if set)
# and write the result to /opt/trinity/guardrails-runtime.json as root, 0444.
# The agent user cannot rewrite this file at runtime, so hook rules cannot
# be disabled by the agent itself.
if [ -f /opt/trinity/hooks/write-runtime-config.py ]; then
    sudo -E /usr/bin/python3 /opt/trinity/hooks/write-runtime-config.py || \
        echo "Warning: failed to render guardrails-runtime.json (hooks will fall back to baseline)"
fi

# === Routing env: pin it to this container's own values (trinity-enterprise#1001) ===
# Claude Code applies `env` from the agent-writable user and workspace settings,
# so the endpoint, proxy and TLS-trust names are pinned in a root-owned policy
# drop-in. Written here, before the agent server starts and before anything
# below exports a variable, so the values are the container baseline. On
# failure the image's all-empty pins stay: a proxy set on the container then
# stops applying to Claude Code, which this line names.
if [ -f /opt/trinity/hooks/write-routing-env.py ]; then
    sudo -E /usr/local/bin/python3 -I -S /opt/trinity/hooks/write-routing-env.py || \
        echo "GUARDRAILS: ERROR — could not pin the routing env to this container's values; Claude Code keeps the image's empty pins (trinity-enterprise#1001)"
fi

# === PYTHONPATH: no "the folder I was started in" entry (trinity-enterprise#1637) ===
# An empty entry (a leading, trailing or doubled colon) is the folder a program
# is started in, ahead of the standard library, and the agent's home is written
# to in turns that run no commands. The image's own value has none, but a
# container is not always made from the image's defaults: a recreate builds the
# new environment from the old container's, which carries the value of the
# image it was born on. So it is put right here, before anything is started,
# whatever made the container. After the routing pins above, which take the
# container's values before anything here is exported; the two scripts before
# this line do not import from the start folder (one runs under sudo, which
# drops PYTHONPATH, one isolated). Only empty entries go: a value a template or an
# owner set on purpose keeps every entry it names, in order.
# >>> python-path-start-folder >>>
if [ -n "${PYTHONPATH+set}" ]; then
    _pp_kept=""
    _pp_rest="${PYTHONPATH}:"
    while [ -n "$_pp_rest" ]; do
        _pp_entry="${_pp_rest%%:*}"
        _pp_rest="${_pp_rest#*:}"
        if [ -n "$_pp_entry" ]; then
            _pp_kept="${_pp_kept:+${_pp_kept}:}${_pp_entry}"
        fi
    done
    if [ -n "$_pp_kept" ]; then
        export PYTHONPATH="$_pp_kept"
    else
        unset PYTHONPATH
    fi
    unset _pp_kept _pp_rest _pp_entry
fi
# <<< python-path-start-folder <<<

# === Guardrails: assert the registration is where the agent cannot reach (ent#345) ===
# The hooks are registered in root-owned /etc/claude-code/managed-settings.json,
# outside the agent's HOME and outside the git-synced tree. This checks the two
# properties that make that true, because the failure mode is SILENT: if the file
# is missing or writable, Claude Code simply runs no hooks and every tool call
# proceeds unguarded, with nothing in the log to say so.
#
# It reports and continues rather than refusing to boot: a registration problem
# must not become a fleet outage, and an operator who can see the line can fix it.
# An operator-visible signal on /health is the tracked follow-up — this is the
# loud-in-the-log half, which Vector captures.
GUARDRAIL_SETTINGS=/etc/claude-code/managed-settings.json
if [ ! -f "$GUARDRAIL_SETTINGS" ]; then
    echo "GUARDRAILS: ERROR — $GUARDRAIL_SETTINGS is MISSING; Claude Code will run NO guardrail hooks (ent#345). Rebuild the base image."
elif [ -w "$GUARDRAIL_SETTINGS" ]; then
    # `-w` runs as `developer`, so this is exactly the question that matters:
    # can the guarded agent rewrite its own guardrail registration?
    echo "GUARDRAILS: ERROR — $GUARDRAIL_SETTINGS is WRITABLE by the agent user; the registration is not a boundary (ent#345)."
else
    echo "GUARDRAILS: registration verified — root-owned, read-only, outside the synced tree"
fi

# Retire the legacy in-tree copy (ent#345 × #2036).
#
# The old registration lived at ~/.claude/settings.json, which is on the DURABLE
# home volume — so rebuilding the image does not remove it from an agent that
# already exists. Left there it is two problems: a second hook registration whose
# interaction with the managed one depends on precedence semantics we do not
# control, and a live #2036 leak candidate (it registers absolute /opt/trinity
# paths, so a clone made outside the container has every Bash/Edit refused).
#
# Removed ONLY on an exact content match against a version the image shipped
# there: the SHA-256 of every `hooks/claude-settings.json` ever COPYed to that
# path (GUARD-001, then #887 onward). An agent-authored settings.json, or one an
# operator edited on purpose, differs and is left completely alone. The digest
# list is the whole gate: no parsing, no heuristics, no "looks like ours", and
# it does not move when the managed registration changes (ent#787).
LEGACY_SETTINGS=/home/developer/.claude/settings.json
LEGACY_SETTINGS_SHA256="abb03a5eb55d268f1cca99372697844294cf601cd1decefb611b8729735cc09c d00df36d494cb68f013b86c2051b952226e95777331a5a108ee14aa55976041f"
if [ -f "$LEGACY_SETTINGS" ]; then
    _legacy_sum=$(sha256sum "$LEGACY_SETTINGS" 2>/dev/null | cut -d' ' -f1)
    case " $LEGACY_SETTINGS_SHA256 " in
        *" ${_legacy_sum:-none} "*)
            rm -f "$LEGACY_SETTINGS" && \
                echo "GUARDRAILS: removed the legacy in-tree registration at $LEGACY_SETTINGS (a version the image shipped; ent#345)"
            ;;
    esac
    unset _legacy_sum
fi

# === Scratch space: ensure TMPDIR exists on the home volume (#1098) ===
# /tmp is a 100 MB RAM tmpfs mounted noexec,nosuid — too small and non-exec for
# pip/npm/build scratch (ML wheels hit "No space left on device"). The backend
# sets TMPDIR to a disk-backed, exec-capable path on the home volume; create it
# (idempotent) so tools that honor TMPDIR land there. Runs as `developer`, the
# UID-1000 owner of /home/developer.
AGENT_TMPDIR="${TMPDIR:-/home/developer/.tmp}"
mkdir -p "${AGENT_TMPDIR}" 2>/dev/null && chmod 700 "${AGENT_TMPDIR}" 2>/dev/null || \
    echo "Warning: could not create TMPDIR ${AGENT_TMPDIR}; scratch will fall back to /tmp"
# #4002: the default TMPDIR is platform scratch on the persistent volume; build
# leftovers (pip/npm/CUDA wheels) would otherwise pile up across restarts. Empty
# it here, before the agent server or setup.sh can use it. A custom TMPDIR is
# operator-chosen and may hold data, so it is left alone. `codex` is kept: it is
# the default CODEX_HOME, which holds a ChatGPT-plan `codex login` and the
# thread store `codex exec resume` reads.
if [ "${AGENT_TMPDIR}" = "/home/developer/.tmp" ]; then
    _tmp_n=$(find "${AGENT_TMPDIR}" -mindepth 1 -maxdepth 1 ! -name codex 2>/dev/null | wc -l | tr -d ' ')
    if [ "${_tmp_n:-0}" -gt 0 ]; then
        _tmp_size=$(find "${AGENT_TMPDIR}" -mindepth 1 -maxdepth 1 ! -name codex -exec du -sk {} + 2>/dev/null \
            | awk '{s += $1} END {print s "K"}')
        find "${AGENT_TMPDIR}" -mindepth 1 -maxdepth 1 ! -name codex -exec rm -rf {} + 2>/dev/null || true
        echo "TMPDIR: cleared ${_tmp_n} entries (${_tmp_size:-?}) from ${AGENT_TMPDIR}"
    fi
    unset _tmp_n _tmp_size
else
    echo "TMPDIR: custom ${AGENT_TMPDIR} not cleared"
fi

# ent#123: a per-agent PAT configured AFTER creation is live-injected into the
# workspace .env (#1264) while the baked env stays tokenless until the next
# recreate. An ops-path raw restart re-runs this script with the tokenless
# baked env — without this fallback the origin rewrite below would scrub the
# working credential. Baked env wins when both are set.
# trinity-enterprise#1278: a broker container holds no PAT by design. A
# GITHUB_PAT line left in the workspace .env from before the switch is not
# adopted, or it would come back as GH_TOKEN/GITHUB_TOKEN below.
if [ "${TRINITY_GIT_TOKEN_BROKER:-}" = "1" ] && [ -f /home/developer/.env ]; then
    # The platform PAT a rotation wrote here before the switch would otherwise
    # reach every turn (the agent server re-reads .env per spawn) and the
    # credential helper's fallback. The file is on the workspace volume, so
    # no recreate removes it.
    if grep -q -E '^[[:space:]]*(GITHUB_PAT|GH_TOKEN|GITHUB_TOKEN)=' /home/developer/.env; then
        _ENV_TMP=$(mktemp /home/developer/.env.XXXXXX) && \
            { grep -v -E '^[[:space:]]*(GITHUB_PAT|GH_TOKEN|GITHUB_TOKEN)=' /home/developer/.env > "${_ENV_TMP}" || true; } && \
            chmod 600 "${_ENV_TMP}" && mv "${_ENV_TMP}" /home/developer/.env && \
            echo "Broker mode: removed stale GitHub token lines from workspace .env"
        unset _ENV_TMP
    fi
fi
if [ -z "${GITHUB_PAT}" ] && [ "${TRINITY_GIT_TOKEN_BROKER:-}" != "1" ] && [ -f /home/developer/.env ]; then
    _ENV_PAT=$(grep -m1 '^GITHUB_PAT=' /home/developer/.env | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '\r')
    if [ -n "${_ENV_PAT}" ]; then
        echo "Using GITHUB_PAT from workspace .env (live-injected, not yet baked)"
        export GITHUB_PAT="${_ENV_PAT}"
    fi
    unset _ENV_PAT
fi

# #1574: the managed PAT authenticates git (via the origin URL) AND the `gh` CLI
# + REST API, which read GH_TOKEN/GITHUB_TOKEN. Export them from GITHUB_PAT so
# every child process (agent server, terminal shells) auto-authenticates. Gated on
# a resolved PAT — never an empty token that makes `gh` look logged-in but broken.
# (Older baked images set only GITHUB_PAT; this belt covers them without recreate.)
if [ -n "${GITHUB_PAT}" ]; then
    export GH_TOKEN="${GITHUB_PAT}"
    export GITHUB_TOKEN="${GITHUB_PAT}"
fi

# === Stale git lock reap (#1595, announced #2742) ===
# A SIGKILLed git process (orphan-sweep kill, container recreation mid-op)
# leaves lock litter that silently wedges every later git op — a stale
# index.lock froze agents for 12 days producing fake $0 successes. At
# container start no git process is running, so any lock under .git is
# definitionally stale.
#
# #2742: container start is the ONLY context in which "no process holds this
# lock" is provable for free (the PID namespace is empty), which is why the
# repair lives here and NOT in the running container — an unlink from a live
# container races git's own rename-by-path and can promote another git's
# in-flight file onto .git/index, a permanent 0-byte-index wedge that nothing
# in Trinity clears. What was missing was only the OBSERVABLE half: this block
# was `rm -f`, silent whether or not it removed anything, so the one moment the
# platform reliably heals a wedge produced no evidence that it had. It now
# tests-then-removes, says what it cleared (Vector captures the line), and drops
# a marker the agent server folds into sync-state.last_lock_recovery.
if [ -d /home/developer/.git ]; then
    TRINITY_REAPED_LOCKS=""
    for _lock in /home/developer/.git/index.lock \
                 /home/developer/.git/gc.pid \
                 /home/developer/.git/objects/maintenance.lock; do
        if [ -e "${_lock}" ]; then
            rm -f "${_lock}" 2>/dev/null || true
            echo "[startup] reaped stale git lock at container start: ${_lock}"
            TRINITY_REAPED_LOCKS="${TRINITY_REAPED_LOCKS}${TRINITY_REAPED_LOCKS:+,}$(basename "${_lock}")"
        fi
    done

    # Linked worktrees and submodules keep their own index under
    # .git/worktrees/<name>/ and .git/modules/<name>/ (#2742). A lock there is
    # reached by neither the ref/reflog find below nor the per-cycle reaper, so
    # before this a submodule wedge survived every restart.
    for _sub in /home/developer/.git/modules /home/developer/.git/worktrees; do
        if [ -d "${_sub}" ]; then
            _sub_locks=$(find "${_sub}" -name "index.lock" -type f 2>/dev/null | wc -l | tr -d ' ')
            if [ "${_sub_locks:-0}" -gt 0 ]; then
                find "${_sub}" -name "index.lock" -type f -delete 2>/dev/null || true
                echo "[startup] reaped ${_sub_locks} stale index.lock under ${_sub}"
                TRINITY_REAPED_LOCKS="${TRINITY_REAPED_LOCKS}${TRINITY_REAPED_LOCKS:+,}index.lock"
            fi
        fi
    done

    _ref_locks=$(find /home/developer/.git/refs /home/developer/.git/logs \
        -name "*.lock" -type f 2>/dev/null | wc -l | tr -d ' ')
    if [ "${_ref_locks:-0}" -gt 0 ]; then
        find /home/developer/.git/refs /home/developer/.git/logs \
            -name "*.lock" -type f -delete 2>/dev/null || true
        echo "[startup] reaped ${_ref_locks} stale ref/reflog lock(s) at container start"
    fi

    # The marker is what carries the event off this container. The agent server
    # folds it into sync-state.last_lock_recovery on the next status read, the
    # backend poller logs it once, and an operator can finally see that a wedge
    # existed and was cleared — instead of a silent `rm -f` and an agent whose
    # commits mysteriously started working again.
    if [ -n "${TRINITY_REAPED_LOCKS}" ]; then
        mkdir -p /home/developer/.trinity 2>/dev/null || true
        printf '{"at": "%s", "locks": "%s"}\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${TRINITY_REAPED_LOCKS}" \
            > /home/developer/.trinity/lock-recovery.json 2>/dev/null || true
        echo "[startup] recorded git lock recovery: ${TRINITY_REAPED_LOCKS}"
    fi
fi

# === npx cache vs the image's Node major (#3886) ===
# The Node runtime is in the image, but the npx cache (~/.npm/_npx) is on the
# persistent home volume. A recreate onto a new Node major keeps every package
# npx cached under the old one, and npx reuses a cached tree without
# rebuilding it — so an MCP server with a native addon (better-sqlite3 and the
# like) dies with "compiled against a different Node.js version
# (NODE_MODULE_VERSION ...)" on its first launch. The cache is re-fetchable by
# definition, so on a major change it is dropped and npx rebuilds for this
# runtime. A volume with a cache but no stamp predates the stamp, i.e. it was
# populated under an unknown (pre-#3886: Node 20) major, and is treated as a
# change. Project node_modules are the agent's own files and are left alone.
# >>> node-major-npx-cache
_node_major="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || true)"
if [ -n "${_node_major}" ]; then
    _node_stamp=/home/developer/.trinity/node-major
    _prev_major="$(cat "${_node_stamp}" 2>/dev/null || true)"
    if [ "${_prev_major}" != "${_node_major}" ] && [ -d /home/developer/.npm/_npx ]; then
        rm -rf /home/developer/.npm/_npx 2>/dev/null || true
        echo "[startup] Node major changed (${_prev_major:-unknown} -> ${_node_major}): cleared the npx cache so npx-launched MCP servers rebuild native addons; run 'npm rebuild' in any project node_modules that has them"
    fi
    mkdir -p /home/developer/.trinity 2>/dev/null || true
    printf '%s\n' "${_node_major}" > "${_node_stamp}" 2>/dev/null || true
fi
# <<< node-major-npx-cache

# Initialize from GitHub repository if specified.
# ent#123: the gate is REPO-only — a tokenless agent (anonymous public
# template) clones without credentials, mirroring the credential-less
# fork-to-own UPSTREAM_URL. GIT_TERMINAL_PROMPT=0 makes any auth challenge
# (private repo, repo gone private later) a deterministic fail-fast
# "could not read Username" instead of a hang on a prompt.
# trinity-enterprise#1770: this block's git runs no hook, wherever the
# repository's configuration points; `-c` outranks every config file. Only this
# script's own git: the function is removed after the block.
git() { command git -c core.hooksPath=/dev/null "$@"; }
if [ -n "${GITHUB_REPO}" ]; then
    echo "Initializing agent from GitHub repository: ${GITHUB_REPO}"
    cd /home/developer || exit 1
    export GIT_TERMINAL_PROMPT=0

    # Clone the repository — PAT-authenticated when a token is present,
    # anonymous (read-only public) otherwise.
    # TRINITY_GIT_BASE_URL defaults to https://github.com; overridable for
    # self-hosted gitea / GHES / dev harnesses.
    GIT_BASE_URL="${TRINITY_GIT_BASE_URL:-https://github.com}"
    GIT_BASE_URL="${GIT_BASE_URL%/}"
    GIT_HOST_PATH="${GIT_BASE_URL#*://}"
    GIT_SCHEME="${GIT_BASE_URL%%://*}"
    # ent#615: ONE form, and it carries no credential. The PAT-bearing userinfo
    # branch that used to sit here is what put the platform token in
    # `.git/config` on the workspace volume and — because git expands the
    # stored URL into `git-remote-https`'s argv — in the process table on every
    # fetch and push, from where `ps` -> the orphan sweep's reaped-cmdline log
    # -> Vector -> the logs API carried it into another agent's context.
    # The credential now arrives per operation from the `trinity` credential
    # helper, which git speaks to over stdin (see
    # /usr/local/bin/git-credential-trinity).
    CLONE_URL="${GIT_SCHEME}://${GIT_HOST_PATH}/${GITHUB_REPO}.git"
    GIT_HOSTPORT="${GIT_HOST_PATH%%/*}"

    # Does anything resolve a credential for our origin? EXIT CODE only:
    # `git credential fill` PRINTS the credential on stdout, and this script's
    # output is the container log.
    credential_resolves() {
        # trinity-enterprise#1278: broker mode is credentialed by definition.
        # Answered without a network call: the backend may not be reachable
        # yet at boot, and a "no" here blackholes the push remote.
        [ "${TRINITY_GIT_TOKEN_BROKER:-}" = "1" ] && return 0
        [ -x /usr/local/bin/git-credential-trinity ] || return 1
        printf 'protocol=%s\nhost=%s\n\n' "${GIT_SCHEME}" "${GIT_HOSTPORT}" \
            | git credential fill >/dev/null 2>&1
    }

    # ent#615/CRIT-2: NEVER strip a credential we have not already replaced.
    #
    # This rewrite used to be unconditional, which was safe only while the
    # replacement URL also carried a token. It no longer does, and one class of
    # agent has its ONLY credential inside that URL: `POST /{agent}/git/initialize`
    # writes an `agent_git_config` row and pushes with the resolved — often
    # global — platform PAT, but bakes no git env, persists no per-agent row and
    # writes no `.env`. For that agent an unconditional rewrite is not a scrub,
    # it is destruction of its last credential, at container start, before any
    # backend sweep could harvest it.
    retemplate_origin() {
        _current=$(git remote get-url origin 2>/dev/null || echo "")
        case "${_current}" in
            *://*@*)
                if [ -n "${GITHUB_PAT}" ] || credential_resolves; then
                    git remote set-url origin "${CLONE_URL}"
                else
                    echo "TRINITY_GIT_CREDENTIAL_PRESERVED: origin carries the only credential this agent has - leaving the URL in place (ent#615)"
                fi
                ;;
            *)
                # No userinfo to lose: always safe, and this is the ent#123
                # tokenless path unchanged.
                git remote set-url origin "${CLONE_URL}" 2>/dev/null || \
                    git remote add origin "${CLONE_URL}" 2>/dev/null || true
                ;;
        esac
    }

    # ent#123: tokenless agents are pull-only. Blackhole the push URL so ANY
    # in-container `git push` (Claude turns, gh, skills) fails immediately
    # with a self-describing error instead of a cryptic anonymous-auth
    # failure an LLM will retry-loop on. With a PAT, clear any leftover
    # blackhole so a token added later restores pushes.
    # ent#615 widened the gate from `GITHUB_PAT` to "a credential resolves".
    # Deliberate and narrow: `credential_resolves` is true for exactly the
    # sources the helper reads — `.env`, baked env, and the ent#615 harvest
    # file, which only ever exists for an agent whose own remote URL already
    # carried a push credential. An ent#123 tokenless agent resolves nothing
    # and stays blackholed, which is the behaviour this function exists for.
    # Writing `GITHUB_PAT` itself would have been a GRANT (startup.sh exports
    # it as GH_TOKEN/GITHUB_TOKEN, authenticating the whole `gh` CLI and REST
    # API) — which is why the harvest does not.
    configure_push_remote() {
        if [ -n "${GITHUB_PAT}" ] || credential_resolves; then
            git config --unset remote.origin.pushurl 2>/dev/null || true
        else
            git remote set-url --push origin \
                "no-write-credentials--this-agent-is-read-only--fork-to-own-or-add-a-github-token-to-push" \
                2>/dev/null || true
        fi
    }

    # Check if GIT_SYNC_ENABLED - if so, keep .git directory for bidirectional sync
    if [ "${GIT_SYNC_ENABLED}" = "true" ]; then
        # Check if repo is already cloned (persistent volume has existing .git)
        if [ -d "/home/developer/.git" ]; then
            # GIT-002: On restart, preserve the current branch state
            # The .git directory persists on the volume, so current branch (in .git/HEAD) is retained
            # We only fetch to update remote refs - no checkout, no branch change
            echo "Repository already exists on persistent volume - skipping clone"
            echo "Running git fetch to sync with remote..."
            cd /home/developer || exit 1
            CURRENT_BRANCH=$(git branch --show-current 2>/dev/null || echo "unknown")
            echo "Current branch: ${CURRENT_BRANCH} (preserved from previous run)"
            # ent#615: conditional, per `retemplate_origin` above. A stale
            # embedded token IS scrubbed on every restart — but only once
            # something else can authenticate, so an agent whose origin URL is
            # its only credential is never stranded.
            retemplate_origin
            configure_push_remote
            # trinity-enterprise#93: keep the credential-less upstream remote
            # (template source) in place across restarts — self-healing if it
            # was removed.
            if [ -n "${GIT_UPSTREAM_REPO}" ]; then
                UPSTREAM_URL="${GIT_SCHEME}://${GIT_HOST_PATH}/${GIT_UPSTREAM_REPO}.git"
                git remote set-url upstream "${UPSTREAM_URL}" 2>/dev/null || \
                    git remote add upstream "${UPSTREAM_URL}" 2>/dev/null || \
                    echo "Note: could not add upstream remote"
            fi
            git fetch origin 2>&1 || echo "Note: Could not fetch from remote"

            # #1439: .git exists ⇒ a prior clone succeeded; clear any stale
            # failure marker so health doesn't report a recovered agent unhealthy.
            rm -f /home/developer/.git-clone-status 2>/dev/null || true

            echo "Existing repository ready with persisted files"
        else
            echo "Git sync enabled - cloning with full history for bidirectional sync"
            echo "Cloning repository..."

            # #1439: clone into a temp dir on the DISK-BACKED home volume, then
            # MERGE into /home/developer — never `git clone` straight into the
            # live home dir. The home dir is populated concurrently at container
            # start (async named-volume-from-image copy), so a clone into it
            # intermittently races that writer, sees a non-empty dir, and aborts
            # (exit 128) → a silent empty agent. A temp subdir the base image
            # never ships is guaranteed empty (writer-immune) and same-filesystem
            # (fast merge). NOT /tmp: it is a 512 MB RAM tmpfs (#1098), too small
            # for a full-history clone of a large repo.
            CLONE_TMP="/home/developer/.trinity-clone-tmp"
            rm -rf "${CLONE_TMP}" 2>/dev/null || true  # clear any leftover from a prior partial boot

            # GIT-002: Clone the target branch if specified (source mode)
            CLONE_BRANCH="${GIT_SOURCE_BRANCH:-main}"
            if [ "${GIT_SOURCE_MODE}" = "true" ] && [ -n "${CLONE_BRANCH}" ]; then
                echo "Cloning branch: ${CLONE_BRANCH}"
                CLONE_CMD="git clone -b ${CLONE_BRANCH} ${CLONE_URL} ${CLONE_TMP}"
            else
                CLONE_CMD="git clone ${CLONE_URL} ${CLONE_TMP}"
            fi

            # Capture clone output for error reporting (#218)
            CLONE_OUTPUT=$(eval "${CLONE_CMD}" 2>&1)
            CLONE_EXIT=$?
            if [ $CLONE_EXIT -eq 0 ]; then
            echo "Repository cloned successfully with git history"

            # #1439: merge the clone (incl .git) into /home/developer. A tar-pipe
            # is a true recursive MERGE: file collisions overwrite, dir collisions
            # (e.g. .claude) merge in place — mv would fail "Directory not empty"
            # and cp -r would nest a colliding dir. Base-image dotfiles already in
            # place (.local pip cache, .ssh, mcp-servers) are left untouched
            # (gitignored, never committed); .git will not collide (image ships none).
            ( cd "${CLONE_TMP}" && tar cf - . ) | ( cd /home/developer && tar xf - )
            rm -rf "${CLONE_TMP}" 2>/dev/null || true

            cd /home/developer || exit 1

            # Configure git user for commits
            git config user.email "trinity-agent@ability.ai"
            git config user.name "Trinity Agent (${AGENT_NAME:-unknown})"

            # SOURCE MODE: Track the source branch directly (unidirectional pull only)
            # This is for agents that pull updates from GitHub but don't push back
            if [ "${GIT_SOURCE_MODE}" = "true" ]; then
                SOURCE_BRANCH="${GIT_SOURCE_BRANCH:-main}"
                echo "Source mode enabled - tracking branch: ${SOURCE_BRANCH}"

                # Checkout the source branch
                git checkout "${SOURCE_BRANCH}" 2>&1 || git checkout -b "${SOURCE_BRANCH}" "origin/${SOURCE_BRANCH}" 2>&1 || echo "Warning: Could not checkout ${SOURCE_BRANCH}"

                # Set up tracking for pull operations
                git branch --set-upstream-to="origin/${SOURCE_BRANCH}" "${SOURCE_BRANCH}" 2>&1 || true

                echo "Source mode ready - pull updates with 'git pull'"

            # LEGACY WORKING BRANCH MODE: Create unique working branch for bidirectional sync
            elif [ -n "${GIT_WORKING_BRANCH}" ]; then
                echo "Creating working branch: ${GIT_WORKING_BRANCH}"

                # Check if branch exists on remote
                if git ls-remote --heads origin "${GIT_WORKING_BRANCH}" | grep -q "${GIT_WORKING_BRANCH}"; then
                    echo "Branch exists on remote, checking out..."
                    git checkout "${GIT_WORKING_BRANCH}" || git checkout -b "${GIT_WORKING_BRANCH}" origin/main
                else
                    echo "Creating new branch from main..."
                    git checkout -b "${GIT_WORKING_BRANCH}"
                    # Push the new branch to establish tracking
                    git push -u origin "${GIT_WORKING_BRANCH}" 2>&1 || echo "Note: Could not push new branch (will push on first sync)"
                fi

                echo "Working branch '${GIT_WORKING_BRANCH}' ready"
            fi

            # Store the git remote URL. ent#615: credential-less for every
            # agent; blackholed push for tokenless ones (ent#123). A fresh
            # clone has no userinfo to lose, so this is a no-op rewrite.
            retemplate_origin
            configure_push_remote

            # trinity-enterprise#93: fork-to-own agents track the template
            # they were copied from as `upstream` (credential-less — the
            # template is public; read-only by construction) so
            # `git pull upstream <branch>` adopts template improvements.
            if [ -n "${GIT_UPSTREAM_REPO}" ]; then
                UPSTREAM_URL="${GIT_SCHEME}://${GIT_HOST_PATH}/${GIT_UPSTREAM_REPO}.git"
                git remote set-url upstream "${UPSTREAM_URL}" 2>/dev/null || \
                    git remote add upstream "${UPSTREAM_URL}" 2>/dev/null || \
                    echo "Note: could not add upstream remote"
            fi

            # #1439: .local (base-image pip cache) is untouched — the merge never
            # removes it — so no backup/restore is needed (the old rm-then-clone
            # required it). This also drops a copy of a potentially-large .local
            # onto the 512 MB /tmp tmpfs.

            # #953: do NOT touch .gitignore from startup.sh. The canonical
            # pattern list lives in `_GITIGNORE_PATTERNS`
            # (src/backend/services/git_service.py) and is applied by
            # `_build_gitignore_merge_command` on first Trinity-orchestrated
            # init/push. The old shell-level append produced `M .gitignore`
            # against `origin/main` whenever the cloned template's
            # `.gitignore` already (correctly) contained the patterns —
            # because the unanchored/anchored greps gave false negatives on
            # trailing whitespace, CRLF, or missing newline-terminator.

            # #1439: clear any stale failure marker from a prior boot's failed
            # clone so a recovered agent stops reporting unhealthy (health treats
            # a lingering .git-clone-status=failed as an identity-clone failure).
            rm -f /home/developer/.git-clone-status 2>/dev/null || true

            echo "Git sync initialization complete"
            else
                echo "=========================================="
                echo "ERROR: Failed to clone GitHub repository: ${GITHUB_REPO}"
                echo "Exit code: ${CLONE_EXIT}"
                # Sanitize output to avoid leaking PAT in logs
                # shellcheck disable=SC2001  # regex char-class [^@]; ${//} glob can't express it
                echo "Clone output: $(echo "${CLONE_OUTPUT}" | sed "s|oauth2:[^@]*@|oauth2:***@|g")"
                echo "=========================================="
                echo "Possible causes:"
                echo "  - GitHub PAT does not have access to this repository"
                echo "  - Repository is private and no GitHub token is configured"
                echo "  - Repository does not exist"
                echo "  - Branch '${CLONE_BRANCH}' does not exist"
                echo "  - Network connectivity issue"
                echo "=========================================="
                # Write status file for backend to check
                echo "{\"status\":\"failed\",\"error\":\"clone_failed\",\"repo\":\"${GITHUB_REPO}\",\"branch\":\"${CLONE_BRANCH}\"}" > /home/developer/.git-clone-status
                # #1439: remove the partial/failed temp clone so it can't break
                # the next boot's clone or leave a PAT-bearing .git/config behind.
                # (.local is untouched — the merge never removed it.)
                rm -rf "${CLONE_TMP}" 2>/dev/null || true
            fi
        fi
    else
        # Original behavior: shallow clone without .git for non-sync agents
        # Check if initialization marker exists (persistent volume already has files)
        if [ -f "/home/developer/.trinity-initialized" ]; then
            echo "Agent workspace already initialized on persistent volume - preserving user files"
        else
            echo "Git sync disabled - using shallow clone without git history"

        # Clone into a temp directory first
        # GIT-002: Support cloning specific branch for shallow clone
        CLONE_BRANCH="${GIT_SOURCE_BRANCH:-main}"
        if [ -n "${CLONE_BRANCH}" ] && [ "${CLONE_BRANCH}" != "main" ]; then
            echo "Cloning branch: ${CLONE_BRANCH}"
            SHALLOW_CLONE_CMD="git clone --depth 1 -b ${CLONE_BRANCH} ${CLONE_URL} /tmp/repo-clone"
        else
            SHALLOW_CLONE_CMD="git clone --depth 1 ${CLONE_URL} /tmp/repo-clone"
        fi

        SHALLOW_OUTPUT=$(eval "${SHALLOW_CLONE_CMD}" 2>&1)
        SHALLOW_EXIT=$?
        if [ $SHALLOW_EXIT -eq 0 ]; then
            echo "Repository cloned successfully"

            # Copy all files from the cloned repo to the working directory
            # Using rsync-like behavior with cp
            # Copy everything except .git directory. Absolute paths via find
            # -print0 / read -d '' so odd filenames can't word-split (SC2010/SC2045).
            find /tmp/repo-clone -mindepth 1 -maxdepth 1 ! -name '.git' -print0 |
                while IFS= read -r -d '' item; do
                    echo "Copying $(basename "${item}")..."
                    cp -r "${item}" /home/developer/ 2>/dev/null || true
                done

            # Clean up the clone
            rm -rf /tmp/repo-clone

            cd /home/developer || exit 1

            # Create initialization marker to prevent re-cloning on restart
            touch /home/developer/.trinity-initialized

            # #1439: clear any stale failure marker from a prior failed clone.
            rm -f /home/developer/.git-clone-status 2>/dev/null || true

            echo "GitHub repository initialization complete"
        else
            echo "=========================================="
            echo "ERROR: Failed to clone GitHub repository: ${GITHUB_REPO}"
            echo "Exit code: ${SHALLOW_EXIT}"
            # shellcheck disable=SC2001  # regex char-class [^@]; ${//} glob can't express it
            echo "Clone output: $(echo "${SHALLOW_OUTPUT}" | sed "s|oauth2:[^@]*@|oauth2:***@|g")"
            echo "=========================================="
            echo "Possible causes:"
            echo "  - GitHub PAT does not have access to this repository"
            echo "  - Repository is private and no GitHub token is configured"
            echo "  - Repository does not exist"
            echo "  - Branch '${CLONE_BRANCH}' does not exist"
            echo "=========================================="
            echo "{\"status\":\"failed\",\"error\":\"clone_failed\",\"repo\":\"${GITHUB_REPO}\",\"branch\":\"${CLONE_BRANCH}\"}" > /home/developer/.git-clone-status
        fi
        fi
    fi

# Initialize from local template if specified (fallback)
elif [ -n "${TEMPLATE_NAME}" ] && [ -d "/template" ]; then
    echo "Initializing agent from local template: ${TEMPLATE_NAME}"
    cd /home/developer || exit 1

    # Check if workspace is already initialized (persistent volume has files from previous start)
    if [ -f "/home/developer/.trinity-initialized" ]; then
        echo "Agent workspace already initialized on persistent volume - preserving user files"
    else
        # Copy ALL template files to workspace (including template.yaml - it's a required Trinity file)
        # This ensures custom directories (src/, lib/, docs/, etc.) are included
        echo "Copying template files..."
        find /template -mindepth 1 -maxdepth 1 -print0 |
            while IFS= read -r -d '' item; do
                echo "  Copying $(basename "${item}")..."
                cp -r "${item}" /home/developer/ 2>/dev/null || true
            done
        cd /home/developer || exit 1

        # Make scripts executable if present
        if [ -d "/home/developer/scripts" ]; then
            chmod +x scripts/*.sh 2>/dev/null || true
            chmod +x scripts/*.py 2>/dev/null || true
        fi

        # Create initialization marker to prevent re-copying on restart
        touch /home/developer/.trinity-initialized

        echo "Template initialization complete"
    fi
fi
unset -f git

# NOTE: Trinity platform instructions are injected at runtime via --append-system-prompt
# on every Claude Code invocation (Issue #136). No file-based injection needed.

# Copy generated credential files (with real values, generated by backend)
if [ -d "/generated-creds" ]; then
    echo "Copying generated credential files..."
    cd /home/developer || exit 1

    # Copy .mcp.json with real credentials
    if [ -f "/generated-creds/.mcp.json" ]; then
        echo "  Copying .mcp.json (with credentials)..."
        cp /generated-creds/.mcp.json . 2>/dev/null || true
    fi

    # Seed .env only: credential injection updates the workspace after creation.
    # Restarting must not replace those values (or an intentionally empty file)
    # with the template seed. No-clobber also leaves existing symlinks untouched.
    if [ -f "/generated-creds/.env" ]; then
        echo "  Seeding .env if absent..."
        cp -n /generated-creds/.env . 2>/dev/null || true
    fi

    # Copy any other generated config files (preserving directory structure)
    find /generated-creds -type f ! -name ".mcp.json" ! -name ".env" -print0 2>/dev/null |
        while IFS= read -r -d '' file; do
        # Get relative path from /generated-creds
        rel_path="${file#/generated-creds/}"

        # Skip credential-files directory (handled separately below)
        if [[ "$rel_path" == credential-files/* ]]; then
            continue
        fi

        target_dir=$(dirname "$rel_path")

        if [ "$target_dir" != "." ]; then
            mkdir -p "/home/developer/$target_dir"
        fi

        echo "  Copying $rel_path..."
        cp "$file" "/home/developer/$rel_path" 2>/dev/null || true
    done

    # Copy credential files from credential-files/ subdirectory
    # These are file-type credentials (e.g., service account JSON files)
    # The path structure inside credential-files/ maps to the target path in /home/developer/
    if [ -d "/generated-creds/credential-files" ]; then
        echo "Copying credential files..."
        find /generated-creds/credential-files -type f -print0 2>/dev/null |
            while IFS= read -r -d '' file; do
            # Get path relative to credential-files/
            rel_path="${file#/generated-creds/credential-files/}"
            target_dir=$(dirname "$rel_path")

            if [ "$target_dir" != "." ]; then
                mkdir -p "/home/developer/$target_dir"
            fi

            echo "  Copying credential file: $rel_path"
            cp "$file" "/home/developer/$rel_path" 2>/dev/null || true
            # Set restrictive permissions on credential files
            chmod 600 "/home/developer/$rel_path" 2>/dev/null || true
        done
    fi

    echo "Credential files copied"
fi

# === Codex runtime setup (#1187) ===
# Codex is the third agent runtime. Two Codex-specific quirks are fixed here:
#  1. Identity: Codex reads AGENTS.md (NOT CLAUDE.md). Mirror the agent's
#     instructions so a Codex agent gets the same platform identity Claude does
#     (the per-turn system prompt is additionally prepended by codex_runtime.py).
#  2. CODEX_HOME defaults to ~/.codex — inside the git-tracked repo, which would
#     dirty auto-sync. Relocate it onto the disk-backed scratch dir (#1098).
# NOTE: startup.sh must NOT write to .gitignore (#953) — the canonical list
# (`_GITIGNORE_PATTERNS` in src/backend/services/git_service.py, applied on git
# init/push by `_build_gitignore_merge_command`) carries `.tmp/`, so the
# relocated CODEX_HOME under $TMPDIR is excluded from git without a shell write.
# The AGENTS.md mirror is SHARED by every runtime that reads AGENTS.md as its
# instruction file — Codex and OpenCode both do — so it lives outside the
# per-runtime guards. Matched on the lowercased value (#1187 casing trap).
_agent_runtime_lc="$(printf '%s' "${AGENT_RUNTIME:-}" | tr '[:upper:]' '[:lower:]')"
case "$_agent_runtime_lc" in
  codex|opencode)
    # A REFRESHED COPY with a provenance record (Abilityai/lilu#627). Upstream's
    # one-time `cp` froze the identity at first boot; lilu#257 made it a
    # symlink, but ent#819 forbids the platform creating any link in an agent
    # home. So: a plain copy, refreshed here and again at the start of every
    # Codex/OpenCode turn (agent_server/services/agents_md_mirror.py, which
    # applies the same rule and reads the same record).
    #
    # A regular AGENTS.md is either our copy or one the template author wrote.
    # The record (sha256 of the last copy WE wrote) tells them apart:
    #   * absent, or a leftover lilu#257 symlink     -> copy
    #   * byte-identical to CLAUDE.md                -> ours, current
    #   * sha256 matches the record                  -> our stale copy, refresh
    #   * anything else                              -> authored, left alone
    _agents_md_record="${AGENT_TMPDIR}/agents-md.sha256"
    if [ -f "/home/developer/CLAUDE.md" ] && [ ! -L "/home/developer/CLAUDE.md" ]; then
        _claude_sha="$(sha256sum /home/developer/CLAUDE.md | cut -d' ' -f1)"
        _agents_ours=0
        if [ -L "/home/developer/AGENTS.md" ] || [ ! -e "/home/developer/AGENTS.md" ]; then
            _agents_ours=1
        elif cmp -s /home/developer/CLAUDE.md /home/developer/AGENTS.md; then
            _agents_ours=1
        elif [ -f "$_agents_md_record" ] && \
             [ "$(sha256sum /home/developer/AGENTS.md | cut -d' ' -f1)" = "$(tr -d '[:space:]' < "$_agents_md_record")" ]; then
            _agents_ours=1
        fi
        if [ "$_agents_ours" = 1 ]; then
            rm -f /home/developer/AGENTS.md 2>/dev/null
            if cp /home/developer/CLAUDE.md /home/developer/AGENTS.md 2>/dev/null; then
                mkdir -p "${AGENT_TMPDIR}" 2>/dev/null
                printf '%s\n' "$_claude_sha" > "$_agents_md_record" 2>/dev/null || true
                echo "  Mirrored CLAUDE.md -> AGENTS.md for Codex/OpenCode"
            else
                echo "  Warning: could not create AGENTS.md"
            fi
        else
            echo "  Warning: AGENTS.md is a regular file Trinity did not write (it differs" \
                 "from CLAUDE.md and from the last mirror) — leaving it alone. Codex and" \
                 "OpenCode read AGENTS.md, so this agent identity will NOT track CLAUDE.md." \
                 "Delete AGENTS.md to adopt the mirror."
        fi
    fi
    ;;
esac

if [ "${AGENT_RUNTIME}" = "codex" ]; then
    echo "Configuring Codex runtime..."

    CODEX_HOME_DIR="${CODEX_HOME:-${AGENT_TMPDIR}/codex}"
    mkdir -p "${CODEX_HOME_DIR}" 2>/dev/null && chmod 700 "${CODEX_HOME_DIR}" 2>/dev/null || \
        echo "  Warning: could not create CODEX_HOME ${CODEX_HOME_DIR}"
fi

# === OpenCode runtime setup (Abilityai/lilu#257) ===
# Matched on the LOWERCASED runtime value. The Codex block above compares
# `"${AGENT_RUNTIME}" = "codex"` literally, which is safe only because
# crud.py lowercases before writing the env var — a single backend change away
# from silently skipping the whole block (#1187 casing trap). This one does not
# depend on that (_agent_runtime_lc is derived above, before the mirror block).
if [ "$_agent_runtime_lc" = "opencode" ]; then
    echo "Configuring OpenCode runtime..."

    # XDG relocation (verified working against v1.18.32): opencode.db, logs,
    # snapshots, the models.json cache and the config tree all follow these.
    # Left under $HOME they would land inside the git-tracked workspace and
    # dirty auto-sync on every turn. $AGENT_TMPDIR is the disk-backed scratch
    # dir (#1098), already covered by the canonical gitignore's `.tmp/` — so
    # startup.sh still writes no .gitignore (#953).
    #
    # $HOME itself is deliberately UNCHANGED: the `.claude/skills` scan and the
    # `~/.claude/CLAUDE.md` read both resolve through it, and relocating HOME
    # to make one CLI tidy would blind the platform to the agent's own skills.
    OPENCODE_ROOT="${AGENT_TMPDIR}/opencode"
    export XDG_DATA_HOME="${OPENCODE_ROOT}/data"
    export XDG_CONFIG_HOME="${OPENCODE_ROOT}/config"
    export XDG_CACHE_HOME="${OPENCODE_ROOT}/cache"
    export XDG_STATE_HOME="${OPENCODE_ROOT}/state"
    OPENCODE_CONFIG_DIR="${XDG_CONFIG_HOME}/opencode"
    mkdir -p "${XDG_DATA_HOME}" "${OPENCODE_CONFIG_DIR}" "${XDG_CACHE_HOME}" \
             "${XDG_STATE_HOME}" 2>/dev/null || \
        echo "  Warning: could not create OpenCode XDG dirs under ${OPENCODE_ROOT}"
    chmod 700 "${OPENCODE_ROOT}" 2>/dev/null || true

    # Nothing here may reach the network at turn time. autoupdate off keeps the
    # pinned binary pinned; the LSP download and the default plugin set are
    # both cold-start npm/HTTP fetches; `share: disabled` stops a turn from
    # being publishable to opencode's hosted share service. Env AND config,
    # because the env vars cover the paths the config file does not.
    export OPENCODE_DISABLE_AUTOUPDATE=1
    export OPENCODE_DISABLE_LSP_DOWNLOAD=1
    export OPENCODE_DISABLE_DEFAULT_PLUGINS=1

    # Generated, not shipped, and written only if absent. No turn reads what
    # is added to it: each turn builds its own config, and names the keys this
    # file adds in its execution log (trinity-enterprise#1385).
    #
    # The Ollama / OpenAI-compatible provider block is deliberately NOT written
    # here. It is computed per turn by
    # `agent_server/services/opencode_provider.py` from
    # OPENCODE_OLLAMA_BASE_URL + the turn's model, because the agent's .env is
    # re-read at every spawn (#1999): a block baked once at boot would be stale
    # from the operator's first change onward, and nothing inside the container
    # should ever need hand-editing to point an agent at a different DGX. The
    # address itself comes from the container env, never from .env
    # (trinity-enterprise#1385).
    # A provider block placed in THIS file is ignored; providers are declared
    # through the agent's environment.
    if [ ! -f "${OPENCODE_CONFIG_DIR}/opencode.json" ]; then
        cat > "${OPENCODE_CONFIG_DIR}/opencode.json" <<'OPENCODE_JSON'
{
  "$schema": "https://opencode.ai/config.json",
  "share": "disabled",
  "autoupdate": false
}
OPENCODE_JSON
        echo "  Wrote ${OPENCODE_CONFIG_DIR}/opencode.json (privacy defaults)"
    fi

    # The image pre-seeds the provider npm packages into /opt/trinity/opencode
    # because OpenCode installs them at RUNTIME into
    # $XDG_CONFIG_HOME/opencode/node_modules — a live npm-registry dependency
    # on every cold container, and an air-gap failure. Copy, don't link:
    # ent#819 forbids the platform creating links in the agent home
    # (Abilityai/lilu#627). Measured: ~21 MB, well under a second.
    if [ -d /opt/trinity/opencode/node_modules ] && \
       [ ! -e "${OPENCODE_CONFIG_DIR}/node_modules" ]; then
        cp -R /opt/trinity/opencode/node_modules "${OPENCODE_CONFIG_DIR}/node_modules" \
            && echo "  Copied pre-seeded OpenCode provider packages" \
            || echo "  Warning: could not copy pre-seeded provider packages"
        for _f in package.json package-lock.json; do
            if [ -f "/opt/trinity/opencode/$_f" ] && [ ! -e "${OPENCODE_CONFIG_DIR}/$_f" ]; then
                cp "/opt/trinity/opencode/$_f" "${OPENCODE_CONFIG_DIR}/$_f" 2>/dev/null || true
            fi
        done
    fi

    # trinity-enterprise#1382: the guard bridge runs the guardrail hooks on
    # OpenCode. Without it intact every turn is refused before it starts, so
    # say so here, as the Claude registration check above does.
    _guard_state="verified"
    for _f in /opt/trinity/opencode-guard /opt/trinity/opencode-guard/index.js \
              /opt/trinity/hooks/opencode-bridge.py /opt/trinity/hooks/lib.py \
              /opt/trinity/hooks/bash-guardrail.py /opt/trinity/hooks/file-guardrail.py \
              /opt/trinity/hooks/output-scanner.py /opt/trinity/hooks/skill-gate.py \
              /opt/trinity/hooks/_skill_gate.py; do
        if [ ! -e "$_f" ]; then _guard_state="MISSING ($_f)"; break; fi
        if [ "$(stat -c %u "$_f" 2>/dev/null)" != "0" ]; then _guard_state="NOT ROOT-OWNED ($_f)"; break; fi
        if [ -w "$_f" ]; then _guard_state="WRITABLE by the agent user ($_f)"; break; fi
    done
    if [ "$_guard_state" = "verified" ]; then
        echo "GUARDRAILS: OpenCode guard bridge verified — root-owned, read-only"
    else
        echo "GUARDRAILS: ERROR — OpenCode guard bridge $_guard_state; every OpenCode turn will be refused (trinity-enterprise#1382). Rebuild the base image."
    fi

fi

# Ensure core agent-server dependencies are installed correctly
# This prevents template repos from breaking the agent server with incompatible packages.
# #3106: floors for the server's own packages, never `--upgrade` — an unpinned
# upgrade here took whatever PyPI published last on every boot, and FastAPI
# 0.142 then stopped every OTEL-enabled agent's server from starting. Installs
# what is missing or too old; leaves a newer version a template brought alone.
#
# A package that is MISSING (a fresh agent's empty /home/developer volume
# shadows the image's build-time ~/.local) is installed at the image's exact
# pin, not at PyPI's newest release inside the floor: the constraints file
# below lists the pins of packages not yet installed, so a fresh agent gets the
# set the image was built and tested with (and its transitive pins, such as
# starlette). Installed packages are never constrained, so nothing a template
# brought is downgraded unless it breaks a floor or cap.
echo "Verifying agent-server dependencies..."
# From /app, as below: `python3 -m` looks in the start folder first, and here that
# would be the agent's home (trinity-enterprise#1684).
AGENT_SERVER_CONSTRAINTS="${AGENT_TMPDIR}/agent-server-constraints.txt"
(cd /app && python3 - /opt/trinity/agent-image-requirements.txt) > "${AGENT_SERVER_CONSTRAINTS}" <<'PY' || : > "${AGENT_SERVER_CONSTRAINTS}"
import sys
from importlib import metadata

for line in open(sys.argv[1]):
    spec = line.split("#", 1)[0].strip()
    if "==" not in spec:
        continue
    try:
        metadata.version(spec.split("==", 1)[0].strip())
    except metadata.PackageNotFoundError:
        print(spec)
PY
(cd /app && python3 -m pip install --user --quiet -r /opt/trinity/agent-server-requirements.txt -c "${AGENT_SERVER_CONSTRAINTS}")

# Start SSH if enabled
if [ "${ENABLE_SSH}" = "true" ]; then
    echo "Starting SSH server..."
    # Ensure privilege separation directory exists (tmpfs may clear it)
    sudo mkdir -p /var/run/sshd
    sudo chmod 0755 /var/run/sshd
    sudo /usr/sbin/sshd -D &
fi

# Configure MCP servers
if [ -d "/config/mcp-servers" ]; then
    for mcp in /config/mcp-servers/*.yaml; do
        if [ -f "$mcp" ]; then
            echo "Configuring MCP: $mcp"
            python3 /app/setup_mcp.py "$mcp"
        fi
    done
fi

# === Rotated subscription token: durable override (#1089) ===
# A hot-reload (POST /api/credentials/reload-token) persists the rotated
# CLAUDE_CODE_OAUTH_TOKEN to this writable-layer path so it survives a plain
# stop+start. The container's baked Config.Env still holds the OLD token and a
# fleet restart (ops.py) does a raw stop+start that bypasses start_agent_internal
# — so export the override (when present and non-empty) BEFORE launching the
# agent server, so the rotated token wins. The file is wiped on recreate (fresh
# writable layer), so a DB-driven recreate cleanly reverts to the freshly-baked
# Config.Env token — no marker logic needed.
if [ -s /var/lib/trinity/oauth-token ]; then
    CLAUDE_CODE_OAUTH_TOKEN="$(cat /var/lib/trinity/oauth-token)"
    export CLAUDE_CODE_OAUTH_TOKEN
    echo "Applied rotated subscription token from durable override"
fi

# Start Agent Web Server (self-contained UI)
# #4412: its pid is kept. The last block of this script waits on it, so the
# container lives exactly as long as the server does. Everything between here
# and that block still runs while the server is up.
AGENT_SERVER_PID=""
if [ "${ENABLE_AGENT_UI}" = "true" ]; then
    echo "Starting Agent Web UI on port ${AGENT_SERVER_PORT:-8000}..."
    python3 /app/agent-server.py &
    AGENT_SERVER_PID=$!
fi

# === Persistent Setup Script ===
# Run user/agent setup script if exists (reinstalls packages after container recreation)
# This allows agents to persist apt-get, npm -g, and other system-level packages
if [ -f "/home/developer/.trinity/setup.sh" ]; then
    echo "Running persistent setup script to restore packages..."
    chmod +x /home/developer/.trinity/setup.sh
    _setup_started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    # #4002: keep this exact invocation — the orphan-sweep allowlist
    # (_PLATFORM_TREE_PATTERNS) protects it and its children by cmdline.
    bash /home/developer/.trinity/setup.sh 2>&1
    _setup_rc=$?
    [ "$_setup_rc" -ne 0 ] && echo "Warning: setup.sh had errors (continuing startup)"
    # #4002: record the outcome for the compatibility report (F-014). Atomic.
    if printf '{"exit_code": %d, "started_at": "%s", "finished_at": "%s"}\n' \
        "$_setup_rc" "$_setup_started" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        > /home/developer/.trinity/setup-status.json.tmp 2>/dev/null; then
        mv -f /home/developer/.trinity/setup-status.json.tmp /home/developer/.trinity/setup-status.json 2>/dev/null || true
    fi
    unset _setup_started _setup_rc
else
    # #4002: no hook, no run — drop a stale status so the report does not show an old one.
    rm -f /home/developer/.trinity/setup-status.json 2>/dev/null || true
fi

# === Encrypted credentials without a .env (#3510) ===
# This script never decrypts a committed .credentials.enc: the platform key never
# reaches this container. The BACKEND imports it once the agent is ready
# (lifecycle.inject_assigned_credentials), except for ephemeral agents,
# installs with no encryption key, and agents that were already running. Earlier builds called a backend route that never
# existed and blamed a missing key; say what actually happens instead.
cd /home/developer || exit 1
if [ -f ".credentials.enc" ] && [ ! -f ".env" ]; then
    echo "Found .credentials.enc but no .env: this script does not decrypt it."
    echo "  The platform imports it once the agent is ready (not when no encryption"
    echo "  key is configured). If .env is still missing,"
    echo "  the owner imports it, signed in, once a key is set: Settings > Credentials > Import from Git."
fi

# === Render .mcp.json.template (#2007) ===
# The agent guide promises Trinity substitutes ${VAR} in `.mcp.json.template`.
# For a `github:` template nothing did it: the backend renderer is `local:`-only
# and reads `.mcp.json`, not the `.template`, and a github: agent's files only
# exist after the clone above — in here. So declared MCP servers were silently
# absent (a freshly-seeded Cornelius shipped three and ran with none).
#
# Runs AFTER the `.env` source (the /generated-creds copy above) so credentials
# are present (a committed .credentials.enc is imported by the backend after
# the agent is ready, which can land after this renderer runs — #3510), and
# merges rather than overwrites — the agent server's own `trinity` entry may be
# written before or after this point. Substitution is confined to `env` blocks,
# each rendered server is validated individually, and an unresolvable
# placeholder withholds that one server with a reason on stdout instead of
# blanking it. Never fails startup.
if [ -f "/home/developer/.mcp.json.template" ]; then
    # #5417: keep this exact invocation — the orphan-sweep allowlist
    # (_PLATFORM_TREE_PATTERNS) protects it and its children by cmdline;
    # `exec` leaves no unprotected subshell in between.
    (cd /app && exec python3 -m agent_server.mcp_template) || \
        echo "Warning: .mcp.json.template rendering failed (continuing startup)"
fi

# === Re-install declared Claude Code plugins (#1704) ===
# The plugin selection is persisted as a committed, secret-free
# `~/.trinity/plugins.yaml` manifest. A plain recreate is volume-safe, but a
# git-based reconstitution onto a fresh volume drops the gitignored
# `~/.claude.json` + `~/.claude/plugins/` cache — so re-install anything
# declared-but-missing here. Runs AFTER credential injection above, because a
# private marketplace needs a git credential at install time (resolved from the
# agent's GITHUB_PAT env inside the module, never from the manifest). Reads
# current state first, so a volume-persisting restart runs zero installs.
# Never fails startup (a hung/no-TTY install is timeout-bounded in the module).
#
# The guard fires on the committed manifest OR a `template.yaml plugins:` block:
# a source-mode / tokenless agent (Cornelius) whose `.trinity/plugins.yaml` never
# materialized still re-clones its `template.yaml`, and the module falls back to
# that block. The `grep` is a cheap top-level-key pre-check; the module does the
# real hardened parse and no-ops when nothing is declared.
#
# ent#411: it ALSO fires when neither exists, because that is precisely the agent
# the platform plugin is for — a bare `github:owner/repo` with no `template.yaml`
# declares nothing, and gating the hook on a declaration would mean the agent that
# needs `/trinity:onboard` is the one agent that never gets it. The cost is two
# quick `list` reads per boot on an undeclared agent (the module still installs
# nothing when everything is present); `TRINITY_PLATFORM_PLUGINS=0` turns the
# platform set off, and then an undeclared agent skips the hook exactly as before.
_trinity_platform_plugins="$(printf '%s' "${TRINITY_PLATFORM_PLUGINS:-1}" | tr '[:upper:]' '[:lower:]')"
case "$_trinity_platform_plugins" in
    0|off|false|no) _trinity_platform_default_on=0 ;;
    *)              _trinity_platform_default_on=1 ;;
esac
if [ "$_trinity_platform_default_on" = "1" ] || \
   [ -f "/home/developer/.trinity/plugins.yaml" ] || \
   grep -qE '^plugins:' /home/developer/template.yaml 2>/dev/null; then
    echo "Restoring declared Claude Code plugins..."
    # #5417: keep this exact invocation — the orphan-sweep allowlist
    # (_PLATFORM_TREE_PATTERNS) protects it and its children by cmdline;
    # `exec` leaves no unprotected subshell in between.
    (cd /app && exec python3 -m agent_server.plugins_reinstall) || \
        echo "Warning: plugin re-install failed (continuing startup)"
fi

# === Content Folder Convention ===
# Create content/ directory for large generated assets (videos, audio, images, exports)
# These files persist across restarts but are NOT synced to GitHub
echo "Setting up content folder convention..."
mkdir -p /home/developer/content/{videos,audio,images,exports}

# #953: do NOT touch .gitignore here. `content/` and `.local/` are in the
# canonical `_GITIGNORE_PATTERNS` list applied by
# `_build_gitignore_merge_command` on first Trinity-orchestrated init and
# again on every push via `_migrate_workspace_gitignore`. The previous
# shell-level append created `M .gitignore` drift for freshly-deployed
# agents whose template already shipped the patterns correctly.

# === The container lives as long as the agent server (#4412) ===
# This script is the container's main process. It used to end in
# `tail -f /dev/null`, so an agent server that exited (or never started, #3106)
# left a container Docker reported as Up: the restart policy never fired and
# every dispatch failed until someone restarted the agent by hand.
#
# Now it waits on the server. When the server exits, so does this script, with
# a non-zero code, and the container's `unless-stopped` policy starts it again.
# `wait` also returns at once for a server that already exited during the steps
# above. A clean exit is still reported as 1: the server is not meant to stop
# while the container runs.
if [ -n "${AGENT_SERVER_PID}" ]; then
    _is_agent_server() {
        local -a args
        local arg
        mapfile -d '' -t args 2>/dev/null < "/proc/$1/cmdline" || return 1
        [ "${#args[@]}" -ge 2 ] || return 1
        case "${args[0]##*/}" in
            python|python[0-9]*) ;;
            *) return 1 ;;
        esac
        for arg in "${args[@]:1}"; do
            case "$arg" in
                -c|-m) return 1 ;;
                -*) continue ;;
                /app/agent-server.py) return 0 ;;
                *) return 1 ;;
            esac
        done
        return 1
    }

    _find_agent_server_replacements() {
        local proc pid
        _replacements=()
        for proc in /proc/[0-9]*; do
            pid="${proc##*/}"
            if [ "$pid" != "${AGENT_SERVER_PID}" ] && _is_agent_server "$pid"; then
                _replacements+=("$pid")
            fi
        done
    }

    _agent_server_is_child=1
    _grace_steps=${AGENT_SERVER_REPLACEMENT_GRACE_TENTHS:-50}
    echo "Agent ready. The container runs for as long as the agent server (pid ${AGENT_SERVER_PID})."
    while true; do
        if [ "$_agent_server_is_child" = 1 ]; then
            wait "${AGENT_SERVER_PID}"
            _agent_server_rc=$?
        else
            while _is_agent_server "${AGENT_SERVER_PID}"; do
                sleep 0.2
            done
            _agent_server_rc=1
        fi

        # #4886: a setup hook (synchronously or from a backgrounded job) may
        # replace the agent server. Wait briefly for a replacement to appear
        # (e.g. `pkill ...; sleep 1; nohup ... &`) and adopt it so its
        # environment is preserved and startup continues supervising it.
        _replacements=()
        for ((_attempt = 0; _attempt <= _grace_steps; _attempt++)); do
            _find_agent_server_replacements
            [ "${#_replacements[@]}" -ge 1 ] && break
            [ "$_attempt" -lt "$_grace_steps" ] && sleep 0.1
        done

        if [ "${#_replacements[@]}" -eq 1 ]; then
            AGENT_SERVER_PID="${_replacements[0]}"
            _agent_server_is_child=0
            echo "Warning: agent server was replaced (pid ${AGENT_SERVER_PID}); adopting replacement for supervision"
            continue
        fi

        if [ "${#_replacements[@]}" -gt 1 ]; then
            echo "Warning: found ${#_replacements[@]} replacement agent server processes; refusing to guess which to supervise"
        fi

        echo "ERROR: agent server exited (code ${_agent_server_rc}); ending the container so its restart policy applies (#4412)"
        [ "${_agent_server_rc}" -eq 0 ] && _agent_server_rc=1
        exit "${_agent_server_rc}"
    done
fi

# No agent server was started (ENABLE_AGENT_UI is not "true"): nothing to wait on.
echo "Agent ready (no agent server). Keeping container alive..."
tail -f /dev/null

