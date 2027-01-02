# Python 3.11 is provided by the official python image (Debian Bookworm
# slim). This eliminates the dependency on ppa:deadsnakes/ppa, which has
# no SLA and historically blocked deployment of critical agent-runtime
# fixes for days at a time when the PPA was unreachable. See #658.
FROM python:3.13-slim-bookworm

# Version tracking - set at build time via --build-arg VERSION=x.y.z
ARG VERSION=latest
LABEL trinity.base-image-version="${VERSION}"

ENV DEBIAN_FRONTEND=noninteractive
# Default to UTC so container-local time == UTC and matches /etc/localtime
# (Etc/UTC). Agents, the backend, and the scheduler all reason in UTC
# (Invariant #16); a non-UTC default made agents run hours off and file
# timestamps surface as naive local time (#1795). Override at deploy time
# with `docker run -e TZ=...` if a specific zone is required.
ENV TZ=Etc/UTC
ENV TRINITY_BASE_VERSION="${VERSION}"

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    wget \
    git \
    vim \
    nano \
    htop \
    build-essential \
    apt-transport-https \
    ca-certificates \
    gnupg \
    lsb-release \
    sudo \
    openssh-server \
    jq \
    unzip \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && \
    apt-get install -y nodejs && \
    rm -rf /var/lib/apt/lists/*

# Go toolchain — resolve the tarball's architecture at build time
# (Abilityai/lilu#263).
#
# Was hardcoded `go1.23.4.linux-amd64.tar.gz`. On the arm64 DGX that URL exists,
# downloads, and untars WITHOUT ERROR — 641 s of build time installing a
# toolchain that cannot execute on the host. Nothing fails, so nothing reports
# it. That is the more dangerous half of the #263 pair, and it is exactly the
# defect the lilu#20 out-of-scope note further down predicted.
#
# `uname -m`, NOT `TARGETARCH`. All three `docker build` call sites
# (scripts/deploy/build-base-image.sh and the two in scripts/deploy/gcp-deploy.sh)
# invoke the builder with no `--platform` and no `buildx`, so this image is
# always built NATIVELY and `uname -m` is the ground truth. `TARGETARCH` would
# be worse on three counts: it needs a bare `ARG TARGETARCH` redeclaration
# in-stage, it expands to the EMPTY STRING under the classic builder
# (DOCKER_BUILDKIT=0) — an empty arch being precisely the silently-wrong-artifact
# class this change closes — and that ARG would have to sit above this layer,
# busting the cached layers 1-14 that make the DGX retry cheap.
#
# The `go version` assertion is IN THIS RUN LAYER and greps for the resolved
# `linux/${goarch}`: a tarball built for the wrong architecture untars perfectly
# happily, so only running the binary distinguishes a correct install from
# #263's silence. A separate layer would still cache and publish a bad install.
RUN set -eu; \
    case "$(uname -m)" in \
        x86_64)  goarch=amd64 ;; \
        aarch64) goarch=arm64 ;; \
        *) echo "[base-image] FATAL: unsupported build architecture '$(uname -m)' — no Go tarball mapping. Add it above." >&2; \
           exit 1 ;; \
    esac; \
    echo "[base-image] go tarball arch: ${goarch}"; \
    wget -q "https://go.dev/dl/go1.23.4.linux-${goarch}.tar.gz"; \
    tar -C /usr/local -xzf "go1.23.4.linux-${goarch}.tar.gz"; \
    rm "go1.23.4.linux-${goarch}.tar.gz"; \
    installed="$(/usr/local/go/bin/go version)"; \
    echo "[base-image] ${installed}"; \
    case "$installed" in \
        *"linux/${goarch}"*) : ;; \
        *) echo "[base-image] FATAL: go reports '${installed}', expected linux/${goarch}." >&2; \
           exit 1 ;; \
    esac

# Docker apt repo for debian (was linux/ubuntu when the base was ubuntu:22.04).
RUN curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] https://download.docker.com/linux/debian $(lsb_release -cs) stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null && \
    apt-get update && \
    apt-get install -y --no-install-recommends docker-ce-cli && \
    rm -rf /var/lib/apt/lists/*

# GitHub CLI (#1574): the managed PAT (GH_TOKEN/GITHUB_TOKEN, exported by
# startup.sh) authenticates `gh` + the REST API, not just git — but `gh` must be
# present. Install from GitHub's official apt repo (mirrors the docker-ce-cli
# stanza above).
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | gpg --dearmor -o /usr/share/keyrings/githubcli-archive-keyring.gpg && \
    chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | tee /etc/apt/sources.list.d/github-cli.list > /dev/null && \
    apt-get update && \
    apt-get install -y --no-install-recommends gh && \
    rm -rf /var/lib/apt/lists/*

# #1595: git auto-maintenance can never complete inside agent containers — a
# detached `git gc --auto` reparents to PID 1 and the orphan sweep SIGKILLs it
# within one tick, every time, leaving tmp_pack litter and unbounded .git
# growth (44GB / 97%-garbage repos observed). Disable it system-wide; the
# agent-server's registered maintenance pass (auto-sync loop, routers/git.py)
# owns repo maintenance instead. autoDetach=false is the belt: if a repo-local
# config re-enables auto gc/maintenance, it runs foreground as a child of its
# triggering command and inherits that command's sweep protection rather than
# detaching to PID 1.
RUN git config --system gc.auto 0 && \
    git config --system gc.autoDetach false && \
    git config --system maintenance.auto false && \
    git config --system maintenance.autoDetach false

# Claude Code — install it in a way that CANNOT silently ship a dead CLI, and
# prove it runs before the layer is allowed to succeed (Abilityai/lilu#20).
#
# The failure this replaces: on the arm64 DGX this layer exited 0 while leaving
# `bin/claude.exe` as the 500-byte, shebang-less placeholder the package ships
# instead of the ~214 MB native binary. The image was tagged `latest`, and the
# damage only surfaced at an agent's first turn — execve() on a shebang-less
# text file is ENOEXEC, the agent-server's exec reports "Exec format error", and
# `chat_with_agent` answers 503. Every agent created against that tag was born
# unusable.
#
# TWO independent exit-0 swallows stack up to produce that:
#
#   1. The native CLI ships as a per-platform *optionalDependency*
#      (`@anthropic-ai/claude-code-linux-{x64,arm64}[-musl]`, ~214 MB, declaring
#      os/cpu/libc). npm treats ANY failure to fetch or unpack an OPTIONAL
#      dependency as non-fatal — it warns and exits 0. That tarball is the
#      largest single download in this build, so it is also the likeliest one to
#      fail, and the likeliest to hit ENOSPC while unpacking.
#   2. The package's own postinstall (`install.cjs`) hardlinks that native
#      binary over `bin/claude.exe`. Read its source: when `require.resolve` of
#      the native package fails it prints to stderr and `return`s — exit code 0
#      — leaving the placeholder in place.
#
# NOTE on the diagnosis: the placeholder's error text names `--ignore-scripts`
# and `--omit=optional`, which reads like one of those flags was passed. It was
# not, and no inherited npm config was involved either — at this point in the
# build nothing has been COPYed into the image, no `NPM_CONFIG_*` ENV is set,
# and `docker build` does not inherit host environment. `install.cjs` prints
# that same text on ANY resolution failure ("This happens with --omit=optional
# *or when the download failed*"). The suppression is npm's optional-dependency
# semantics itself, not a flag. Both are closed below regardless.
#
# The three defences, in order:
#
#   a. Explicit CLI flags. `--include=optional --no-ignore-scripts` override any
#      npmrc or NPM_CONFIG_* that a future base image or build environment might
#      introduce (npm config precedence puts CLI flags above every other
#      source), so cause (1) cannot be re-enabled from outside this file.
#      `--foreground-scripts` puts the postinstall's stderr in the build log
#      instead of buffering it away.
#   b. A deterministic re-install of the platform-native package as a DIRECT,
#      non-optional install target. This is the actual fix for arm64: as a
#      direct target its download failure is FATAL to `npm install` rather than
#      a warning, so the binary either lands or the build stops. The platform
#      key is computed by the same rule `install.cjs` uses (platform + arch +
#      musl detection via process.report), so this stays arch-neutral — it works
#      on arm64 and x64, glibc and musl, with no arch literal in this file.
#   c. `claude --version` as the layer's last, bare, unconditional command. The
#      stub exits non-zero (ENOEXEC → 126); the real binary prints a version.
#      It must stay in THIS RUN — a separate layer would still cache and publish
#      the broken install. It is unconditional rather than `if arm64` precisely
#      because npm's silent-optional behaviour is not arch-specific; arm64 is
#      only where it happened to bite.
#
# Verified locally on x86_64 with npm 10.8.2 — the failure and both guards
# reproduce without arm64 hardware, by starving the unpack of disk instead:
#
#   a. the exact DGX artifact, with NO suppressing flag passed (/tmp had 184 MB
#      free; the native package needs 214 MB):
#        $ npm install --prefix /tmp/p -g --include=optional
#              --no-ignore-scripts @anthropic-ai/claude-code@2.1.252
#        npm warn tar TAR_ENTRY_ERROR ENOSPC: no space left on device, write
#        $ echo $?                                -> 0      # npm is happy
#        $ stat -c %s .../bin/claude.exe          -> 500    # the stub, as on the DGX
#      Note npm's entire report of a fatal-to-the-product failure is a `warn`.
#   b. defence (c) catches exactly that image:
#        $ /tmp/p/bin/claude --version; echo $?   -> 126    # set -eu aborts the layer
#   c. defence (b) converts the same silent failure into a hard one:
#        $ npm install --prefix /tmp/p -g @anthropic-ai/claude-code-linux-x64@2.1.252
#        $ echo $?                                -> 1      # direct target => fatal
#   d. and on a roomy disk that recovery repairs an already-stubbed install:
#        $ node .../install.cjs && /tmp/p/bin/claude --version
#        2.1.252 (Claude Code)
#
# Also measured, and the reason defence (a) names both flags explicitly rather
# than trusting either: `--omit=optional` alone does NOT reproduce the stub (npm
# still installs the optional dep of a directly-installed root), while
# `--ignore-scripts` does — stub, exit 0.
#
# Related, deliberately NOT changed here (out of scope for Abilityai/lilu#20):
# `@google/gemini-cli` and `@openai/codex` below resolve their binaries through
# the same optional-dependency mechanism and carry the same silent-failure risk,
# the Go tarball and the OpenCode install resolve their architecture at build
# time and assert it (#2981).
#
# Pinned, never `@latest` (#3012). Docker caches a RUN layer by its text, so
# `@latest` is resolved once and then reused by every rebuild: an instance
# rebuilt on 2026-09-24 still shipped 2.1.278, and `claude-opus-5-5` needs
# >= 2.1.280 (`claude-fable-5-2` needs >= 2.1.321, #4528; `claude-opus-5-6` and
# `claude-sonnet-5-6` need >= 2.1.354, #5403). The ARG value is
# part of the layer's cache key, so bumping it is
# what actually upgrades the CLI. `MODEL_CATALOG[*].min_claude_code`
# (src/backend/services/model_catalog.py) must not exceed this value;
# tests/unit/test_3012_claude_code_pin.py fails the build when it does.
# Moving it also fails five tests that record the release the hook, output
# scanner, telemetry and skill-shell facts were checked on (ent#752, ent#165,
# ent#787, ent#1093, ent#1492): re-check, then move those markers in the same
# change.
ARG CLAUDE_CODE_VERSION=2.1.355
RUN set -eu; \
    npm install -g --include=optional --no-ignore-scripts --foreground-scripts \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"; \
    CC_DIR="$(npm root -g)/@anthropic-ai/claude-code"; \
    if ! claude --version >/dev/null 2>&1; then \
        echo "[base-image] claude did not run after npm install: the platform-native optionalDependency did not land. Re-installing it as a direct (non-optional) dependency."; \
        CC_VER="$(node -p "require('$CC_DIR/package.json').version")"; \
        CC_KEY="$(node -e 'const r=typeof process.report?.getReport==="function"?process.report.getReport():null;const musl=r!=null&&r.header?.glibcVersionRuntime===undefined;process.stdout.write(process.platform+"-"+require("os").arch()+(process.platform==="linux"&&musl?"-musl":""))')"; \
        echo "[base-image] platform key: $CC_KEY / claude-code version: $CC_VER"; \
        npm install -g --no-ignore-scripts "@anthropic-ai/claude-code-$CC_KEY@$CC_VER"; \
        node "$CC_DIR/install.cjs"; \
        ls -l "$CC_DIR/bin/claude.exe"; \
    fi; \
    claude --version
# #4757: the CLI version as an image label (Docker merges image labels into
# each container's), so the backend can tell whether an agent's Claude Code can
# run the platform default before handing it over. An image without this label
# is treated as too old, and its agents keep a model every CLI accepts.
LABEL trinity.claude-code-version="${CLAUDE_CODE_VERSION}"

# Install Gemini CLI for multi-runtime support.
# Pinned (#2971): an unpinned install took 0.60.0, which rejected the flags the
# runtime passed. Bump together with GEMINI_CLI_VERSION in
# agent_server/services/gemini_cli_args.py; the build-time smoke below parses
# the runtime's real argv against this binary.
RUN npm install -g @google/gemini-cli@0.62.0

# Install OpenAI Codex CLI for multi-runtime support (#1187).
# Pinned (not @latest) so base-image rebuilds are reproducible and a
# breaking Codex release can't silently change the agent runtime. The npm
# package resolves the platform-specific Rust binary via optional deps, and
# publishes both `@openai/codex-linux-{x64,arm64}` at this pin — so unlike the
# two layers Abilityai/lilu#263 fixed, this one needs no arch literal. It keeps
# the silent-optional risk the Claude Code block above documents (no in-layer
# assertion), which is deliberately still out of scope. Bump after testing.
RUN npm install -g @openai/codex@0.147.0

# Install OpenCode CLI for multi-runtime support (Abilityai/lilu#257).
#
# `npm i -g opencode-ai@1.18.32` FAILS on this glibc image and installs NOTHING.
# Measured, not inferred: npm's optional-dependency resolution selects
# `opencode-linux-x64-musl`, whose postinstall aborts with
#     notsup … Valid libc: musl / Actual libc: glibc
# and the top-level install still exits 0 — the #2537 class (which arrived on
# arm64) landing again on x64. So the platform package is named EXPLICITLY
# alongside the wrapper rather than left to optional-dependency resolution.
#
# That explicit naming is kept — but the package NAME is now resolved at build
# time rather than pinned to x64 (Abilityai/lilu#263). Pinned, it made the image
# unbuildable on the arm64 DGX: npm refuses a directly-named package whose `cpu`
# does not match — `npm error code EBADPLATFORM`, 4.8 s into step 11/40. Being a
# direct target is what makes that fatal instead of a warning, which is the
# property we want; it just has to name the RIGHT package. `uname -m` is mapped
# using npm's own arch spelling (x86_64 -> x64, aarch64 -> arm64), and an
# unmapped machine fails loudly rather than falling through to a default.
# Rationale for `uname -m` over `TARGETARCH` is on the Go layer above.
#
# The `opencode --version` assertion is IN THE SAME RUN LAYER and compares
# against the pin, which is the whole point: an install that silently lands no
# binary, or lands a different version, must fail the BUILD rather than ship an
# image whose agents 503 at their first turn (the Abilityai/lilu#19 symptom).
# That one assertion also covers the architecture, and no second check is added
# for it: `opencode --version` EXECUTES the platform binary, so on a mismatched
# arch it could not run at all (ENOEXEC -> 126, and `set -eu` aborts the layer).
# A second "is it arm64?" check would only restate the mapping this layer just
# computed, and would prove nothing the successful run does not already prove.
#
# Pinned (not @latest) so rebuilds are reproducible and a breaking OpenCode
# release can't silently change the agent runtime. Bump deliberately, together
# with the parser — the JSON event stream is this pin's real contract.
ARG OPENCODE_VERSION=1.18.32
RUN set -eu; \
    case "$(uname -m)" in \
        x86_64)  ocarch=x64 ;; \
        aarch64) ocarch=arm64 ;; \
        *) echo "[base-image] FATAL: unsupported build architecture '$(uname -m)' — no OpenCode platform package mapping. Add it above." >&2; \
           exit 1 ;; \
    esac; \
    echo "[base-image] opencode platform package: opencode-linux-${ocarch}@${OPENCODE_VERSION}"; \
    npm install -g --no-ignore-scripts \
        "opencode-ai@${OPENCODE_VERSION}" \
        "opencode-linux-${ocarch}@${OPENCODE_VERSION}"; \
    installed="$(opencode --version 2>&1 | tr -d '\r' | tail -n1)"; \
    echo "[base-image] opencode --version: ${installed}"; \
    case "$installed" in \
        *"${OPENCODE_VERSION}"*) : ;; \
        *) echo "[base-image] FATAL: opencode reports '${installed}', expected ${OPENCODE_VERSION}." >&2; \
           echo "[base-image] The usual cause is npm resolving the musl platform package on glibc and installing no binary at all." >&2; \
           exit 1 ;; \
    esac

# OpenCode's glob and grep tools run ripgrep, which the image ships root-owned
# on PATH (trinity-enterprise#1385).
RUN apt-get update && apt-get install -y --no-install-recommends ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && test "$(command -v rg)" = /usr/bin/rg

# Pre-seed OpenCode's provider packages into the image (Abilityai/lilu#257).
#
# OpenCode installs provider npm packages at RUNTIME into
# `$XDG_CONFIG_HOME/opencode/node_modules` — a cold start writes package.json,
# package-lock.json and a full dependency tree. That is a live npm-registry
# dependency on EVERY cold container: startup latency, an air-gap failure, and
# a supply-chain fetch outside the image's control. Measured: the
# custom-provider package the Ollama/Replicate path needs
# (`@ai-sdk/openai-compatible`) was not fetched automatically at all and had to
# be installed by hand.
#
# startup.sh copies this tree into the agent's XDG config dir, and each turn's
# private config dir copies it again (ent#819: no links, Abilityai/lilu#627),
# so no turn ever resolves from the
# network. Root-owned and read-only to the agent by construction.
#
# `@opencode-ai/plugin` is in the tree, at the OPENCODE_VERSION pin, because OpenCode
# otherwise installs it from the registry as every turn starts, and a turn whose
# model is still answering when that install ends hangs (trinity-enterprise#1387).
#
# Installed with `npm ci` from the tracked lockfile in ./opencode-providers
# (#4435): lockfile-exact, fails on drift, so a rebuild never resolves a
# provider package to whatever the registry published last. To move a version,
# edit opencode-providers/package.json and regenerate the lockfile with
# `npm install --package-lock-only` in that directory. `--ignore-scripts`:
# this runs as root, and nothing in the tree needs a lifecycle script (the guard
# plugin imports no package; the one script, msgpackr-extract's optional native
# build, has a prebuilt binary and a JS fallback, trinity-enterprise#1382).
COPY --chown=root:root ./opencode-providers/package.json ./opencode-providers/package-lock.json /opt/trinity/opencode/
RUN set -eu; \
    cd /opt/trinity/opencode; \
    npm ci --omit=dev --no-audit --no-fund --ignore-scripts; \
    test -d node_modules/@ai-sdk/openai-compatible; \
    test -d node_modules/@opencode-ai/plugin; \
    chmod -R a+rX /opt/trinity/opencode

# trinity-enterprise#1168: `developer` has NO password (`passwd -l`, a `!`-locked
# hash). Key-based SSH is the only login method, and a locked account still logs
# in by key under `UsePAM yes` (asserted below). The NOPASSWD sudo rule is what
# startup.sh uses to launch sshd and is out of this change's scope.
RUN useradd -m -s /bin/bash -u 1000 developer && \
    passwd -l developer && \
    usermod -aG sudo developer && \
    echo "developer ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

# sshd policy as a drop-in, not a `sed` over upstream's commented defaults — a
# sed that no longer matches is a silent no-op; a drop-in applies through
# Debian's `Include /etc/ssh/sshd_config.d/*.conf` (first value wins). The RUN
# then asserts the EFFECTIVE configuration with `sshd -T`, so the image build
# fails — rather than shipping an sshd that accepts passwords — if the Include
# line disappears, the drop-in has a typo, or a directive stops applying.
COPY --chown=root:root ./sshd_trinity.conf /etc/ssh/sshd_config.d/10-trinity.conf
RUN mkdir -p /var/run/sshd && chmod 0644 /etc/ssh/sshd_config.d/10-trinity.conf && \
    grep -q '^Include /etc/ssh/sshd_config.d/\*.conf' /etc/ssh/sshd_config && \
    /usr/sbin/sshd -t && \
    /usr/sbin/sshd -T > /tmp/sshd-effective.txt && \
    grep -qx 'passwordauthentication no' /tmp/sshd-effective.txt && \
    grep -qx 'kbdinteractiveauthentication no' /tmp/sshd-effective.txt && \
    grep -qx 'permitemptypasswords no' /tmp/sshd-effective.txt && \
    grep -qx 'permitrootlogin no' /tmp/sshd-effective.txt && \
    grep -qx 'pubkeyauthentication yes' /tmp/sshd-effective.txt && \
    grep -qx 'usepam yes' /tmp/sshd-effective.txt && \
    rm -f /tmp/sshd-effective.txt

RUN mkdir -p /home/developer/.ssh /home/developer/.config /home/developer/mcp-servers && \
    chown -R developer:developer /home/developer

ENV PATH="/usr/local/go/bin:$PATH"
ENV HOME=/home/developer
ENV USER=developer

USER developer
WORKDIR /home/developer

# #3106: the build installs EXACT pins (reproducible rebuilds, no unvetted
# upstream release); startup.sh's per-boot repair uses the floors in
# agent-server-requirements.txt, so it never downgrades a template's packages.
COPY --chown=root:root ./agent-image-requirements.txt /opt/trinity/agent-image-requirements.txt
COPY --chown=root:root ./agent-server-requirements.txt /opt/trinity/agent-server-requirements.txt
RUN python3 -m pip install --user --upgrade pip && \
    python3 -m pip install --user -r /opt/trinity/agent-image-requirements.txt

RUN mkdir -p /home/developer/.claude-agent

# Install Trinity guardrail hooks (GUARD-001/002/003).
# Hooks live in /opt/trinity/hooks/ (root-owned) so the agent cannot modify
# them at runtime. ~/.claude/settings.json registers them for Claude Code.
USER root
RUN mkdir -p /opt/trinity/hooks
COPY ./hooks/lib.py /opt/trinity/hooks/lib.py
COPY ./hooks/bash-guardrail.py /opt/trinity/hooks/bash-guardrail.py
COPY ./hooks/file-guardrail.py /opt/trinity/hooks/file-guardrail.py
COPY ./hooks/output-scanner.py /opt/trinity/hooks/output-scanner.py
COPY ./hooks/read-only-guard.py /opt/trinity/hooks/read-only-guard.py
COPY ./hooks/turn-tier-guard.py /opt/trinity/hooks/turn-tier-guard.py
COPY ./hooks/file_path_policy.py /opt/trinity/hooks/file_path_policy.py
# trinity-enterprise#1637: what one allowed command line must look like, and the
# command the backend runs as root to put the owner's list in place.
COPY ./hooks/command_allow_list.py /opt/trinity/hooks/command_allow_list.py
# trinity-enterprise#1636: the same for the files and tools an owner keeps for
# themselves.
COPY ./hooks/denied_access.py /opt/trinity/hooks/denied_access.py
# trinity-enterprise#752: the gated-skill hook (bootstrap + decision).
COPY ./hooks/skill-gate.py /opt/trinity/hooks/skill-gate.py
COPY ./hooks/_skill_gate.py /opt/trinity/hooks/_skill_gate.py
COPY ./hooks/write-runtime-config.py /opt/trinity/hooks/write-runtime-config.py
# trinity-enterprise#1001: pins the traffic-routing env names in managed settings.
COPY ./hooks/write-routing-env.py /opt/trinity/hooks/write-routing-env.py
# trinity-enterprise#787: build-time smoke for the GUARD-002 registration.
COPY ./hooks/guard002-smoke.py /opt/trinity/hooks/guard002-smoke.py
# abilityai/trinity-enterprise#1494: build-time smoke for skill and command shell lines.
COPY ./hooks/skill-shell-smoke.py /opt/trinity/hooks/skill-shell-smoke.py
# abilityai/trinity-enterprise#1916: build-time smoke for file mentions.
COPY ./hooks/file-mentions-smoke.py /opt/trinity/hooks/file-mentions-smoke.py
COPY ./hooks/guardrails-baseline.json /opt/trinity/guardrails-baseline.json
# trinity-enterprise#1382: the OpenCode guard — the plugin OpenCode loads and
# the bridge it spawns, which runs the hooks above. Root-owned and read-only,
# inside path_deny's /opt/trinity/*.
COPY ./hooks/opencode-bridge.py /opt/trinity/hooks/opencode-bridge.py
COPY ./opencode-guard/index.js /opt/trinity/opencode-guard/index.js
# The cgroup orphan sweep runs only where this file exists
# (agent_server/utils/orphan_sweep.py::is_agent_container), so a test or a
# copy of the agent server outside this image can never SIGKILL a host's or a
# CI job container's processes. Root-owned, read-only.
RUN printf 'Trinity agent container: the orphan sweep runs only where this file exists.\n' > /opt/trinity/agent-container && \
    chmod 0444 /opt/trinity/agent-container && \
    chmod 0555 /opt/trinity/hooks/*.py && \
    chmod 0444 /opt/trinity/guardrails-baseline.json && \
    chmod 0444 /opt/trinity/opencode-guard/index.js && \
    chmod 0555 /opt/trinity/opencode-guard && \
    chown -R root:root /opt/trinity

# ent#345 — the hook REGISTRATION goes where the agent cannot reach it.
#
# It used to live in `/home/developer/.claude/settings.json`, owned by
# `developer`, mode 0644, inside the git-synced working tree (HOME is the repo
# root) and read live by Claude Code. So the guarded agent had write access to its
# own guardrail registration: one Edit call and the bash deny-list, file guard,
# read-only guard and credential output-scanner stop running for every subsequent
# tool call. That was not theoretical — an agent was observed editing this file
# autonomously and committing it through git sync during the #2036 investigation.
# Being git-synced also made it settable from OUTSIDE, by a push to the agent's
# repo.
#
# Claude Code's managed-settings path is admin-controlled and takes precedence
# over user and project settings, and it sits outside the synced tree — which
# closes the self-edit vector and the inbound-git vector in one move. Verified
# against the CLI shipped in this image: it resolves `/etc/claude-code`
# (`managed-settings.json`, plus a `managed-settings.d` drop-in dir) on Linux.
#
# Root-owned and 0444: `developer` cannot write the file, and cannot write the
# directory either (so it cannot be replaced or shadowed by a drop-in). Both
# paths are already in the three write-deny lists
# (`_FILE_WRITE_DENY_PATTERNS` / `guardrails-baseline.json::path_deny` /
# `EDIT_PROTECTED_PATHS`) — belt and braces, not the primary control.
RUN mkdir -p /etc/claude-code
COPY ./hooks/managed-settings.json /etc/claude-code/managed-settings.json
RUN chown -R root:root /etc/claude-code && \
    chmod 0755 /etc/claude-code && \
    chmod 0444 /etc/claude-code/managed-settings.json

# trinity-enterprise#752 — the gated-skill hook registers in its OWN drop-in.
# The CLI validates each `managed-settings.d` file on its own and voids only the
# file an entry fails in, so a rejected skill-gate entry can never take the
# GUARD-002 hooks in `managed-settings.json` with it. Same ownership rules as
# the main file: root:root 0444 in a root-owned 0755 directory.
#
# trinity-enterprise#787 — the GUARD-002 hooks in `managed-settings.json` run
# the same way: exec form (`command` + `args`, so no shell and no
# `CLAUDE_CODE_SHELL_PREFIX`) under `/usr/bin/env -i HOME=/home/developer
# /usr/local/bin/python3 -I -S` (no inherited PYTHON*/LD_* variables, no user
# site), and the file's policy `env` pins `CLAUDE_CODE_SHELL_PREFIX` empty for
# everything still in shell form.
RUN mkdir -p /etc/claude-code/managed-settings.d
COPY ./hooks/managed-settings.d/50-skill-gate.json /etc/claude-code/managed-settings.d/50-skill-gate.json
COPY ./hooks/managed-settings.d/55-skill-shell.json /etc/claude-code/managed-settings.d/55-skill-shell.json
COPY ./hooks/managed-settings.d/60-turn-tier-guard.json /etc/claude-code/managed-settings.d/60-turn-tier-guard.json
COPY ./hooks/managed-settings.d/70-vendor-telemetry.json /etc/claude-code/managed-settings.d/70-vendor-telemetry.json
RUN chown -R root:root /etc/claude-code/managed-settings.d && \
    chmod 0755 /etc/claude-code/managed-settings.d && \
    chmod 0444 /etc/claude-code/managed-settings.d/50-skill-gate.json \
                /etc/claude-code/managed-settings.d/55-skill-shell.json \
                /etc/claude-code/managed-settings.d/60-turn-tier-guard.json \
                /etc/claude-code/managed-settings.d/70-vendor-telemetry.json

