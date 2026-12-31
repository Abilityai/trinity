"""One path policy for the agent Files surface (trinity-enterprise#820).

Which file classes a path falls in, and which tier may use which verb on each
class. The backend decides the tier (only it can tell callers apart); the agent
server applies the platform floor and checks that a link does not change a
path's class.

VENDORED, BYTE-IDENTICAL (architecture.md Invariant #5):
  src/backend/services/file_path_policy.py
  docker/base-image/agent_server/file_path_policy.py
  docker/base-image/hooks/file_path_policy.py
The agent server ships as its own image and cannot import the backend. Edit
one, copy it to the other; tests/unit/test_ent820_path_policy_parity.py fails
when they differ. Pure stdlib, no imports from either tree.

Paths are POSIX strings. A relative path is read under `home`, as the agent
server reads it. fnmatch's `*` crosses `/`, so `.trinity/backup/*` covers any
depth.
"""
import fnmatch
import posixpath
import re
from typing import NamedTuple, Optional

HOME = "/home/developer"

# --- file classes -----------------------------------------------------------

CREDENTIAL = "credential"
RUNTIME = "runtime"
ALIAS = "alias"
TRINITY_COPY = "trinity_copy"
SECRET_CLASS = "secret_class"
TRINITY = "trinity"
GIT_METADATA = "git_metadata"
SYSTEM = "system"
INSTRUCTIONS = "instructions"
SKILLS = "skills"
RUNS_CODE = "runs_code"
HIDDEN = "hidden"