# trinity-enterprise#1492 — skill and command shell lines are off. Claude Code
# runs a `!`cmd`` line or a ```! block in a skill or custom command while it
# loads it, before the model sees the text, and no PreToolUse or PostToolUse
# hook fires for it: the Bash deny-list, the turn-tier rule and the output
# scanner never see the command, and the agent can write its own
# `.claude/skills/`. `disableSkillShellExecution` (Claude Code 2.1.91+) puts
# `[shell command execution disabled by policy]` in each line's place for user,
# project, plugin and synced skills and commands. Bundled skills and built-in
# commands are exempt. Its own drop-in, so a key a later CLI rejects voids only
# this file and never the hooks. The CLI reads the policy value first and only
# `true` counts, so `false` in an agent-writable settings file cannot turn it
# back on (checked on 2.1.355 with no network: tests/unit/test_ent1492_skill_shell_off.py).
# When Claude Code holds a server-managed settings payload the managed files are
# skipped (trinity-enterprise#1176), so the agent server also passes the same
# key with `--settings` on every turn (SKILL_SHELL_OFF_ARGS).

# trinity-enterprise#1093 — Claude Code's usage telemetry (including an event
# that carries a SHA-256 of each small file the agent reads), error reports and
# the update/feedback/release-notes checks are off. Nothing leaves the server
# without an admin opt-in, and these had none. Still on: the model API, Claude
# Code's own settings and policy-limits reads, the WebFetch domain check, and
# the customer OTLP export the platform configures (CLAUDE_CODE_ENABLE_TELEMETRY,
# /api/ops/costs), which the CLI gates on its own name only.
#
# The `70-vendor-telemetry.json` drop-in above is the only layer, on purpose:
# - Claude Code applies `env` from the agent-writable `~/.claude/settings.json`
#   and `.claude/settings.local.json` over the process env, and only policy
#   `env` beats those. Its own file: a schema-invalid entry voids only the file
#   it is in (a file that is not JSON fails the build at guard002-smoke below).
#   The two names that could detach it (CLAUDE_CODE_MANAGED_SETTINGS_PATH,
#   CLAUDE_CODE_DISABLE_ADMIN_ENV_UNION) are process-env-only: the CLI drops
#   them from every settings file's `env`, and `.env` cannot set them.
# - No image ENV: a recreate replays the old container's Config.Env, so an
#   image ENV would be frozen into every agent and a later admin opt-in could
#   not reach it. The drop-in alone holds (proven by a proxied capture).
# The broad name alone is what gates the error sink on the pinned CLI; the two
# narrow ones keep telemetry and error reports off if a later CLI narrows it.
# `.env` cannot set any of them on Claude (execution_env.RUNTIME_OPT_OUT_KEYS).
# The only `claude` run before this COPY is the install's `claude --version`,
# which makes no request; everything after it, the plugin pre-install included,
# runs with the opt-out on. tests/unit/test_ent1093_claude_vendor_telemetry.py.