# Each runtime's login and MCP config (trinity-enterprise#823). Codex keeps
# them in CODEX_HOME = $TMPDIR/codex = ~/.tmp/codex.
RUNTIME_CONFIG_PATTERNS = (
    ".claude.json",
    ".claude/.credentials.json",
    ".gemini/settings.json",
    ".tmp/codex/*",
)
# Never writable through the file routes, owner tier to read (ent#819).
CREDENTIAL_PATH_PATTERNS = (
    ".env",
    ".env.*",
    ".mcp.json",
    ".mcp.json.template",
    ".credentials.enc",
    ".ssh/*",
    ".aws/*",
    ".gcp/*",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".git/config",
    # The subscription token the agent server hot-reloads (#1089). Agent-owned
    # and outside the home, so no home pattern ever reached it (ent#926).
    "/var/lib/trinity/*",
)
# Other spellings of a home-dir path: /proc/self/{cwd,root}/... and /dev/fd/N
# lead back into the home dir.
PATH_ALIAS_PATTERNS = (
    "/proc/*",
    "/dev/*",
)
# Trinity-managed copies that may hold credentials, and the records the agent
# server keeps of its runs (trinity-enterprise#1863): owner tier to read,
# write-denied as TRINITY.
TRINITY_CREDENTIAL_COPY_PATTERNS = (
    ".trinity/git-credential",
    ".trinity/backup/*",
    ".trinity/retained-results/*",
    ".trinity/pending-results/*",
    ".trinity/pending-pull-results/*",
)
# Secret file classes: owner tier to read, writable like any file.
SECRET_FILE_CLASS_PATTERNS = (
    ".kube/config",
    ".config/gcloud/*",
    ".netrc",
    ".git-credentials",
    ".docker/config.json",
    ".config/gh/hosts.yml",
    ".gemini/oauth_creds.json",
    ".codex/auth.json",
    ".codex/.credentials.json",
    # Conversation history the runtimes keep on disk (ent#926): every person's
    # turns with the agent, so a share holder reads only their own through the
    # session routes. Project memory under `.claude/projects` stays readable.
    ".claude/projects/*.jsonl",
    ".claude/history.jsonl",
    ".codex/sessions/*",
    ".codex/history.jsonl",
    # The whole folder (trinity-enterprise#1845): saved tool outputs, prompt
    # logs and plans hold the same text as `chats/`.
    ".gemini/tmp/*",
    # OpenCode's runtime folder, whole, as `.tmp/codex/*` is for Codex
    # (trinity-enterprise#1863). RUNS_CODE_DIRS holds its writes below the owner.
    ".tmp/opencode/*",
    # Tokens and shell history (ent#949): a registry `_authToken`, an upload
    # credential, a cloud-sync remote, a Terraform Cloud token, typed commands.
    ".npmrc",
    ".pypirc",
    ".config/rclone/rclone.conf",
    ".terraform.d/credentials.tfrc.json",
    ".bash_history",
    ".zsh_history",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
)
TRINITY_PATTERNS = (
    ".trinity",
    ".trinity/*",
)
SYSTEM_PATTERNS = (
    "/opt/trinity/*",
    # The guard hooks' own evidence (`/logs/guardrails.jsonl`), agent-owned so
    # the hooks can append; no tool call writes there (ent#926).
    "/logs/*",
    "/etc/claude-code/*",
    "/etc/*",
    "/sys/*",
)
# The agent's standing instructions, per runtime (ent#164, ent#820). A file with
# one of these names is instructions at ANY depth (ruling 2026-11-25,
# trinity-enterprise#978): Claude Code loads a nested `CLAUDE.md` when a turn
# works in that folder, and Gemini CLI and Codex read theirs the same way, so a
# `docs/CLAUDE.md` a shared person wrote would steer a later owner turn there.
# Exact names: the container's filesystem is case-sensitive and the runtimes
# load exactly these. `AGENTS.override.md` is Codex's: it reads it ahead of
# `AGENTS.md` in the same folder (the pinned 0.147.0).
INSTRUCTION_FILE_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", "GEMINI.md")
# `template.yaml` joins them at the top level only (ent#1006): its `metrics:`
# block is what the UI declaration form edits, so it takes the same owner tier
# as CLAUDE.md and the generic Files write is not a back door around the form's
# gate. No runtime reads a nested one. `voice-agent-system-prompt.md` too
# (trinity-enterprise#1579): a voice session reads it as the agent's voice
# prompt whenever none is stored.
INSTRUCTION_FILES = INSTRUCTION_FILE_NAMES + ("template.yaml", "voice-agent-system-prompt.md")
# `.claude` is instructions at ANY depth as well (trinity-enterprise#1579):
# Claude Code loads the rules and skills of a `.claude` inside a subfolder when
# a turn works there, the way it loads a nested `CLAUDE.md` (`_dot_claude`).
INSTRUCTION_DIRS = (".claude",)
INSTRUCTION_NESTED_FILES = (".gemini/GEMINI.md",)
SKILLS_DIR = ".claude/skills"
# The second skills folder OpenCode and Codex read from the home
# (trinity-enterprise#1579), at the top only: both look for it from the start
# folder upward.
SKILLS_DIRS = (SKILLS_DIR, ".agents/skills")
# The agent's published read surface (CLAUDE.md rule 8, #919): the MCP pipeline
# tools list these for anyone with access, so a share holder may list them
# although they sit under the hidden `.trinity`.
PUBLISHED_LIST_DIRS = (".trinity/pipelines", ".trinity/pipeline-state")
# Files the shell, git or PATH run on the agent's behalf (ent#820): editing one
# runs code outside the file guardrails, on the platform's own git sync too.
RUNS_CODE_FILES = (
    ".gitconfig", ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile",
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout",
    # ent#949: `.bashrc` sources it (Debian skel), the reason `.bashrc` is here.
    ".bash_aliases",
    # ent#949: the package indexes `pip install --user` and npm read at boot as
    # the agent — a written `index-url` reaches `.local/lib` one hop earlier.
    ".config/pip/pip.conf", ".pip/pip.conf", ".npmrc",
    # trinity-enterprise#1579: OpenCode's workspace configuration. Its `mcp`
    # block names local programs OpenCode starts, as `.codex` does for Codex.
    "opencode.json", "opencode.jsonc",
)
# `.local/lib` is the Python user-site (`pip install --user` in the base image):
# a `.pth` or `usercustomize.py` there runs at the next `python3` the agent starts.
# ent#949: Gemini CLI loads extensions (which declare MCP server commands) and
# custom commands from the home, and Trinity runs it with `--yolo`.
# trinity-enterprise#978: Codex reads a project `.codex/config.toml` from its
# working directory (the home) above its own settings, and that file can
# declare MCP servers it starts as commands. Trinity keeps Codex's own state in
# CODEX_HOME (`.tmp/codex`, runtime config above), so `.codex` has no platform use.
# trinity-enterprise#1637: Claude Code sources `.claude/shell-snapshots/snapshot-bash-<id>.sh`
# and the scripts under `.claude/session-env/` before every `Bash` command, so
# a function or alias written there runs in every later command, an allowed
# command in a limited turn included.
# trinity-enterprise#1579: OpenCode reads `.opencode/` in the home for the same
# configuration file, for the code it loads as plugins and tools, and for its
# agents, commands and skills.
# trinity-enterprise#1579: the caches package runners start programs from:
# `npx` and `uvx` run what they find there on the next start without checking
# it again, and an MCP server in `.mcp.json` starts that way with the owner's
# next session. (The top-level `scripts` folder is `RUN_FOLDERS`, below.)
# OpenCode's own state folder too: it runs with its cache, data and config
# folders there (`startup.sh`, `opencode_runtime`), so `uvx`, `uv tool` and
# the programs OpenCode itself fetches keep what they start under it.
RUNS_CODE_DIRS = (".config/git", ".local/bin", ".local/lib", ".gemini/extensions", ".gemini/commands",
                  ".codex", ".claude/shell-snapshots", ".claude/session-env", ".opencode",
                  ".npm/_npx", ".cache/uv", ".local/share/uv", ".tmp/opencode")
# The agent server's own code, agent-owned outside the home (ent#926): `/app` is
# on PYTHONPATH, so a `sitecustomize.py` there runs in every python process, and
# `startup.sh` runs at boot.
RUNS_CODE_PATHS = ("/app", "/app/*")
# The folder at the top of the home where agents keep the scripts their skills
# run (trinity-enterprise#1579). Those files run on the owner's turns, so the
# folder, everything under it, and the folder a link of that name leads to
# (`run_folder_targets`) take the owner tier to change. By name: it holds
# before the folder exists too.
RUN_FOLDERS = ("scripts",)
# Build, test and package tools load code from the folder they start in, by
# file name: each launcher here, and the names it loads. Build and test files
# take the owner tier to change: the union is matched on the file name at any
# depth (as `INSTRUCTION_FILE_NAMES` is), case-sensitive, a folder of that name
# included. This map is the source of truth; every name in
# `command_allow_list.LAUNCHERS` is either a key here or in `NO_TREE_CODE` with
# its reason (`tests/unit/test_ent1967_code_loaders.py`).
_NODE_TOOL_CONFIGS = ("jest.config.*", "vitest.config.*", "vitest.workspace.*", "vite.config.*",
                      "eslint.config.*", ".eslintrc.js", ".eslintrc.cjs", "babel.config.*", ".babelrc",
                      ".babelrc.*", "webpack.config.*", "next.config.*", ".mocharc.*",
                      "playwright.config.*", "playwright-ct.config.*", "karma.conf.*",
                      "rollup.config.*", "postcss.config.*", ".postcssrc", ".postcssrc.*",
                      "tailwind.config.*", ".prettierrc", ".prettierrc.*", "prettier.config.*",
                      ".lintstagedrc", ".lintstagedrc.*", "lint-staged.config.*", "ava.config.*",
                      "cypress.config.*", "cypress.json", "*.test.*", "*.spec.*", "__tests__")