# trinity-enterprise#1772 — the Gemini CLI loads `~/.env` itself and sets each
# name its process env does not hold, so a name the agent server leaves out of a
# spawn would be set again from the same file. `advanced.excludedEnvVars` lists
# the names it skips there; the system file's list is added to any the agent's
# own settings carry and cannot be shortened by them. The CLI ignores this file
# unless it and its folder are root-owned and not writable by others. The list is
# the agent server's own: tests/unit/test_ent1772_gemini_own_dotenv.py.
COPY --chown=root:root ./hooks/gemini-system-settings.json /etc/gemini-cli/settings.json
RUN chmod 0755 /etc/gemini-cli && chmod 0444 /etc/gemini-cli/settings.json && \
    test "$(stat -c '%U:%G %a' /etc/gemini-cli /etc/gemini-cli/settings.json | tr '\n' ' ')" = "root:root 755 root:root 444 "

# trinity-enterprise#1001 — the routing env names (`ANTHROPIC_BASE_URL`, the
# proxy and TLS-trust names) are pinned by their own policy drop-in, because
# Claude Code applies `env` from the agent-writable user and workspace settings
# too. Built here under `env -i`, so the image ships every name pinned to "";
# startup.sh rewrites it with the container's own values before the agent
# server starts, so a proxy set on the container keeps working.
RUN env -i /usr/local/bin/python3 -I -S /opt/trinity/hooks/write-routing-env.py && \
    test "$(stat -c '%U:%G %a' /etc/claude-code/managed-settings.d/60-routing-env.json)" = "root:root 444"

# `~/.claude` still belongs to the agent — Claude Code writes its own state there
# (`.claude/projects/`, plugin cache). What is NO LONGER shipped is a
# platform-owned `settings.json` inside it: the registration above is the single
# source, so there is nothing there for an agent to edit away.
RUN mkdir -p /home/developer/.claude && \
    chown developer:developer /home/developer/.claude
USER developer

# --- Trinity plugin pre-install (ent#411) ---------------------------------
# Bake the platform's own Claude Code plugin into the image so an agent created
# from a BARE GitHub repo — no template.yaml, no plugins: block — can run
# `/trinity:onboard` in its first session and make itself Trinity-compatible.
# Reading the plugin set only from a declaration is chicken-and-egg for exactly
# that agent: it declares nothing, so nothing installs, so the plugin that would
# write template.yaml is missing.
#
# This lands under /home/developer, which is a named volume at runtime. Docker
# populates an EMPTY named volume from the image on first mount, so a new agent
# gets it; an agent whose volume predates this image does not, and for those the
# #1704 boot hook (agent_server.plugins_reinstall) installs it on next start.
# Same ordering caveat as #1704: an old base image silently lacks the pre-install.
#
# Never fatal. An air-gapped or rate-limited build must still produce an image —
# the boot hook is the reconciler, so a missed pre-install costs subprocesses at
# first start, not correctness. Set TRINITY_PREINSTALL_PLUGINS=0 to skip it
# deliberately (and TRINITY_PLATFORM_PLUGINS=0 at runtime to keep the boot hook
# from installing it either).
#
# `--yes` is feature-detected, never unconditional (#2305): CLI 2.1.227 rejects
# it (`error: unknown option`), 2.1.235+ advertises it and requires it for a
# command-install plugin when stdin is not a TTY — mirrors
# `agent_server/plugins_reinstall.py::_install_supports_yes`. The fallback names
# WHICH step failed: a flag/exit error must not be reported as network
# unreachability (the #2305 mislabel that hid the broken flag).
ARG TRINITY_PREINSTALL_PLUGINS=1
RUN if [ "$TRINITY_PREINSTALL_PLUGINS" = "1" ]; then \
        yes_flag=""; \
        claude plugin install --help 2>&1 | grep -q -- '--yes' && yes_flag="--yes"; \
        if ! claude plugin marketplace add abilityai/abilities; then \
            echo "[base-image] withheld trinity@abilityai: marketplace add failed — the boot hook will retry"; \
        elif ! claude plugin install trinity@abilityai $yes_flag; then \
            echo "[base-image] withheld trinity@abilityai: plugin install failed — the boot hook will retry"; \
        else \
            echo "[base-image] pre-installed trinity@abilityai"; \
        fi; \
    else \
        echo "[base-image] trinity@abilityai pre-install skipped (TRINITY_PREINSTALL_PLUGINS=$TRINITY_PREINSTALL_PLUGINS)"; \
    fi