CODE_LOADERS = {
    "make": ("Makefile", "GNUmakefile", "makefile", "*.mk"),
    "python": ("sitecustomize.py", "usercustomize.py", "pytest.py", "pytest", "pip.py", "pip",
               "tox.py", "nox.py", "build.py", "setuptools.py", "setuptools"),
    "pytest": ("conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini",
               "setup.cfg", "pyproject.toml", "test_*.py", "*_test.py", "__init__.py", "__pycache__",
               "*.pyc", "*.pyo"),
    "pip": ("setup.py", "setup.cfg", "pyproject.toml", "requirements*.txt", "requirements",
            "constraints*.txt", "hatch.toml", "hatch_build.py", ".venv", "venv", "site-packages",
            ".config/pip", ".pip"),
    "pipenv": ("Pipfile", "Pipfile.lock", "setup.py", "setup.cfg", "pyproject.toml"),
    "pipx": ("setup.py", "setup.cfg", "pyproject.toml"),
    "uv": ("setup.py", "setup.cfg", "pyproject.toml", "uv.lock", "requirements*.txt", "requirements",
           "hatch.toml", "hatch_build.py", ".venv", "venv", "site-packages", "uv.toml",
           ".config/uv", ".python-version", ".python-versions"),
    "uvx": ("setup.py", "setup.cfg", "pyproject.toml", "uv.toml", ".config/uv", ".python-version"),
    "poetry": ("pyproject.toml", "poetry.lock", "poetry.toml", "build.py", ".venv", "venv",
               "site-packages", ".config/pypoetry"),
    "conda": ("environment.yml", "environment.yaml", "requirements*.txt", "requirements", ".condarc",
              "condarc"),
    "mamba": ("environment.yml", "environment.yaml", "requirements*.txt", "requirements", ".condarc",
              "condarc", ".mambarc"),
    "tox": ("tox.ini", "tox.toml", "toxfile.py", "setup.py", "setup.cfg", "pyproject.toml"),
    "nox": ("noxfile.py",),
    "npm": ("package.json", "package-lock.json", "npm-shrinkwrap.json", ".npmrc", "node_modules",
            "binding.gyp", ".cache/node-gyp", ".husky") + _NODE_TOOL_CONFIGS,
    "npx": ("package.json", ".npmrc", "node_modules", "binding.gyp", ".cache/node-gyp") + _NODE_TOOL_CONFIGS,
    "pnpm": ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", ".pnpmfile.cjs", ".pnpmfile.mjs",
             ".npmrc", "node_modules", "binding.gyp"),
    "pnpx": ("package.json", ".npmrc"),
    "yarn": ("package.json", "yarn.lock", ".yarnrc", ".yarnrc.yml", ".yarn", ".pnp.cjs",
             ".pnp.loader.mjs", "node_modules", "binding.gyp"),
    "yarnpkg": ("package.json", "yarn.lock", ".yarnrc", ".yarnrc.yml", ".yarn", ".pnp.cjs",
                ".pnp.loader.mjs", "node_modules", "binding.gyp"),
    "corepack": ("package.json", ".corepack.env"),
    "bunx": ("package.json", "bunfig.toml", ".bunfig.toml", "node_modules"),
    "docker": ("Dockerfile", "Containerfile", "*.Dockerfile", "compose.yaml", "compose.yml",
               "docker-compose.yml", "docker-compose.yaml", "compose.override.yaml",
               "compose.override.yml", "docker-compose.override.yml", "docker-compose.override.yaml",
               "docker-bake.hcl", "docker-bake.json", "docker-bake.override.hcl",
               "docker-bake.override.json", ".docker"),
    "podman": ("Dockerfile", "Containerfile", "*.Dockerfile", "compose.yaml", "compose.yml",
               "docker-compose.yml", "docker-compose.yaml", "compose.override.yaml",
               "compose.override.yml", "docker-compose.override.yml", "docker-compose.override.yaml",
               "docker-bake.hcl", "docker-bake.json", "docker-bake.override.hcl",
               "docker-bake.override.json", ".docker"),
    "just": ("justfile", "Justfile", ".justfile"),
    "rake": ("Rakefile", "rakefile", "Rakefile.rb", "rakefile.rb", "*.rake", "rakelib", "Gemfile",
             "Gemfile.lock", "gems.rb", "gems.locked", ".bundle"),
    "cargo": ("Cargo.toml", "build.rs", ".cargo", "rust-toolchain", "rust-toolchain.toml"),
    "go": ("go.mod", "go.work", "*.go", "vendor", ".config/go"),
    "cmake": ("CMakeLists.txt", "*.cmake", "CMakePresets.json", "CMakeUserPresets.json", "CMakeCache.txt"),
    "gradle": ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
               "gradlew", "init.gradle", "gradle-wrapper.properties", "buildSrc", "gradle/wrapper",
               "gradle.properties", ".gradle"),
    "mvn": ("pom.xml", "mvnw", ".mvn", ".m2"),
    "task": ("Taskfile.yml", "Taskfile.yaml", "taskfile.yml", "taskfile.yaml", "Taskfile.dist.yml",
             "Taskfile.dist.yaml", "taskfile.dist.yml", "taskfile.dist.yaml"),
    "direnv": (".envrc", ".config/direnv"),
    "mise": (".mise.toml", "mise.toml", ".tool-versions", "mise.local.toml", ".mise.local.toml",
             "mise.*.toml", ".mise.*.toml", ".mise", "mise/config.toml", ".config/mise.toml",
             ".config/mise", "mise-tasks", ".mise-tasks"),
    "pre-commit": (".pre-commit-config.yaml", ".pre-commit-config.yml"),
    "gdb": (".gdbinit", ".gdbearlyinit", ".config/gdb"),
    "tmux": (".tmux.conf", ".config/tmux"),
    "screen": (".screenrc",),
    "less": (".lesskey", ".less", ".config/lesskey"),
    "emacs": (".dir-locals.el", ".dir-locals-2.el", ".emacs", ".emacs.el", ".emacs.d",
              ".config/emacs"),
}
# Launchers in `command_allow_list.LAUNCHERS` that load no code from the folder
# they start in by a file name, each with the reason.
NO_TREE_CODE = {
    **{n: "runs the program it is given, reads no file of its own from the folder"
       for n in ("env", "sudo", "su", "doas", "xargs", "nohup", "setsid", "timeout", "nice",
                 "ionice", "chrt", "stdbuf", "time", "watch", "strace", "ltrace", "script",
                 "expect", "unbuffer", "flock", "parallel", "find", "awk", "gawk", "mawk",
                 "nawk", "sed", "busybox", "chroot", "unshare", "nsenter", "systemd-run", "at",
                 "crontab", "tar", "man", "more", "ed", "nano", "kubectl")},
    "ssh": "reads its settings from `.ssh`, a path no tier below the owner writes",
    "git": "its settings files are RUNS_CODE_FILES / `.config/git`, its metadata protected",
    "vi": "reads a folder `.exrc` only with `exrc` set, off by default",
    "vim": "reads a folder `.exrc` / `.vimrc` only with `exrc` set, off by default",
    "nvim": "reads a folder `.nvim.lua` / `.exrc` only with `exrc` set and the file trusted",
}
# Loaded by suffix at any depth: none yet. One later entry holds every file a
# test run or a build imports by module name.
CODE_SUFFIXES = ()
CODE_LOADER_NAMES = frozenset(n for names in CODE_LOADERS.values() for n in names
                              if "*" not in n and "/" not in n)