# Copy agent server code to /app (outside persistent volume)
# This ensures code updates reach agents without volume conflicts
#
# #5416: root-owned and not writable by `developer`. The agent server builds
# each turn's command line, the OpenCode turn configuration and the /health
# guardrail fields, and every turn runs as `developer`; owned by that user, a
# turn could rewrite this code and the change would run again after a restart.
# Bytecode is compiled here, so nothing needs to write under /app at run time
# (a Python that cannot write `__pycache__` skips it silently). This stops a
# turn's own file tools and shell from changing the server; it is not a
# boundary against root, and `developer` holds passwordless sudo.
USER root
COPY --chown=root:root ./agent-server.py /app/agent-server.py
COPY --chown=root:root ./agent_server /app/agent_server
COPY --chown=root:root ./startup.sh /app/startup.sh
# trinity-enterprise#1350: the agent server above can run OpenCode on a managed
# model source. The backend reads this label: a version cannot tell two builds
# of one release apart, and a stopped agent has no agent server to ask.
LABEL trinity.opencode-model-source="1"
RUN chown -R root:root /app && \
    chmod -R u=rwX,go=rX /app && \
    chmod 0755 /app/startup.sh /app/agent-server.py && \
    python3 -m compileall -q /app/agent_server
USER developer
# #2971: fail the build if the pinned gemini-cli rejects any argv the runtime builds.
RUN python3 /app/agent_server/services/gemini_cli_args.py --smoke
# trinity-enterprise#752: fail the build unless the skill-gate hook imports and
# decides under the exact interpreter and flags it is registered with — a hook
# that cannot run lets every gated skill through.
RUN /usr/local/bin/python3 -I -S /opt/trinity/hooks/skill-gate.py --self-test
# trinity-enterprise#1382: fail the build unless the OpenCode guard bridge
# imports and decides under its registered flags, and the plugin loads as the
# ES module with a named function export the pinned OpenCode requires.
RUN /usr/local/bin/python3 -I -S /opt/trinity/hooks/opencode-bridge.py --self-test && \
    node -e "import('/opt/trinity/opencode-guard/index.js').then((m) => { if (typeof m.TrinityGuard !== 'function') process.exit(1) }).catch(() => process.exit(1))"

# Add /app to Python path so agent_server module can be imported.
# No trailing separator (trinity-enterprise#1637): an empty entry is the folder
# a program is started in, ahead of the standard library, and a turn that runs
# no commands can still write files into the agent's home. guard002-smoke
# below fails the build if such an entry comes back.
ENV PYTHONPATH="/app"

EXPOSE 22 8000

USER root

# trinity-enterprise#787: fail the build unless every GUARD-002 hook, run exactly
# as the shipped managed file registers it, denies and allows what it should.
# Runs before /logs is created for the agent user and removes what it writes.
RUN /usr/local/bin/python3 -I -S /opt/trinity/hooks/guard002-smoke.py

# abilityai/trinity-enterprise#1494: fail the build unless the pinned CLI puts the
# policy notice in place of every shell line of a skill and a command, under the
# drop-in, the runtime's `--settings` argv (SKILL_SHELL_OFF_ARGS) and both, and
# runs every line in a control with neither (so the check can see a line run).
# Each CLI run is `developer` with no credential and stops at the login check:
# no model, no network. The control moves the drop-in aside; the step fails
# unless it is back as shipped, and the stat below checks it again. The script
# is removed in the same step: a build check that can move the drop-in has no
# place in a running agent.
RUN /usr/local/bin/python3 -I -S /opt/trinity/hooks/skill-shell-smoke.py && \
    rm -f /opt/trinity/hooks/skill-shell-smoke.py && \
    test "$(stat -c '%U:%G %a' /etc/claude-code/managed-settings.d/55-skill-shell.json)" = "root:root 444"