CODE_LOADER_GLOBS = tuple(sorted({n for names in CODE_LOADERS.values() for n in names
                                  if "*" in n and "/" not in n}))
# Two or more folder levels (`gradle/wrapper`), matched as whole components at any depth.
CODE_LOADER_PATHS = tuple(sorted({n for names in CODE_LOADERS.values() for n in names if "/" in n}))
# The name an upload of a held name is saved under (`<name>.upload`): no tool
# loads it, though a pattern such as `*.test.*` would match it.
INERT_UPLOAD_SUFFIX = ".upload"


def is_code_loader(name: str) -> bool:
    """Does a build, test or package tool load a file called `name` (a bare
    file name, or a folder of that name) from its working tree?"""
    if name.endswith(INERT_UPLOAD_SUFFIX):
        return False
    return (name in CODE_LOADER_NAMES
            or any(fnmatch.fnmatchcase(name, g) for g in CODE_LOADER_GLOBS)
            or bool(CODE_SUFFIXES and name.endswith(CODE_SUFFIXES)))


def is_code_loader_path(rel: str) -> bool:
    """Is any component of `rel` (relative to the home) a held name or one of
    the held folders, or does it hold a `CODE_LOADER_PATHS` sequence? A file
    inside `node_modules` is loaded as surely as `package.json`, and a write
    that would make a parent folder of a held name is held as the
    folder-create route is."""
    parts = [p for p in rel.split("/") if p]
    if any(is_code_loader(p) for p in parts):
        return True
    joined = "/" + "/".join(parts) + "/"
    return any(f"/{seq}/" in joined for seq in CODE_LOADER_PATHS)

# The agent server's platform floor: what its routes never write or delete,
# for every caller, the platform included (it cannot tell callers apart). By
# NAME, on the path or any parent. A deliberate SUBSET of the backend route
# floor: platform writers reach the agent server directly and write paths the
# user routes refuse (read-only mode writes `.claude/settings.local.json`).
AGENT_SERVER_EDIT_PROTECTED_NAMES = (
    ".trinity",
    ".git",
    ".gitignore",
    ".env",
    ".mcp.json",
    ".mcp.json.template",
    ".credentials.enc",
    ".claude.json",
    ".credentials.json",
)
# `CLAUDE.md` is deletable by no one through these routes; it stays editable
# (the owner edits instructions, the backend tiers that).
AGENT_SERVER_DELETE_PROTECTED_NAMES = (
    "CLAUDE.md",
    ".trinity",
    ".git",
    ".gitignore",
    ".env",
    ".mcp.json",
    ".mcp.json.template",
    ".credentials.enc",
    ".claude.json",
    ".credentials.json",
)
# Runtime config matched on the RESOLVED path by the agent server (#823).
AGENT_SERVER_RUNTIME_CONFIG_RELPATHS = (
    ".claude.json",
    ".claude/.credentials.json",
    ".gemini/settings.json",
    ".tmp/codex",
)

_CLASS_PATTERNS = (
    (CREDENTIAL, CREDENTIAL_PATH_PATTERNS),
    (RUNTIME, RUNTIME_CONFIG_PATTERNS),
    (ALIAS, PATH_ALIAS_PATTERNS),
    (TRINITY_COPY, TRINITY_CREDENTIAL_COPY_PATTERNS),
    (SECRET_CLASS, SECRET_FILE_CLASS_PATTERNS),
    (TRINITY, TRINITY_PATTERNS),
    (SYSTEM, SYSTEM_PATTERNS),
    (RUNS_CODE, RUNS_CODE_PATHS),
)

# The backend route floors.
WRITE_DENY_CLASSES = frozenset({CREDENTIAL, RUNTIME, ALIAS, TRINITY, GIT_METADATA, SYSTEM})
OWNER_TIER_READ_CLASSES = frozenset({CREDENTIAL, RUNTIME, ALIAS, TRINITY_COPY, SECRET_CLASS})

# The pattern lists the write floor is built from, for the anchor set below and
# for the guardrails-baseline.json parity test.
FILE_WRITE_DENY_PATTERNS = (
    CREDENTIAL_PATH_PATTERNS + RUNTIME_CONFIG_PATTERNS + TRINITY_PATTERNS
    + (".git/*", ".gitignore") + SYSTEM_PATTERNS + PATH_ALIAS_PATTERNS
)


# --- normalisation and classification --------------------------------------

def normalize(raw: str, home: str = HOME) -> str:
    """A user path reduced to a stable absolute form, lexically (no FS access).

    Relative paths are anchored at `home`. Leading slashes are collapsed first:
    posixpath.normpath keeps exactly two, Linux reads them as one (ent#792).
    An empty path normalises to "" (callers fail closed on it).
    """
    if not raw:
        return ""
    if raw.startswith("/"):
        return posixpath.normpath("/" + raw.lstrip("/"))
    return posixpath.normpath(posixpath.join(home, raw))


def _rel_to_home(normalized: str, home: str) -> Optional[str]:
    """`normalized` relative to `home`; "" for home itself; None outside it."""
    if normalized == home:
        return ""
    if normalized.startswith(home + "/"):
        return normalized[len(home) + 1:]
    return None


_COMPILED: dict = {}


def _compiled(patterns) -> "re.Pattern":
    """One regex per pattern tuple (fnmatch semantics), built once."""
    key = tuple(patterns)
    rx = _COMPILED.get(key)
    if rx is None:
        rx = _COMPILED[key] = re.compile("|".join(fnmatch.translate(p) for p in key))
    return rx


def matches_any(normalized: str, patterns, home: str = HOME) -> bool:
    """Basename, full-path or home-relative glob match (mirrors the file
    guardrail hook). `normalized` is the output of `normalize`."""
    if not normalized or not patterns:
        return False
    rx = _compiled(patterns)
    rel = _rel_to_home(normalized, home) or ""
    return bool(rx.match(posixpath.basename(normalized)) or rx.match(normalized)
                or (rel and rx.match(rel)))


def _under(rel: str, prefix: str) -> bool:
    return rel == prefix or rel.startswith(prefix + "/")


def _dot_claude(rel: str) -> Optional[str]:
    """`rel` from its first `.claude` folder on (`docs/.claude/rules/a.md` is
    `.claude/rules/a.md`), or None when it lies in none."""
    parts = rel.split("/")
    for i, part in enumerate(parts):
        if part in INSTRUCTION_DIRS:
            return "/".join(parts[i:])
    return None


def _is_git_metadata(normalized: str) -> bool:
    """`.git` or `.gitignore` at any depth, and a bare repository's `config` /
    `hooks/**` (a directory whose name ends in `.git`)."""
    parts = [p for p in normalized.split("/") if p]
    if any(p == ".git" for p in parts) or (parts and parts[-1] == ".gitignore"):
        return True
    for i, part in enumerate(parts[:-1]):
        if part.endswith(".git"):
            rest = parts[i + 1:]
            if rest[0] == "hooks" or rest == ["config"]:
                return True
    return False


# Hidden names at the top of the home that `lock_hidden` leaves as they are:
# the temp folder (`TMPDIR`; the platform tells every agent to put scratch
# files there) and `.claude`, which has its own classes above (instructions,
# skills, the shell snapshots) and its own grants for an agent's key.
HIDDEN_LOCK_EXEMPT = (".tmp", ".claude")


def _locked(normalized: str, home: str, owner_dirs, lock_hidden: bool, include_ancestors: bool) -> bool:
    """Is `normalized` kept at owner tier by the agent's allowed commands
    (trinity-enterprise#1637)? Under a folder an allowed command runs or loads
    from (`owner_dirs`, absolute), above one for a DELETE, or, with
    `lock_hidden`, under a hidden name at the top of the home (rc files, package
    caches and tool-managed interpreters live there)."""
    head = normalized.rstrip("/")
    for folder in owner_dirs or ():
        folder = folder.rstrip("/")
        if head == folder or head.startswith(folder + "/"):
            return True
        if include_ancestors and folder.startswith(head + "/"):
            return True
    if lock_hidden:
        rel = _rel_to_home(normalized, home)
        top = rel.split("/", 1)[0] if rel else ""
        if top.startswith(".") and top not in HIDDEN_LOCK_EXEMPT:
            return True
    return False