# abilityai/trinity-enterprise#1916: fail the build unless the pinned CLI opens no
# file a message mentions under the runtime's `--settings` argument for a turn
# that may not use mentions (turn_settings_args), and opens it in a control with
# the argument of a turn that may. Reads the CLI's own transcript: no model, no
# network, and each run stops at the login check. A run that proves nothing fails.
RUN /usr/local/bin/python3 -I -S /opt/trinity/hooks/file-mentions-smoke.py && \
    rm -f /opt/trinity/hooks/file-mentions-smoke.py

RUN mkdir -p /workspace /data /logs && \
    chown -R developer:developer /workspace /data /logs && \
    chmod 755 /workspace /data /logs

RUN mkdir -p /tmp/secure && \
    chmod 1777 /tmp/secure

# #1089: writable-layer dir for the subscription-token hot-reload override
# (/var/lib/trinity/oauth-token). Owned by the agent (UID 1000) so the
# agent-server process can write it; on the writable layer (NOT /home/developer)
# so it survives a plain stop+start but is wiped on recreate.
RUN mkdir -p /var/lib/trinity && \
    chown developer:developer /var/lib/trinity

# ent#615: the git credential helper. Trinity used to persist every agent's
# remote as `<scheme>://oauth2:<PAT>@<host>/...`, which put the platform token
# in `.git/config` on the workspace volume AND — because git expands the stored
# URL into `git-remote-https`'s argv — in the container's process table on every
# fetch/push, from where `ps` → the orphan sweep's reaped-cmdline log → Vector →
# the logs API carried it into another agent's context (ent#292, rated P0, was
# the last hop of that chain). Git speaks the credential protocol to a helper
# over stdin/stdout, which never reaches argv and is never persisted.
#
# Registered as `trinity`, NOT as the filename: git prepends `git-credential-`
# to any helper value that is not an absolute path, so `git-credential-trinity`
# resolves to `git-credential-git-credential-trinity` and the helper never runs
# — which, with token-free URLs, is a silent fleet-wide fetch/push outage.
#
# Registered UNSCOPED (no `credential.<base>.`) because `TRINITY_GIT_BASE_URL`
# is a runtime value: a base baked at image-build time can only ever be
# github.com, so a self-hosted install would get no helper at all. The helper
# resolves the allowed origin itself, at request time, and refuses every other
# host. `--replace-all` because `credential.helper` is multi-valued and helper
# lists COMPOSE — a competing helper answering first masks everything.
#
# Root-owned by construction: `/usr/local/bin` and `/etc/gitconfig` are outside
# the agent-writable home. That stops ACCIDENTAL rewrites — an errant `pip
# install`, a template hook, a skill writing to `$HOME`. It is NOT a boundary
# against a deliberate agent: `developer` holds `NOPASSWD:ALL` (see the
# `usermod -aG sudo` above), so `sudo` reaches both paths. And it is not
# confidentiality either — the agent can still read its own `GITHUB_PAT`. The
# structural fix is trinity-enterprise#558 (AAuth).
COPY --chown=root:root ./git-credential-trinity.sh /usr/local/bin/git-credential-trinity
# trinity-enterprise#1278: `gh` wrapper, ahead of /usr/bin/gh on PATH.
COPY --chown=root:root ./gh-trinity.sh /usr/local/bin/gh
RUN chmod 0755 /usr/local/bin/git-credential-trinity /usr/local/bin/gh && \
    git config --system --replace-all credential.helper trinity

# #5416: fail the build unless /app is root-owned and not writable by
# `developer`, its bytecode is current, and the agent server starts from it and
# answers /health, leaving no file behind. Last, so it sees the final image; run
# as `developer`, and removed in the same step.
COPY --chown=root:root ./agent-server-selftest.sh /opt/trinity/agent-server-selftest.sh
RUN runuser -u developer -- /bin/bash /opt/trinity/agent-server-selftest.sh && \
    rm -f /opt/trinity/agent-server-selftest.sh

USER developer

# #4412: the container reports whether the agent server answers, not only
# whether a process exists. Shell form, so the port and the "no server" switch
# are read from the container's environment at check time. An agent started
# without the server (ENABLE_AGENT_UI not "true") is healthy by definition.
# The start period covers startup.sh's work before the server is launched
# (dependency check, first clone); failures inside it are not counted.
HEALTHCHECK --interval=30s --timeout=10s --start-period=300s --retries=3 \
    CMD [ "${ENABLE_AGENT_UI}" != "true" ] || curl -fsS -o /dev/null --max-time 8 "http://127.0.0.1:${AGENT_SERVER_PORT:-8000}/health" || exit 1

CMD ["/app/startup.sh"]