# Which of the two locks covers a path. `decide` has already said no; only the
# words of the refusal depend on this.
COMMAND_FOLDER_LOCK = "allowed_command_folder"
HIDDEN_PATH_LOCK = "allowed_command_hidden_path"


def lock_rule(verb: str, path: str, home: str = HOME, *, owner_dirs=(), lock_hidden: bool = False) -> Optional[str]:
    """The lock of the agent's allowed commands that keeps `path` at owner
    tier: a folder a command runs from (for a DELETE, also a folder above
    one), a hidden name at the top of the home, or none. A listed folder that
    is itself hidden is a listed folder."""
    normalized = normalize(path, home)
    if not normalized:
        return None
    if owner_dirs and _locked(normalized, home, owner_dirs, False, verb == DELETE):
        return COMMAND_FOLDER_LOCK
    if lock_hidden and _locked(normalized, home, (), True, False):
        return HIDDEN_PATH_LOCK
    return None


# What stays as it is when the home itself is a run folder: where files people
# send the agent land, and the names `lock_hidden` leaves alone for the same
# reasons (the temp folder; `.claude`, which has its own classes and grants).
RUN_HOME_EXEMPT = ("uploads",) + HIDDEN_LOCK_EXEMPT

# A run folder the agent's text does not fix comes as a pattern
# (`command_allow_list.run_hold`, which spells these two the same): every path
# under the root before the marker that is, or lies under, one whose path ends
# in the parts after `RUN_ANYWHERE` (`<root>/**/tools/*`, `<root>/**/run.py`),
# or that starts with the parts after `RUN_AT_TOP` (`<root>/./*.py`). Each part
# may hold `*` and `?`, which stop at a slash. Neither marker is in a path
# `normalize` gives, so a folder named as it is never reads as one.
RUN_ANYWHERE = "/**/"
RUN_AT_TOP = "/./"


def _run_pattern(normalized: str, entry: str, include_ancestors: bool) -> bool:
    """Does the pattern `entry` hold `normalized`? A `RUN_ANYWHERE` pattern
    never reaches under the home's own `.claude`, which has its own classes;
    whether a folder above a match may be deleted is for the caller, which
    can look inside it. A `RUN_AT_TOP` pattern holds a folder above a match
    for a DELETE, as `_locked` does."""
    anywhere = RUN_ANYWHERE in entry
    head, _, tail = entry.partition(RUN_ANYWHERE if anywhere else RUN_AT_TOP)
    head = head.rstrip("/")
    if normalized != head and not normalized.startswith(head + "/"):
        return False
    rel = normalized[len(head) + 1:]
    parts = rel.split("/") if rel else []
    want = [part for part in tail.split("/") if part]
    if anywhere:
        if want and want[-1] == "*":
            want = want[:-1]   # `<end>/*`: the folder and everything under it
        if not want or _under(rel, ".claude"):
            return False
        return any(all(fnmatch.fnmatchcase(parts[i + j], glob) for j, glob in enumerate(want))
                   for i in range(len(parts) - len(want) + 1))
    if len(parts) < len(want) and not include_ancestors:
        return False
    return bool(want) and all(fnmatch.fnmatchcase(part, glob) for part, glob in zip(parts, want))


def _runs(normalized: str, home: str, run_dirs, include_ancestors: bool) -> bool:
    """Is `normalized` among the files the agent runs (trinity-enterprise#1579)?
    Under a folder its own skills, commands or instructions run a script from,
    or one its template declares (`run_dirs`, absolute; a single file counts as
    its own folder), or above one for a DELETE; or held by a pattern
    (`_run_pattern`). The home itself as a run folder says the folders could
    not be worked out, or that the template declares all of it: then
    everything in the home is one, except `RUN_HOME_EXEMPT`."""
    root = home.rstrip("/")
    patterns = [entry for entry in run_dirs if RUN_ANYWHERE in entry or RUN_AT_TOP in entry]
    named = [folder for folder in run_dirs if folder.rstrip("/") != root and folder not in patterns]
    if len(named) + len(patterns) != len(run_dirs):
        rel = _rel_to_home(normalized, home)
        if rel is not None and rel.split("/", 1)[0] not in RUN_HOME_EXEMPT:
            return True
    if any(_run_pattern(normalized, entry, include_ancestors) for entry in patterns):
        return True
    return _locked(normalized, home, named, False, include_ancestors)


def classes(path: str, home: str = HOME, *, include_ancestors: bool = False,
            owner_dirs=(), lock_hidden: bool = False, run_dirs=()) -> frozenset:
    """Every class `path` falls in. With `include_ancestors` (DELETE), a
    directory ABOVE an instruction, skills or runs-code location counts as that
    class too: deleting `.claude` removes the instructions as surely.

    `owner_dirs` and `lock_hidden` are the agent's own locks (`_locked`): a
    path they cover is code the agent runs for whoever talks to it, RUNS_CODE.
    `run_dirs` are the folders the agent runs scripts from (`_runs`): RUNS_CODE
    too. With none of the three, every answer is what it was before they existed."""
    normalized = normalize(path, home)
    if not normalized:
        return frozenset()
    found = {name for name, patterns in _CLASS_PATTERNS if matches_any(normalized, patterns, home)}
    if _is_git_metadata(normalized):
        found.add(GIT_METADATA)
    if (owner_dirs or lock_hidden) and _locked(normalized, home, owner_dirs, lock_hidden, include_ancestors):
        found.add(RUNS_CODE)
    if run_dirs and _runs(normalized, home, run_dirs, include_ancestors):
        found.add(RUNS_CODE)
    rel = _rel_to_home(normalized, home)
    if rel is None:
        # A directory above the home (`/`, `/home`) holds all of it.
        if include_ancestors and home.startswith(normalized.rstrip("/") + "/"):
            found |= {INSTRUCTIONS, SKILLS, RUNS_CODE}
        return frozenset(found)
    if rel and any(p.startswith(".") for p in rel.split("/")):
        found.add(HIDDEN)
    instruction_roots = INSTRUCTION_FILES + INSTRUCTION_NESTED_FILES
    inside = _dot_claude(rel)
    skills = (inside is not None and _under(inside, SKILLS_DIR)) or any(_under(rel, d) for d in SKILLS_DIRS)
    if (rel in instruction_roots
            or posixpath.basename(rel) in INSTRUCTION_FILE_NAMES
            or (inside is not None and not skills)):
        found.add(INSTRUCTIONS)
    if skills:
        found.add(SKILLS)
    if rel in RUNS_CODE_FILES or any(_under(rel, d) for d in RUNS_CODE_DIRS + RUN_FOLDERS):
        found.add(RUNS_CODE)
    if rel and is_code_loader_path(rel):
        found.add(RUNS_CODE)
    if include_ancestors:
        above = (lambda target: rel == "" or target.startswith(rel + "/"))
        if any(above(t) for t in instruction_roots + INSTRUCTION_DIRS):
            found.add(INSTRUCTIONS)
        if any(above(d) for d in SKILLS_DIRS):
            found.add(SKILLS)
        if any(above(t) for t in RUNS_CODE_FILES + RUNS_CODE_DIRS + RUN_FOLDERS):
            found.add(RUNS_CODE)
    return frozenset(found)


def run_folder_targets(home: str, resolve) -> tuple:
    """Where each run folder really lies, when it is a link: the same files
    by another name. Absolute paths; empty when none is a link. `resolve` is
    the caller's `os.path.realpath` (this module never reads the disk; only
    the agent server and the turn guard know the real tree). A name that
    cannot be resolved holds the whole home (never open on a guess)."""
    found = []
    for name in RUN_FOLDERS:
        lexical = posixpath.join(home, name)
        try:
            real = resolve(lexical)
        except Exception:  # noqa: BLE001 - any failure holds more, never less
            real = home
        if real != lexical:
            found.append(real)
    return tuple(found)


def in_run_folder(path: str, home: str = HOME, *, verb: str = "write", linked=()) -> bool:
    """Is `path` in a run folder, by name or (with `linked`, from
    `run_folder_targets`) where a run folder's link leads? For a DELETE, a
    folder above one counts too."""
    normalized = normalize(path, home)
    if not normalized:
        return False
    ancestors = verb == DELETE
    rel = _rel_to_home(normalized, home)
    if rel is not None and any(_under(rel, d) or (ancestors and (rel == "" or d.startswith(rel + "/")))
                               for d in RUN_FOLDERS):
        return True
    return bool(linked) and _locked(normalized, home, linked, False, ancestors)


# --- the backend route floors ----------------------------------------------

def deny_anchor(pattern: str, home: str = HOME) -> str:
    """The fixed directory (or file) a path-anchored deny pattern lives under:
    its literal prefix, cut back to the last `/` before the first glob char.
    Relative patterns are anchored at `home`."""
    glob_at = min((i for i, c in enumerate(pattern) if c in "*?["), default=None)
    head = pattern if glob_at is None else pattern[:pattern.rfind("/", 0, glob_at) + 1]
    if not head.startswith("/"):
        head = posixpath.join(home, head)
    return head.rstrip("/") or "/"


DENY_ANCHORS = tuple(deny_anchor(p) for p in FILE_WRITE_DENY_PATTERNS if "/" in p)


def write_denied(path: str, home: str = HOME) -> bool:
    """The route write floor: refused for every caller. Fails closed on ""."""
    if not normalize(path, home):
        return True
    return bool(classes(path, home) & WRITE_DENY_CLASSES)


def _holds_anchor(normalized: str, home: str) -> bool:
    head = normalized.rstrip("/")
    anchors = DENY_ANCHORS if home == HOME else tuple(
        deny_anchor(p, home) for p in FILE_WRITE_DENY_PATTERNS if "/" in p)
    return any(a == head or a.startswith(head + "/") for a in anchors)


# Deletable by no one, though writable (the agent server refuses these by name).
DELETE_DENY_NAMES = ("CLAUDE.md",)


def delete_denied(path: str, home: str = HOME) -> bool:
    """The route delete floor: the write floor, a name no one deletes, plus any
    directory that holds a path-anchored protected location (ent#792). `/`
    holds every anchor."""
    normalized = normalize(path, home)
    return (write_denied(path, home) or posixpath.basename(normalized) in DELETE_DENY_NAMES
            or _holds_anchor(normalized, home))


def owner_tier_read(path: str, home: str = HOME) -> bool:
    """Reading `path` takes the owner tier (ent#819). Fails closed on ""."""
    if not normalize(path, home):
        return True
    return bool(classes(path, home) & OWNER_TIER_READ_CLASSES)


# --- tier x verb -------------------------------------------------------------

OWNER = "owner"   # a person who is the agent's owner, or an admin
SHARE = "share"   # a person the agent is shared with
KEY = "key"       # an agent, system, connector or ops key

LIST, READ, WRITE, DELETE = "list", "read", "write", "delete"
VERBS = (LIST, READ, WRITE, DELETE)
TIERS = (OWNER, SHARE, KEY)

PROTECTED = "protected_path"
OWNER_TIER = "owner_tier_path"
PERSON_REQUIRED = "person_required"

class Verdict(NamedTuple):
    allowed: bool
    code: Optional[str] = None


ALLOW = Verdict(True)


def decide(tier: str, verb: str, path: str, home: str = HOME, *,
           owner_dirs=(), lock_hidden: bool = False, run_dirs=()) -> Verdict:
    """May `tier` use `verb` on `path`? The one table the Files routes follow.

    Capabilities are not decided here: an agent key that clears this still
    needs `instructions.manage` / `skills.manage` for those classes (ent#164,
    ent#596), which the backend enforces with its own audit row.
    """
    if tier not in TIERS or verb not in VERBS:
        raise ValueError(f"unknown tier/verb: {tier!r}/{verb!r}")
    normalized = normalize(path, home)
    locks = {"owner_dirs": owner_dirs, "lock_hidden": lock_hidden, "run_dirs": run_dirs}
    found = classes(normalized, home, **locks) if normalized else frozenset()
    above = (classes(normalized, home, include_ancestors=True, **locks)
             if (normalized and verb == DELETE) else found)
    return _decide(tier, verb, normalized, found, above, home)


def _decide(tier, verb, normalized, found, above, home) -> Verdict:
    if verb == READ:
        if (normalized and not found & OWNER_TIER_READ_CLASSES) or tier == OWNER:
            return ALLOW
        return Verdict(False, PERSON_REQUIRED if tier == KEY else OWNER_TIER)
    if verb == LIST:
        if tier == SHARE and (not normalized or found & OWNER_TIER_READ_CLASSES
                              or (HIDDEN in found and not _published(normalized, home))):
            return Verdict(False, OWNER_TIER)
        return ALLOW
    if not normalized or found & WRITE_DENY_CLASSES:
        return Verdict(False, PROTECTED)
    if verb == DELETE and (posixpath.basename(normalized) in DELETE_DENY_NAMES
                           or _holds_anchor(normalized, home)):
        return Verdict(False, PROTECTED)
    scoped = above if verb == DELETE else found
    if tier == OWNER:
        return ALLOW
    if tier == SHARE and scoped & {INSTRUCTIONS, SKILLS, RUNS_CODE}:
        return Verdict(False, OWNER_TIER)
    if tier == KEY and RUNS_CODE in scoped:
        return Verdict(False, PROTECTED)
    return ALLOW


def _published(normalized: str, home: str) -> bool:
    rel = _rel_to_home(normalized, home)
    return rel is not None and any(_under(rel, d) for d in PUBLISHED_LIST_DIRS)


def restricted_verbs(tier: str, path: str, home: str = HOME, *, is_dir: bool = False,
                     owner_dirs=(), lock_hidden: bool = False, run_dirs=()) -> list:
    """The verbs `tier` may NOT use on a listed node, for the Files tab.
    Classifies the path once (a listing can hold thousands of nodes)."""
    normalized = normalize(path, home)
    locks = {"owner_dirs": owner_dirs, "lock_hidden": lock_hidden, "run_dirs": run_dirs}
    found = classes(normalized, home, **locks) if normalized else frozenset()
    above = (classes(normalized, home, include_ancestors=True, **locks)
             if (normalized and is_dir) else found)
    verbs = (WRITE, DELETE) if is_dir else (READ, WRITE, DELETE)
    return [v for v in verbs if not _decide(tier, v, normalized, found, above, home).allowed]


# --- the agent server's platform floor --------------------------------------

def agent_server_edit_protected(rel: str) -> bool:
    """By name, on the path or any parent: the agent server never writes it
    (the `.trinity` platform exception is the caller's)."""
    parts = [p for p in rel.split("/") if p]
    return bool(set(parts) & set(AGENT_SERVER_EDIT_PROTECTED_NAMES)) or _is_git_metadata("/" + rel)


def agent_server_delete_protected(rel: str) -> bool:
    parts = [p for p in rel.split("/") if p]
    return bool(set(parts) & set(AGENT_SERVER_DELETE_PROTECTED_NAMES)) or _is_git_metadata("/" + rel)


def agent_server_touches_runtime_config(rel: str, *, include_ancestors: bool) -> bool:
    """`rel` (home-relative, resolved) is runtime config or under it; with
    `include_ancestors` (DELETE), also a directory above one."""
    rel = rel.strip("/")
    for target in AGENT_SERVER_RUNTIME_CONFIG_RELPATHS:
        if _under(rel, target):
            return True
        if include_ancestors and (rel == "" or target.startswith(rel + "/")):
            return True
    return False


def same_class(lexical: str, resolved: str, home: str = HOME, *, verb: Optional[str] = None) -> bool:
    """A link may not change what a path is (ent#820). The class set of the
    path the caller named must equal that of the path it resolves to, and with
    `verb`, so must every tier's verdict for that verb — the backend decided on
    the named path. Comparing the verdicts, not only the classes, is what
    catches a link to the home itself: `ws/l/.ssh` and `~/.ssh` are both just
    "hidden", but only the second holds a protected anchor."""
    if classes(lexical, home) != classes(resolved, home):
        return False
    if verb is None:
        return True
    return all(decide(t, verb, lexical, home) == decide(t, verb, resolved, home) for t in TIERS)
