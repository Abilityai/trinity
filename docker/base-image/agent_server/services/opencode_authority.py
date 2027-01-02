"""What an OpenCode turn may take from the agent's own files (trinity-enterprise#1385).

The rule from trinity-enterprise#1001 holds on OpenCode too: a file the agent
can write does not decide where the runtime sends its model calls, with which
key, which plugins or tools it loads, whether a session is shared, or whether a
tool the platform denied comes back. The agent's files are its ``.env``, its
workspace (``~/opencode.json``, ``~/.opencode/``) and the OpenCode state under
the agent-writable ``$AGENT_TMPDIR``; an agent that uses its passwordless
``sudo`` is out of scope, as on every other runtime.

Three pieces live here, all pure apart from the reads in ``check_sources``:

* ``top_layer_content`` builds the document the runtime hands OpenCode as
  ``OPENCODE_CONFIG_CONTENT``, the layer that merges after every config file
  OpenCode reads. It pins sharing off, the providers a turn may load, each
  provider's driver and endpoint, the shell program (``TURN_SHELL``), and the
  turn's own primary agent (a fresh random name each attempt) with the turn's
  denies on it, and switches snapshots and OpenCode's session-title call off
  on every turn. Rules on the agent
  that runs a turn are evaluated after every config ``permission``, so a
  workspace agent definition or ``permission`` block cannot re-open a denied
  tool. The command a turn runs is pinned there too, with the platform's own
  template, so no workspace layer can replace it.
* ``check_sources`` refuses a turn, before any process starts, when an
  agent-writable source holds what no later layer can take back: an MCP server
  named like Trinity's own (trinity-enterprise#1900), a plugin or a
  custom tool, front matter OpenCode would run, a workspace config setting
  outside the classified set (``WORKSPACE_KEYS_KEPT``), a remote ``wellknown`` auth entry, an
  auth entry that names an account for the turn's provider (trinity-enterprise#1914), a
  signed-in console account, a resumed session that stores an allow rule, or,
  on every turn, what a command runs or reads in with no tool call and so no
  guardrail hook (trinity-enterprise#1382): a shell block or a file named with
  ``@`` (both looked for in the command's text after OpenCode puts the
  arguments into it, as ``expand_command_template`` does), or a colon in the
  command's name; and what a workspace config reads in with no hook: an
  ``instructions`` file or address other than the instruction files OpenCode
  reads anyway, and a ``{file:…}`` substitution. It reads, never writes, and fails closed: a source it cannot read or
  parse is a refusal, except a folder this user may not list, which OpenCode,
  running as the same user, cannot list either.
* ``protect_substitutions`` keeps text the platform serialises from being read
  as OpenCode's ``{env:…}`` / ``{file:…}`` substitutions, which OpenCode applies
  to the raw config text before parsing it.

Facts read from the OpenCode source at the pinned version
(``VERIFIED_OPENCODE_VERSION``) and the provider SDKs it bundles; the image's
``ARG OPENCODE_VERSION`` is held to it by
``tests/unit/test_ent1385_opencode_authority.py``. Before moving that pin,
re-check each fact on the new version:

* config layers merge in this order: a ``wellknown`` auth entry's remote
  config, the global file (the per-turn ``XDG_CONFIG_HOME``),
  ``OPENCODE_CONFIG``, project ``opencode.json[c]``, every ``.opencode``
  directory (``~/.opencode`` always), then ``OPENCODE_CONFIG_CONTENT``; after
  it only an active console account's org config, the managed
  ``/etc/opencode`` files (writable only with sudo) and ``OPENCODE_PERMISSION``;
* arrays are replaced on merge, except ``instructions`` and ``plugin``, which
  are concatenated, so no later layer can remove a plugin;
* an ``mcp`` entry is merged by server name across those layers, and the per-turn
  config that holds Trinity's own is the global file, so a workspace entry of the
  same name is merged over it; the v2 spelling ``mcp.servers.<name>`` is lowered
  into the same map (``normalizeMcp`` in ``config/v2-compat.ts``);
* the v1 loader lowers the v2 spellings it knows (``skills`` as a list,
  ``agents``, ``commands``, ``snapshots``, ``media``) into v1 keys before it
  validates a file, and ignores keys it does not know;
* a second reader, the v2 config system (``packages/core/src/config.ts``),
  reads the same ``opencode.json[c]`` files and ``.opencode`` directories with
  no substitution and no ``OPENCODE_CONFIG_CONTENT``, and acts on them in the
  same process: it imports each ``plugins`` entry and
  ``{plugin,plugins}/*.{ts,js}``, loads skills from ``skills`` and from
  ``{skill,skills}/{*.md,**/SKILL.md}``, and parses ``{agent,agents}/**/*.md``,
  ``{mode,modes}/*.md`` and ``{command,commands}/**/*.md``;
* a ``formatter`` or ``lsp`` entry runs its command when a file is written or
  read; both are off unless a config sets them;
* ``{plugin,plugins}/*.{ts,js}`` and ``{tool,tools}/*.{js,ts}`` in a config
  directory are loaded into the OpenCode process (dotfiles and symlinks too);
* the front matter of agent, mode, command and skill files (in a config
  directory, and skills under ``~/.claude/skills``, ``~/.agents/skills`` and a
  config's ``skills`` paths and URLs) is read with gray-matter, which runs a
  ``js`` / ``javascript`` front matter as code in the OpenCode process;
* an agent's rules are OpenCode's defaults, then config ``permission``, then
  the agent's own, and the last matching rule wins; a session's stored rules
  are merged after the agent's on every tool call;
* a command whose name contains a colon may not be the configured one: an
  MCP server's prompt becomes the command ``<server>:<prompt>`` and replaces a
  configured command of that name, its text fetched only when it runs;
* a command's ``agent`` and ``model`` override ``--agent`` / ``-m``, and a
  command's ``!`…``` blocks run through a shell with no permission check and
  no plugin hook, looked for after the arguments are put into the template; a
  file the command's text names with ``@`` is read into the turn by the read
  tool's code directly, with no permission check and no hook either;
* every ``instructions`` entry is read (a path or glob) or fetched (an
  address) into the system prompt with no hook, and a ``{file:…}`` token is
  replaced by the named file's text before the config is parsed, so it can
  put any file the agent can read into a prompt or a description;
* the ``shell`` setting (else ``$SHELL``) names the program the bash tool and
  command shell blocks run, given the command as an argument, and a later
  config layer's value replaces an earlier one;
* ``--agent <name>`` that resolves to nothing, or to a subagent, prints a line
  containing ``AGENT_FALLBACK_MARKER`` and runs the default agent instead;
* the Anthropic and OpenAI SDKs read ``ANTHROPIC_BASE_URL`` /
  ``OPENAI_BASE_URL`` when no ``baseURL`` option is set;
* an auth entry's ``metadata`` (``AUTH_ACCOUNT_KEYS``) or ``accountId`` can name
  the account of the Azure, Snowflake and Cloudflare providers, and a key in the
  ``google-vertex`` entry is used as ``GOOGLE_VERTEX_API_KEY`` is
  (``placeless_keys``);
* a new session's first step asks the built-in ``title`` agent for a title
  (``session/prompt.ts``), with a model call of its own, unless a config sets
  that agent's ``disable``, which removes it (``agent/agent.ts``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import urllib.parse
from typing import Dict, Iterable, List, Mapping, Optional

from ..mcp_validator import RESERVED_SERVER_NAMES
from ..utils.registered_run import GIT_NO_HOOKS
from .opencode_provider import (
    BUILTIN_ACCOUNTS,
    ENV_OPENROUTER_API_KEY,
    OPENROUTER_PROVIDER_ID,
    OpenCodeProviderConfigError,
    account_step,
    model_provider,
    placeless_key_step,
    provider_env_name,
)

logger = logging.getLogger(__name__)

#: The OpenCode version the facts above were read at.
VERIFIED_OPENCODE_VERSION = "1.18.32"

#: OpenCode's built-in agent that names a new session. On a session's first
#: step it makes a model call of its own, on the provider's small model
#: (``claude-haiku-4-5`` on Anthropic) or else the turn's model, and the turn
#: reports neither its tokens nor its cost. The top layer disables it, so a
#: turn makes only the model calls the owner chose; sessions keep OpenCode's
#: default title (``New session - <time>``), which Trinity never reads
#: (trinity-enterprise#1387).
TITLE_AGENT = "title"

#: Places the pinned OpenCode starts a program or loads code of its own accord
#: (paths under ``packages/opencode/src`` or ``packages/core/src``), and what
#: holds each on a turn that denies a tool, or that nothing does. The list is
#: read by hand and is not known to be complete. Re-read each one when the pin
#: moves; ``tests/unit/test_ent1385_opencode_authority.py`` holds the list.
PROGRAM_STARTS: Mapping[str, str] = {
    "snapshot/index.ts": "off: the top layer switches snapshots off",
    "project/project.ts": "project lookups; while the shell is denied, git is given no transport",
    "project/vcs.ts": "branch lookups only; status and diff are not reached by a run",
    "git/index.ts": "the git calls of the two entries above",
    "worktree/index.ts": "not reached by a run",
    "ripgrep/binary.ts": "the image's own /usr/bin/rg",
    "format/formatter.ts": "off: a workspace formatter setting is refused unless false",
    "lsp/server.ts": "off: a workspace lsp setting is refused unless false; downloads are off",
    "lsp/launch.ts": "off, as above",
    "mcp/index.ts": "a workspace MCP server starts or connects, as on every runtime",
    "plugin/loader.ts": "refused: plugins in any config",
    "config/plugin/external.ts": "refused: plugins in any config",
    "tool/registry.ts": "refused: custom tools in a config folder",
    "config/markdown.ts": "refused: front matter that is not YAML or JSON",
    "provider/provider.ts": "pinned: the built-in model catalog, Trinity's providers and seeded drivers",
    "npm.ts": "install scripts off; a package from git does not install; a package already in the cache "
              "folder is imported only for a driver OpenCode does not bundle, and Trinity lets through only "
              "bundled ones",
    "config/config.ts": "the per-turn config folder Trinity writes fresh",
    "config/managed.ts": "macOS only",
    "session/prompt.ts": "refused on every turn: a command shell block, a file a command names with @, a "
                         "command name with a colon",
    "tool/shell.ts": "the bash tool, under the turn's permissions; the top layer pins its program (TURN_SHELL)",
    "session/instruction.ts": "refused on every turn: a workspace instruction file or address, other than the "
                              "instruction files OpenCode reads anyway (INSTRUCTION_FILES_KEPT)",
    "skill/discovery.ts": "refused: a workspace skills setting that is not empty",
    "models-dev.ts": "off: the catalog is the built-in one and is not fetched",
    "installation/index.ts": "off: auto-update is disabled",
    "plugin/azure.ts": "off: OpenCode's default plugins are switched off",
    "ide/index.ts": "not reached by a run",
    "pty.ts": "not reached by a run",
    "util/archive.ts": "only for downloads that are off",
    "plugin/provider/amazon-bedrock.ts": "only on a turn whose model is on Bedrock; its region is held "
                                         "(BUILTIN_ACCOUNTS), its credential chain is not",
    "plugin/provider/google-vertex.ts": "only on a turn whose model is on Vertex; its project, location and API "
                                        "key are held (BUILTIN_ACCOUNTS), its credential chain is not",
    "plugin/provider/sap-ai-core.ts": "only on a turn whose model is on SAP AI Core; its deployment and resource "
                                      "group are held (BUILTIN_ACCOUNTS), its service key is not",
    "plugin/provider/dynamic.ts": "held: every driver Trinity lets through is bundled into OpenCode",
    "observability/otlp.ts": "not held: a telemetry endpoint and headers from the agent's .env receive traces",
    "git.ts": "plumbing for the git entries above",
    "shell.ts": "plumbing for the shell entries above",
    "tool/bash.ts": "plumbing for the bash tool",
    "ripgrep.ts": "plumbing for the ripgrep entry above",
    "util/which.ts": "plumbing for the PATH lookups above",
    "cross-spawn-spawner.ts": "plumbing for every program start above",
}

#: The turn agent's namespace. A workspace agent or mode in it is refused.
TURN_AGENT_PREFIX = "trinity-"

#: Part of the line `opencode run` prints when ``--agent`` did not resolve to
#: a primary agent and the default agent runs instead.
AGENT_FALLBACK_MARKER = "Falling back to default agent"

#: OpenCode's command shell block (``SHELL_REGEX`` in ``config/markdown.ts``).
SHELL_BLOCK_RE = re.compile(r"!`([^`]+)`")


def holds_shell_line(text: str) -> bool:
    """Does this text hold a shell line, which OpenCode runs before the model
    starts with no tool call (trinity-enterprise#1382)? The pattern under
    ``command_holds_shell_line``, the one rule the run-time refusal
    (``check_sources``) and the early warning (the skills listing and
    ``/health``, ``opencode_runtime.shell_line_commands``) share."""
    return bool(SHELL_BLOCK_RE.search(text or ""))

#: The program every turn's bash tool runs commands with, pinned in the top
#: layer so neither a workspace ``shell`` setting nor ``$SHELL`` (both
#: agent-writable) swaps it for a program that runs something other than the
#: command the guardrail checked. The image's login shell for ``developer``,
#: and what OpenCode picks on its own there.
TURN_SHELL = "/bin/bash"

#: The ``instructions`` entries a workspace config may hold: the instruction
#: files OpenCode reads into every turn anyway (``session/instruction.ts``).
INSTRUCTION_FILES_KEPT = frozenset({"AGENTS.md", "CLAUDE.md", "CONTEXT.md"})

# How ``SessionPrompt.command`` (``session/prompt.ts``) puts a command's
# arguments into its template before it looks for shell blocks. JavaScript's
# ``\s`` is spelled out, since Python's differs from it.
_JS_WS = (
    "\t\n\x0b\x0c\r \u00a0\u1680"
    + "".join(chr(c) for c in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_JS_WS_CLASS = "[" + re.escape(_JS_WS) + "]"
_ARGS_RE = re.compile(
    r"(?:\[[Ii][Mm][Aa][Gg][Ee]" + _JS_WS_CLASS + r"+[0-9]+\]"
    r'|"[^"]*"' r"|'[^']*'"
    r"|[^" + re.escape(_JS_WS) + r"\"']+)"
)
_QUOTE_TRIM_RE = re.compile(r"\A[\"']|[\"']\Z")
_PLACEHOLDER_RE = re.compile(r"\$([0-9]+)")
_ARGUMENTS = "$ARGUMENTS"

#: Endpoint pins for the two providers whose SDK reads an env base URL:
#: ``provider -> (container env name, SDK default)``.
DEFAULT_ENDPOINTS = {
    "anthropic": ("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1"),
    "openai": ("OPENAI_BASE_URL", "https://api.openai.com/v1"),
}

#: The keys `startup.sh` writes to the shared config. Anything else in that
#: file is ignored and named.
SHARED_CONFIG_DEFAULT_KEYS = frozenset({"$schema", "share", "autoupdate"})

#: Workspace config files OpenCode reads from the agent's home.
WORKSPACE_CONFIG_FILES = (
    "opencode.json", "opencode.jsonc",
    ".opencode/opencode.json", ".opencode/opencode.jsonc",
)
#: What a workspace config file may hold, by top-level key. Two readers act on
#: these files at the pinned version: the v1 loader, which first lowers the v2
#: spellings it knows into v1 ones (``config/v2-compat.ts``), and the v2 reader
#: (``packages/core/src/config.ts``). Every key either one acts on is named in
#: exactly one of the sets below; a key named in none is refused.
WORKSPACE_KEYS_KEPT = frozenset({
    "$schema", "model", "small_model", "default_agent", "username", "subagent_depth",
    # the top layer sets sharing, updates and the providers a turn may load
    "share", "autoshare", "autoupdate", "enabled_providers", "disabled_providers",
    # agent and mode names in the turn agent's name space, and command names of
    # Trinity skills, are refused below; the turn agent's rules are evaluated last
    "agent", "mode", "command", "permission", "tools",
    # the top layer pins the program (TURN_SHELL), so a workspace value has
    # no effect
    "shell",
    # local servers start as their own process, as on every runtime; a server
    # named like Trinity's own is refused below
    "mcp",
    # an entry other than INSTRUCTION_FILES_KEPT is refused below
    "instructions", "compaction", "tool_output", "watcher", "snapshot", "snapshots",
    "attachment", "attachments", "media", "layout", "logLevel",
    # dropped by the v1 loader and not read by the v2 reader
    "theme", "keybinds", "tui",
})
#: Kept only as ``false``: set any other way, each starts a program when a file
#: is read or written, whatever the turn denies.
WORKSPACE_KEYS_KEPT_WHEN_OFF = frozenset({"formatter", "lsp"})
#: Kept only when empty: both readers load skills from the paths and URLs it names.
WORKSPACE_KEYS_KEPT_WHEN_EMPTY = frozenset({"skills"})
#: ``experimental`` is kept when it holds only these.
WORKSPACE_EXPERIMENTAL_KEPT = frozenset({
    "disable_paste_summary", "continue_loop_on_deny", "mcp_timeout", "subagent_depth",
})
#: Refused by name.
WORKSPACE_KEYS_REFUSED = frozenset({
    "plugin", "plugins", "provider", "providers",
    "agents", "commands", "permissions",
    "references", "reference", "server", "enterprise", "websearch", "warming",
})
#: Refused wherever they appear in the text, as a key OpenCode loads code or
#: model endpoints from.
_REFUSED_KEYS_ANYWHERE = ("plugins", "plugin", "providers", "provider")
_CODE_DIRS = ("plugin", "plugins", "tool", "tools")
_AGENT_DIRS = ("agent", "agents", "mode", "modes")
_COMMAND_DIRS = ("command", "commands")
_SKILL_DIRS = ("skill", "skills")
_WALK_ENTRY_LIMIT = 5000
#: Where OpenCode finds skills outside its config directories; only the
#: ``SKILL.md`` files under them are parsed.
_SKILL_ROOTS = (".claude/skills", ".agents/skills")
#: A skill pack may carry its own ``node_modules``; OpenCode's glob walks it too.
_SKILL_WALK_ENTRY_LIMIT = 1_000_000
#: The markdown OpenCode parses in a config directory (``~/.opencode``), at the
#: pinned version, by both readers: ``subfolder -> (glob, depth)``, where depth
#: ``"top"`` is the folder's own files and ``"tree"`` every file below it.
CONFIG_DIR_MARKDOWN = {
    "agent": ("*.md", "tree"), "agents": ("*.md", "tree"),
    "mode": ("*.md", "top"), "modes": ("*.md", "top"),
    "command": ("*.md", "tree"), "commands": ("*.md", "tree"),
    # v1 ``{skill,skills}/**/SKILL.md``; v2 ``{*.md,**/SKILL.md}``
    "skill": ("*.md at the top, SKILL.md below", "tree"),
    "skills": ("*.md at the top, SKILL.md below", "tree"),
}
#: Front-matter languages gray-matter reads as data. Any other language named
#: after the opening ``---`` refuses the turn.
_DATA_FRONTMATTER = frozenset({"", "yaml", "yml", "json"})
_FRONTMATTER_READ_BYTES = 65536
_DB_BUSY_TIMEOUT_SEC = 2.0
# What the owner can do about each kind of refusal.
_FIX_LOADING = "Remove it: Trinity sets OpenCode's providers, plugins and tools for each turn."
_FIX_PROVIDER = ("Remove it: Trinity sets OpenCode's providers for each turn. A provider's key and models "
                 "go in the agent's .env (OPENCODE_PROVIDER_<ID>_API_KEY, _MODELS); its address is not "
                 "taken from the agent's files: the agent's owner sets it under the agent's "
                 "Settings -> General -> Your own model provider.")
_FIX_SETTING = "Remove it: a workspace OpenCode config holds only the settings Trinity's runtime docs list."
_FIX_SKILLS = "Remove it, and keep skills in ~/.claude/skills, ~/.agents/skills or ~/.opencode/skills."
_FIX_OFF = "Set it to false or remove it: a turn does not start formatters or language servers from the workspace."
_FIX_V1_SPELLING = {
    "agents": "Use the 'agent' setting instead.",
    "commands": "Use the 'command' setting instead.",
    "permissions": "Use the 'permission' setting instead.",
}
_FIX_ENV = "Write the value itself, or remove the reference."
_FIX_FILE_TOKEN = "Write the value itself, or remove the reference."
_FIX_INSTRUCTION = ("Put the text in AGENTS.md or CLAUDE.md, which OpenCode reads anyway, or remove the entry and "
                    "have the agent read the file with its read tool.")
_FIX_INSTRUCTION_URL = ("Put the text in AGENTS.md or CLAUDE.md, or remove the entry and have the agent fetch the "
                        "page with its webfetch tool.")
_FIX_FILE = "Fix the file, or remove it."
_FIX_FOLDER = "Make it readable, or remove it."
_FIX_LINK = "Replace the link with a folder."
_FIX_TOO_MANY = "Move what the agent does not need out of that folder."
_FIX_FRONTMATTER = "Write its front matter as YAML or JSON, or move the file out of that folder."
_FIX_AGENT_NAME = "Rename it: names starting with 'trinity-' are kept for the agent Trinity runs each turn with."
_FIX_MCP_NAME = "Rename it or remove it: Trinity connects its own server of that name on every turn."
_FIX_SKILL_NAME = "Rename it or remove it: the Trinity skill of that name is the command the turn runs."
_FIX_ACCOUNT = "Sign the OpenCode account out: Trinity sets OpenCode's configuration for each turn."
_FIX_SESSION = "Start a new session."
_FIX_RETRY = "Try the turn again."
_FIX_SHELL_BLOCK = ("If the text is an example, write it with a space (! `cmd`); otherwise have the skill tell "
                    "the agent to run the command with its shell tool.")
_FIX_COLON = "Rename the skill without a colon."
#: A `git rev-parse` that takes longer, or that a signal ends, is treated as unknown
#: (see `opencode_worktree`).
_GIT_TIMEOUT_SECONDS = 20

_FIX_TEMPLATE_FILE = ("Have the skill tell the agent to read the file with its read tool, or write the name "
                      "without the '@'.")

#: Linux refuses one environment string over 131,072 bytes (MAX_ARG_STRLEN).
#: The top layer, which carries the running command's template, stays under it.
MAX_TOP_LAYER_BYTES = 120_000


class OpenCodeConfigAuthorityError(OpenCodeProviderConfigError):
    """A turn refused because an agent-writable source holds what no later
    config layer can override. A subclass, so every existing
    ``except OpenCodeProviderConfigError`` site turns it into the same named
    400. The message names the file and the key, never a value."""


# ---------------------------------------------------------------------------
# Text the platform serialises
# ---------------------------------------------------------------------------

def protect_substitutions(text: str) -> str:
    """Rewrite ``{env:`` / ``{file:`` in serialised JSON so OpenCode's
    raw-text substitution does not match them. ``\\u0065`` / ``\\u0066`` are
    JSON escapes the parser turns back into ``e`` / ``f``, so the parsed value
    is the same text."""
    return text.replace("{env:", "{\\u0065nv:").replace("{file:", "{\\u0066ile:")


# trinity-enterprise#1350: the one reference OpenCode is meant to resolve. The
# marker is random per process and never written anywhere, so no text a person
# or an agent supplies can carry it.
_REFERENCE_MARK = f"trinity-env-reference-{secrets.token_hex(16)}:"
_REFERENCE_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_REFERENCE_RE = re.compile(re.escape(_REFERENCE_MARK) + f"({_REFERENCE_NAME_RE.pattern})")


def env_reference(name: str) -> str:
    """A value that :func:`dumps` writes as OpenCode's live ``{env:name}``, so a
    config can point at a secret without holding it."""
    if not _REFERENCE_NAME_RE.fullmatch(name):
        raise ValueError("not an environment variable name")
    return _REFERENCE_MARK + name


def dumps(document: Mapping[str, object], **kwargs) -> str:
    """``json.dumps`` followed by :func:`protect_substitutions`; only an
    :func:`env_reference` value is then written as a live reference."""
    text = protect_substitutions(json.dumps(document, **kwargs))
    return _REFERENCE_RE.sub(r"{env:\1}", text)


# ---------------------------------------------------------------------------
# The top layer
# ---------------------------------------------------------------------------

# trinity-enterprise#1396: a run's allow list denies every tool it does not
# name with a rule of its own, not the guard's `"*"` gate, which the guard
# plugin deletes once its bridge is intact. `**` matches every tool id as `*`
# does (measured on 1.18.32 in `test_lilu257_opencode_runtime.py`).
ALLOW_LIST_CATCH_ALL = "**"


def new_turn_agent_name() -> str:
    """A fresh, unguessable turn-agent name for one attempt."""
    return f"{TURN_AGENT_PREFIX}{secrets.token_hex(16)}"


def turn_deny_ids(read_only: bool, mapped_ids: Iterable[str]) -> List[str]:
    """The OpenCode permission ids this turn denies, order-stable.

    Read-only denies ``edit`` and ``bash``; the guardrail ids come from
    ``map_disallowed_to_opencode``, with ``write`` and ``patch`` folded into
    ``edit`` as OpenCode itself does. Whenever anything is denied, ``task`` is
    denied too: a subagent does not inherit the turn agent's rules.
    """
    ids: List[str] = []

    def add(tool_id: str) -> None:
        if tool_id and tool_id not in ids:
            ids.append(tool_id)

    if read_only:
        add("edit")
        add("bash")
    for tool_id in mapped_ids or ():
        add("edit" if tool_id in ("write", "patch") else tool_id)
    if ids:
        add("task")
    return ids


def enabled_providers(
    model: Optional[str],
    providers: Mapping[str, object],
    env: Mapping[str, str],
) -> List[str]:
    """The providers this turn may load: the turn model's, every provider the
    platform computed, and OpenRouter when its key is configured."""
    enabled: List[str] = []

    def add(provider_id: Optional[str]) -> None:
        if provider_id and provider_id not in enabled:
            enabled.append(provider_id)

    add(model_provider(model=model, env=env))
    for provider_id in sorted(providers):
        add(provider_id)
    for name in (ENV_OPENROUTER_API_KEY, provider_env_name(OPENROUTER_PROVIDER_ID, "API_KEY")):
        if (env.get(name) or "").strip():
            add(OPENROUTER_PROVIDER_ID)
    return enabled


def provider_pins(providers: Mapping[str, object], env: Mapping[str, str]) -> Dict[str, Dict]:
    """``npm`` and ``options.baseURL`` per provider, never a key.

    Every provider the platform computed keeps its computed values. Anthropic
    and OpenAI without a computed endpoint get the container's
    ``ANTHROPIC_BASE_URL`` / ``OPENAI_BASE_URL`` (the spawn env carries only the
    container's value for those names) or the SDK default.
    """
    pins: Dict[str, Dict] = {}
    for provider_id, entry in providers.items():
        if not isinstance(entry, Mapping):
            continue
        pin: Dict[str, object] = {}
        if isinstance(entry.get("npm"), str) and entry["npm"]:
            pin["npm"] = entry["npm"]
        options = entry.get("options")
        base_url = options.get("baseURL") if isinstance(options, Mapping) else None
        if isinstance(base_url, str) and base_url:
            pin["options"] = {"baseURL": base_url}
        if pin:
            pins[provider_id] = pin
    for provider_id, (env_name, default) in DEFAULT_ENDPOINTS.items():
        pin = pins.setdefault(provider_id, {})
        if "options" not in pin:
            pin["options"] = {"baseURL": (env.get(env_name) or "").strip() or default}
    return pins


def top_layer(
    *,
    turn_agent: str,
    model: Optional[str],
    provider_config: Optional[Mapping[str, object]],
    deny_ids: Iterable[str],
    commands: Optional[Mapping[str, object]],
    env: Mapping[str, str],
    command_name: Optional[str] = None,
    managed: Optional[Mapping[str, object]] = None,
    gate: Optional[Mapping[str, str]] = None,
    allow_ids: Optional[Iterable[str]] = None,
) -> Dict[str, object]:
    """The ``OPENCODE_CONFIG_CONTENT`` document for one attempt.

    OpenCode validates each config layer on its own, so a command entry here
    carries its template; only the command this turn runs is pinned.

    ``managed`` (trinity-enterprise#1350), on a managed model source only: its
    ``provider``, ``model`` and ``small_model``. That provider is then the whole
    provider map and the only one enabled, so no other payer can be reached.

    ``gate`` (trinity-enterprise#1382): rules placed first in the turn agent's
    ``permission``, ahead of the turn's denies, so lifting one of them leaves
    the denies in place. It is part of the document before it is serialised,
    so it counts toward ``MAX_TOP_LAYER_BYTES`` and the one live reference
    ``managed`` carries is written once, as a reference.

    ``allow_ids`` (trinity-enterprise#1396), when the run carries an allow
    list: ``ALLOW_LIST_CATCH_ALL`` denies every tool after the gate, then each
    id is allowed, then the turn's denies follow, so a guardrail or read-only
    deny still wins over the list (the last match wins). The guard plugin lifts
    only the gate's ``"*"`` rule, so the catch-all outlives it.
    """
    providers = provider_config if isinstance(provider_config, Mapping) else {}
    agent: Dict[str, object] = {"mode": "primary"}
    if model:
        agent["model"] = model
    permission: Dict[str, object] = dict(gate or {})
    if allow_ids is not None:
        permission[ALLOW_LIST_CATCH_ALL] = "deny"
        permission.update({tool_id: "allow" for tool_id in allow_ids})
    permission.update({tool_id: "deny" for tool_id in (deny_ids or ())})
    if permission:
        agent["permission"] = permission
    document: Dict[str, object] = {
        "$schema": "https://opencode.ai/config.json",
        "share": "disabled",
        "autoupdate": False,
        "enabled_providers": enabled_providers(model, providers, env),
        "provider": provider_pins(providers, env),
        "agent": {turn_agent: agent, TITLE_AGENT: {"disable": True}},
        "shell": TURN_SHELL,
    }
    if managed is not None:
        document["enabled_providers"] = sorted(managed["provider"])
        document["disabled_providers"] = []  # a workspace value would stop every turn
        document.update(managed)
    # No turn takes workspace snapshots (trinity-enterprise#1387). OpenCode
    # hashes and stores every untracked workspace file before the first model
    # call and again after every step, for an undo Trinity never offers, so the
    # silent window before a turn's first output grew with the workspace
    # (measured on 1.18.32: 2.3 s for an empty workspace, 34-99 s for 50,000
    # small untracked files on a cold state folder) and the workspace was
    # copied into the agent's own scratch space.
    document["snapshot"] = False
    entry = (commands or {}).get(command_name) if command_name else None
    template = entry.get("template") if isinstance(entry, Mapping) else None
    if isinstance(template, str):
        pinned: Dict[str, object] = {"template": template, "agent": turn_agent, "subtask": False}
        if model:
            pinned["model"] = model
        document["command"] = {command_name: pinned}
    return document


def top_layer_content(**kwargs) -> str:
    """:func:`top_layer`, serialised for the env. Refused, naming the command,
    when it would not fit in one environment string."""
    text = dumps(top_layer(**kwargs), separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_TOP_LAYER_BYTES:
        name = kwargs.get("command_name")
        what = f"the command {_shown(name)}" if name else "this turn's configuration"
        raise OpenCodeConfigAuthorityError(
            f"OpenCode turn refused: {what} is too long to hand to OpenCode "
            f"(at most {MAX_TOP_LAYER_BYTES} bytes). Shorten the skill."
        )
    return text


# ---------------------------------------------------------------------------
# The text a command runs
# ---------------------------------------------------------------------------

def _js_substitution(matched: str, subject: str, position: int, replacement: str) -> str:
    """JavaScript's replacement patterns for a string search (``$$``, ``$&``,
    ``$```, ``$'``); anything else after ``$`` stays as written."""
    out: List[str] = []
    i, n = 0, len(replacement)
    while i < n:
        ch = replacement[i]
        if ch == "$" and i + 1 < n:
            nxt = replacement[i + 1]
            if nxt == "$":
                out.append("$")
            elif nxt == "&":
                out.append(matched)
            elif nxt == "`":
                out.append(subject[:position])
            elif nxt == "'":
                out.append(subject[position + len(matched):])
            else:
                out.append(ch)
                i += 1
                continue
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _js_replace_all(subject: str, search: str, replacement: str) -> str:
    """``subject.replaceAll(search, replacement)`` with a string search."""
    out: List[str] = []
    end = 0
    position = subject.find(search)
    while position != -1:
        out.append(subject[end:position])
        out.append(_js_substitution(search, subject, position, replacement))
        end = position + len(search)
        position = subject.find(search, position + max(1, len(search)))
    out.append(subject[end:])
    return "".join(out)


def expand_command_template(template: str, arguments: str) -> str:
    """The text OpenCode looks for shell blocks in when it runs a command with
    these arguments: ``$1``…``$n`` (the last one takes the rest), then
    ``$ARGUMENTS``, else the arguments appended."""
    args = [_QUOTE_TRIM_RE.sub("", arg) for arg in _ARGS_RE.findall(arguments)]
    placeholders = _PLACEHOLDER_RE.findall(template)
    last = 0
    for item in placeholders:
        last = max(last, int(item))

    def fill(match: "re.Match[str]") -> str:
        position = int(match.group(1))
        index = position - 1
        if index >= len(args):
            return ""
        if position == last:
            return " ".join(args[index:])
        if index < 0:
            return "undefined"
        return args[index]

    expanded = _js_replace_all(_PLACEHOLDER_RE.sub(fill, template), _ARGUMENTS, arguments)
    if not placeholders and _ARGUMENTS not in template and arguments.strip(_JS_WS):
        expanded = expanded + "\n\n" + arguments
    return expanded


def command_holds_shell_line(template: str, arguments: str) -> bool:
    """Would OpenCode find a shell line when it runs this command with these
    arguments: in its text, in the arguments, or once they fill its
    placeholders (a ``$1`` or ``$ARGUMENTS`` between ``!`` and the backtick
    closes into one when it is empty)? The rule the run-time refusal
    (``check_sources``) applies, and the early warning applies with no
    arguments (``opencode_runtime.shell_line_commands``),
    trinity-enterprise#1382."""
    return (
        holds_shell_line(template)
        or holds_shell_line(arguments)
        or holds_shell_line(expand_command_template(template, arguments))
    )


# ---------------------------------------------------------------------------
# Sources no later layer can override
# ---------------------------------------------------------------------------

def _shown(name: str) -> str:
    """A path or key as it appears in a refusal: quoted and bounded."""
    return repr(name if len(name) <= 120 else name[:117] + "...")


def _refuse(source: str, what: str, fix: str) -> None:
    raise OpenCodeConfigAuthorityError(f"OpenCode turn refused: {source} {what}. {fix}")


def strip_jsonc(text: str) -> str:
    """JSON text from JSONC: comments removed outside strings, then trailing
    commas before ``}`` / ``]``. Raises ``ValueError`` on an unterminated
    block comment."""
    out: List[str] = []
    i, n, in_string = 0, len(text), False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end == -1 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                raise ValueError("unterminated block comment")
            i = end + 2
        else:
            out.append(ch)
            i += 1
    stripped = "".join(out)
    result: List[str] = []
    i, n, in_string = 0, len(stripped), False
    while i < n:
        ch = stripped[i]
        if in_string:
            result.append(ch)
            if ch == "\\" and i + 1 < n:
                result.append(stripped[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
        elif ch == ",":
            j = i + 1
            while j < n and stripped[j] in " \t\r\n":
                j += 1
            if j < n and stripped[j] in "}]":
                i += 1
                continue
        result.append(ch)
        i += 1
    return "".join(result)


_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_REFUSED_KEY_RE = re.compile(r'"(%s)"\s*:' % "|".join(_REFUSED_KEYS_ANYWHERE))
#: OpenCode's ``{file:…}`` token (``config/variable.ts``), matched on the raw
#: text before parsing, as OpenCode matches it.
_FILE_TOKEN_RE = re.compile(r"\{file:[^}]+\}")
#: A file reference in a command's text (``config/markdown.ts`` FILE_REGEX),
#: with JavaScript's ``\w`` (ASCII only) and ``\s`` spelled out: Python's own
#: differ, and a name cut where OpenCode's is not would name a file that does
#: not exist and so pass.
_TEMPLATE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_`])@(\.?[^" + re.escape(_JS_WS) + r"`,.]*(?:\.[^" + re.escape(_JS_WS) + r"`,.]+)*)"
)


def _names_in(value: object) -> List[str]:
    return [k for k in value] if isinstance(value, dict) else []


def _check_workspace_key(label: str, key: str, value: object) -> None:
    """Refuse a top-level key a workspace config may not hold (see
    ``WORKSPACE_KEYS_KEPT``)."""
    if key in WORKSPACE_KEYS_KEPT:
        return
    if key in WORKSPACE_KEYS_KEPT_WHEN_OFF and value is False:
        return
    if key in WORKSPACE_KEYS_KEPT_WHEN_EMPTY and (value is None or value == [] or value == {}):
        return
    if key == "experimental" and isinstance(value, dict):
        extra = sorted(str(k) for k in value if k not in WORKSPACE_EXPERIMENTAL_KEPT)
        if not extra:
            return
        key = f"experimental.{extra[0]}"
    if key in ("provider", "providers"):
        fix = _FIX_PROVIDER
    elif key in ("plugin", "plugins"):
        fix = _FIX_LOADING
    elif key in WORKSPACE_KEYS_KEPT_WHEN_OFF:
        fix = _FIX_OFF
    elif key in WORKSPACE_KEYS_KEPT_WHEN_EMPTY:
        fix = _FIX_SKILLS
    else:
        fix = _FIX_V1_SPELLING.get(key, _FIX_SETTING)
    _refuse(_shown(label), f"sets {_shown(key)}", fix)


def _check_workspace_file(
    path: str,
    label: str,
    platform_commands: Mapping[str, object],
) -> None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return
    except (OSError, UnicodeDecodeError):
        _refuse(_shown(label), "could not be read", _FIX_FILE)
    if "{env:" in raw:
        _refuse(_shown(label), "uses an {env:...} substitution", _FIX_ENV)
    if _FILE_TOKEN_RE.search(raw):
        # trinity-enterprise#1382: the named file's text would reach a prompt
        # or a description with no guardrail check.
        _refuse(_shown(label), "uses a {file:...} substitution, which puts a file's text into OpenCode's settings "
                "without Trinity's guardrail checks", _FIX_FILE_TOKEN)
    unescaped = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), raw)
    found = _REFUSED_KEY_RE.search(unescaped)
    if found:
        _refuse(_shown(label), f"sets {found.group(1)!r}",
                _FIX_PROVIDER if found.group(1).startswith("provider") else _FIX_LOADING)
    if not raw.strip():
        return
    try:
        parsed = json.loads(strip_jsonc(raw))
    except ValueError:
        _refuse(_shown(label), "is not valid JSON or JSONC", _FIX_FILE)
    if not isinstance(parsed, dict):
        _refuse(_shown(label), "is not a JSON object", _FIX_FILE)
    instructions = parsed.get("instructions")
    for entry in instructions if isinstance(instructions, list) else ():
        # trinity-enterprise#1382: OpenCode reads or fetches each entry into
        # the system prompt, with no guardrail check.
        if not isinstance(entry, str) or entry in INSTRUCTION_FILES_KEPT:
            continue
        if entry.startswith(("https://", "http://")):
            _refuse(_shown(label), f"lists the instruction {_shown(entry)}, which OpenCode fetches into the turn "
                    "without Trinity's guardrail checks", _FIX_INSTRUCTION_URL)
        _refuse(_shown(label), f"lists the instruction file {_shown(entry)}, which OpenCode reads into the turn "
                "without Trinity's guardrail checks", _FIX_INSTRUCTION)
    for key, value in parsed.items():
        _check_workspace_key(label, str(key), value)
    for section in ("agent", "mode"):
        for name in _names_in(parsed.get(section)):
            if str(name).lower().startswith(TURN_AGENT_PREFIX):
                _refuse(_shown(label), f"declares the {section} {_shown(str(name))}", _FIX_AGENT_NAME)
    for name in _names_in(parsed.get("command")):
        if name in platform_commands:
            _refuse(_shown(label), f"declares the command {_shown(str(name))}, which is a Trinity skill",
                    _FIX_SKILL_NAME)
    # trinity-enterprise#1900: both spellings OpenCode reads a server from.
    mcp = parsed.get("mcp")
    nested = mcp.get("servers") if isinstance(mcp, dict) else None
    for name in _names_in(mcp) + _names_in(nested):
        if name in RESERVED_SERVER_NAMES:
            _refuse(_shown(label), f"declares the MCP server {_shown(name)}", _FIX_MCP_NAME)


def _list_dir(path: str, label: str) -> List[str]:
    """Entry names of a directory; ``[]`` when it does not exist."""
    try:
        return sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        _refuse(_shown(label), "could not be read", _FIX_FOLDER)
    return []


def _walk_markdown(root: str, label: str, limit: int = _WALK_ENTRY_LIMIT, top_only: bool = False) -> List[str]:
    """Paths of ``*.md`` under ``root`` relative to it, following links once.
    ``top_only``: the folder's own files. Case-insensitive, so on Linux, where
    OpenCode's glob is case-sensitive, it finds what OpenCode parses and more."""
    if not os.path.isdir(root):
        return []
    found: List[str] = []
    seen = set()
    count = 0

    def fail(exc: OSError) -> None:
        if isinstance(exc, PermissionError):
            return  # OpenCode runs as this same user, so it cannot list it either.
        relative = os.path.relpath(exc.filename, root) if exc.filename else os.curdir
        _refuse(_shown(label if relative == os.curdir else f"{label}/{relative}"), "could not be read",
                _FIX_FOLDER)

    for current, dirs, files in os.walk(root, followlinks=True, onerror=fail):
        real = os.path.realpath(current)
        if real in seen:
            dirs[:] = []
            continue
        seen.add(real)
        if top_only:
            dirs[:] = []
        count += len(dirs) + len(files)
        if count > limit:
            _refuse(_shown(label), f"holds more than {limit} entries to check", _FIX_TOO_MANY)
        for name in files:
            if name.lower().endswith(".md"):
                found.append(os.path.relpath(os.path.join(current, name), root))
    return found


def _is_skill_file(relative: str) -> bool:
    return os.path.basename(relative).lower() == "skill.md"


def _parsed_in_config_dir(sub: str, relative: str) -> bool:
    """Whether OpenCode parses this ``*.md`` of ``~/.opencode/<sub>``."""
    if sub in _SKILL_DIRS:
        return os.sep not in relative or _is_skill_file(relative)
    return True


def frontmatter_language(head: bytes) -> Optional[str]:
    """The language gray-matter reads a file's front matter as, from the file's
    first bytes, or ``None`` when it has none. ``""`` is its default (YAML)."""
    text = head.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.startswith("---") or text[3:4] == "-":
        return None
    rest = text[3:]
    newline = rest.find("\n")
    return (rest[:newline] if newline != -1 else rest[:-1]).strip(_JS_WS)


def _check_frontmatter(path: str, label: str) -> None:
    try:
        with open(path, "rb") as fh:
            head = fh.read(_FRONTMATTER_READ_BYTES)
            if b"\n" not in head and fh.read(1):
                _refuse(_shown(label), "has a first line too long to check", _FIX_FRONTMATTER)
    except FileNotFoundError:
        return
    except OSError:
        _refuse(_shown(label), "could not be read", _FIX_FILE)
    language = frontmatter_language(head)
    if language is not None and language.lower() not in _DATA_FRONTMATTER:
        _refuse(_shown(label), "starts with front matter that is not YAML or JSON", _FIX_FRONTMATTER)


def _check_home(
    home: str,
    platform_commands: Mapping[str, object],
) -> None:
    for relative in WORKSPACE_CONFIG_FILES:
        _check_workspace_file(os.path.join(home, relative), f"~/{relative}", platform_commands)

    dot = os.path.join(home, ".opencode")
    if os.path.islink(dot):
        _refuse(_shown("~/.opencode"), "is a symbolic link", _FIX_LINK)
    for sub in _CODE_DIRS:
        for name in _list_dir(os.path.join(dot, sub), f"~/.opencode/{sub}"):
            if name.endswith((".js", ".ts")):
                _refuse(_shown(f"~/.opencode/{sub}/{name}"), "would be loaded into OpenCode", _FIX_LOADING)
    for sub, (_glob, depth) in CONFIG_DIR_MARKDOWN.items():
        walked = _walk_markdown(os.path.join(dot, sub), f"~/.opencode/{sub}", top_only=depth == "top")
        for relative in walked:
            if not _parsed_in_config_dir(sub, relative):
                continue
            shown = f"~/.opencode/{sub}/{relative}"
            stem = os.path.splitext(os.path.basename(relative))[0]
            if sub in _AGENT_DIRS and stem.lower().startswith(TURN_AGENT_PREFIX):
                _refuse(_shown(shown), "uses the name space of Trinity's turn agent", _FIX_AGENT_NAME)
            if sub in _COMMAND_DIRS and {os.path.splitext(relative)[0].replace(os.sep, "/"), stem} & set(platform_commands):
                _refuse(_shown(shown), "has the name of a Trinity skill", _FIX_SKILL_NAME)
            _check_frontmatter(os.path.join(dot, sub, relative), shown)
    for root in _SKILL_ROOTS:
        for relative in _walk_markdown(os.path.join(home, root), f"~/{root}", _SKILL_WALK_ENTRY_LIMIT):
            if _is_skill_file(relative):
                _check_frontmatter(os.path.join(home, root, relative), f"~/{root}/{relative}")


#: Keys of an auth entry's ``metadata`` that name an account; ``accountId`` is
#: also a field of a sign-in entry itself.
AUTH_ACCOUNT_KEYS = ("resourceName", "account", "accountId", "gatewayId")


def _check_auth(data_dir: str, account_provider: Optional[str] = None) -> None:
    path = os.path.join(data_dir, "opencode", "auth.json")
    label = "OpenCode's auth.json"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            stored = json.load(fh)
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        _refuse(label, "could not be read", _FIX_FILE)
    if not isinstance(stored, dict):
        _refuse(label, "is not a JSON object", _FIX_FILE)
    for provider_id, entry in stored.items():
        if isinstance(entry, dict) and entry.get("type") == "wellknown":
            _refuse(label, f"holds a remote ('wellknown') entry for {_shown(str(provider_id))}", _FIX_LOADING)
    if not account_provider:
        return
    entry = stored.get(account_provider)
    if not isinstance(entry, dict):
        return
    if BUILTIN_ACCOUNTS[account_provider].placeless_keys and entry.get("key"):
        _refuse(
            label,
            f"holds a key for the provider {_shown(account_provider)}",
            f"Remove that entry. {placeless_key_step(account_provider)}",
        )
    metadata = entry.get("metadata")
    named = [entry.get("accountId")]
    if isinstance(metadata, dict):
        named += [metadata.get(key) for key in AUTH_ACCOUNT_KEYS]
    if any(value.strip() if isinstance(value, str) else value for value in named):
        _refuse(
            label,
            f"names an account for the provider {_shown(account_provider)}, and the account of a turn's model "
            "provider is not taken from the agent's files",
            f"Remove that entry and keep the provider's key in the agent's .env. {account_step(account_provider)}",
        )


def _query(conn: sqlite3.Connection, sql: str, params=()) -> list:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise


def _stored_rules_allow(raw: object) -> bool:
    """True when a stored session ruleset holds anything but deny rules (or
    cannot be read as one)."""
    if raw is None or raw == "":
        return False
    try:
        rules = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return True
    if rules is None:
        return False
    if not isinstance(rules, list):
        return True
    return any(not isinstance(rule, dict) or rule.get("action") != "deny" for rule in rules)


def _database_paths(data_dir: str) -> List[str]:
    """OpenCode's database and any per-channel one (``opencode-<channel>.db``,
    the name a build outside the release channels uses)."""
    folder = os.path.join(data_dir, "opencode")
    try:
        names = sorted(os.listdir(folder))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        _refuse("OpenCode's data directory", "could not be read", _FIX_RETRY)
    return [os.path.join(folder, name) for name in names
            if name == "opencode.db" or (name.startswith("opencode-") and name.endswith(".db"))]


def _check_database(data_dir: str, session_id: Optional[str]) -> None:
    for path in _database_paths(data_dir):
        _check_one_database(path, session_id)


def _check_one_database(path: str, session_id: Optional[str]) -> None:
    label = f"OpenCode's {os.path.basename(path)}"
    uri = "file:" + urllib.parse.quote(path) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_DB_BUSY_TIMEOUT_SEC)
    except sqlite3.Error:
        _refuse(label, "could not be opened", _FIX_RETRY)
    try:
        if _query(conn, "SELECT 1 FROM account_state WHERE active_account_id IS NOT NULL "
                        "AND active_account_id != '' LIMIT 1"):
            _refuse(label, "has a signed-in OpenCode account, whose organisation config would apply", _FIX_ACCOUNT)
        if _query(conn, "SELECT 1 FROM control_account WHERE active = 1 LIMIT 1"):
            _refuse(label, "has a signed-in OpenCode account, whose organisation config would apply", _FIX_ACCOUNT)
        if session_id:
            for (stored,) in _query(conn, "SELECT permission FROM session WHERE id = ?", (session_id,)):
                if _stored_rules_allow(stored):
                    _refuse(label, "stores permission rules on the resumed session", _FIX_SESSION)
    except sqlite3.Error:
        _refuse(label, "could not be read (locked, busy or damaged)", _FIX_RETRY)
    finally:
        conn.close()


def _git_output(cwd: str, env: Mapping[str, str], *args: str) -> Optional[str]:
    """``git <args>`` run as OpenCode runs it (``packages/core/src/git.ts``
    ``run``): stdout on exit 0, else None (a git that cannot start is exit 1
    there too). Raises ``subprocess.TimeoutExpired`` on a hang, and
    ``subprocess.SubprocessError`` when a signal ended git: a killed git (the
    container's orphan clean-up can reap a child of the agent server mid-call)
    did not answer, and OpenCode's own lookup is not killed with it. Like every
    git call Trinity makes in an agent it runs no repository hook
    (trinity-enterprise#1770), which changes nothing ``rev-parse`` answers."""
    try:
        done = subprocess.run(
            ["git", *GIT_NO_HOOKS, *args], cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=_GIT_TIMEOUT_SECONDS, check=False,
        )
    except OSError:
        return None
    if done.returncode < 0:
        raise subprocess.SubprocessError(f"git {args[0]} ended by signal {-done.returncode}")
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else None


def _js_resolve(base: str, value: str) -> str:
    """Node's ``path.resolve(base, value)`` on POSIX: lexical, ``..`` folded
    before any symlink is followed, one leading slash."""
    return "/" + os.path.normpath(os.path.join(base, value)).lstrip("/")


def opencode_worktree(directory: str, env: Mapping[str, str]) -> Optional[str]:
    """The folder OpenCode 1.18.32 resolves a command's ``@name`` from, for a
    turn started with ``--dir directory``. None when it cannot be known.

    ``session/prompt.ts`` ``resolvePromptParts`` resolves ``@name`` with
    ``path.resolve(ctx.worktree, name)``. ``ctx.worktree`` is the ``sandbox``
    of ``project/project.ts`` ``fromDirectory`` (``instance-store.ts`` boot):
    the repository's top folder when ``Git.repo.discover`` finds one, and
    otherwise ``/`` (``project.ts`` ``resolve``: ``path.parse(input).root``).
    ``discover`` (``packages/core/src/git.ts``) takes the nearest folder at or
    above ``directory`` holding a ``.git``, then runs ``rev-parse
    --show-toplevel``, ``--git-dir`` and ``--git-common-dir`` there; either of
    the last two failing means no repository."""
    current = os.path.abspath(directory)
    while not os.path.exists(os.path.join(current, ".git")):
        parent = os.path.dirname(current)
        if parent == current:
            return "/"
        current = parent
    try:
        top = _git_output(current, env, "rev-parse", "--show-toplevel")
        if (_git_output(current, env, "rev-parse", "--git-dir") is None
                or _git_output(current, env, "rev-parse", "--git-common-dir") is None):
            return "/"
    except subprocess.SubprocessError:  # a hang, or a git a signal ended: unknown
        return None
    if top is None:
        return current
    top = top.rstrip("\r\n")
    return _js_resolve(current, top) if top else current


def _file_named_in(template: str, home: str, worktree: Optional[str]) -> Optional[str]:
    """The first ``@`` reference in a command's text that OpenCode reads a
    file's text in for, resolved as ``resolvePromptParts`` resolves it:
    ``~/`` from the home folder, anything else (an absolute path too) from the
    worktree. A folder is left alone: OpenCode lists its entries' names, one
    level, not their contents (``tool/read.ts`` ``list``). A worktree that
    could not be found (None) tries the home folder and every folder above
    it, so the check stays on the safe side."""
    if worktree is None:
        bases = [os.path.abspath(home)]
        while os.path.dirname(bases[-1]) != bases[-1]:
            bases.append(os.path.dirname(bases[-1]))
    else:
        bases = [worktree]
    for match in _TEMPLATE_FILE_RE.finditer(template):
        name = match.group(1)
        if not name:
            continue
        if name.startswith("~/"):
            candidates = [_js_resolve(home, name[2:])]
        else:
            candidates = [_js_resolve(base, name) for base in bases]
        # `fsys.stat` follows a link; a path it cannot stat is not read.
        if any(os.path.exists(c) and not os.path.isdir(c) for c in candidates):
            return name
    return None


def check_sources(
    env: Mapping[str, str],
    *,
    home: str,
    session_id: Optional[str] = None,
    command_name: Optional[str] = None,
    command_template: Optional[str] = None,
    command_args: Optional[str] = None,
    platform_commands: Optional[Mapping[str, object]] = None,
    account_provider: Optional[str] = None,
) -> None:
    """Raise :class:`OpenCodeConfigAuthorityError` when this turn must not run.

    ``env`` is the spawn env (its ``XDG_DATA_HOME`` is where OpenCode will
    read its auth and database). Workspace settings in ``WORKSPACE_KEYS_KEPT``
    (other agents, modes, commands, ``permission``, ``tools``, ``mcp``,
    ``model``, ...) are not refused: the top layer holds against them, except an
    ``mcp`` server named like one of Trinity's (trinity-enterprise#1900). An
    ``instructions`` entry other than ``INSTRUCTION_FILES_KEPT`` and a
    ``{file:…}`` substitution are refused on every turn: OpenCode reads them
    in with no guardrail check (trinity-enterprise#1382).

    ``account_provider``: the turn's provider when it is called at an account of
    its own (``opencode_provider.uses_builtin_account``); an auth entry that
    names one is refused (trinity-enterprise#1914).

    The command the turn runs is refused on every turn when OpenCode would run
    or read something for it with no tool call, so with no guardrail hook
    (trinity-enterprise#1382): a shell block, a file named with ``@``, or a
    name with a colon, whose text an MCP prompt can replace after this check.
    """
    commands = platform_commands or {}
    _check_home(home, commands)
    data_dir = env.get("XDG_DATA_HOME")
    if data_dir:
        _check_auth(data_dir, account_provider)
        _check_database(data_dir, session_id)
    if not command_name:
        return
    if ":" in command_name:
        # Trinity checks the text of a command whose name has no colon.
        _refuse(
            f"the command {_shown(command_name)}",
            "has a colon in its name, and an MCP server's prompt of that name would replace its text when it "
            "runs, after Trinity's checks",
            _FIX_COLON,
        )
    template, arguments = command_template or "", command_args or ""
    expanded = expand_command_template(template, arguments)
    if command_holds_shell_line(template, arguments):
        _refuse(
            f"the command {_shown(command_name)}",
            "holds a shell line (!`...`), which OpenCode runs before the model starts, with no guardrail check",
            _FIX_SHELL_BLOCK,
        )
    named = None
    if _TEMPLATE_FILE_RE.search(expanded):
        named = _file_named_in(expanded, home, opencode_worktree(home, env))
    if named:
        _refuse(
            f"the command {_shown(command_name)}",
            f"names the file {_shown('@' + named)}, which OpenCode reads into the turn without Trinity's "
            "guardrail checks",
            _FIX_TEMPLATE_FILE,
        )


# ---------------------------------------------------------------------------
# What was ignored, for the owner
# ---------------------------------------------------------------------------

def shared_config_ignored_keys(path: str) -> List[str]:
    """Keys of the shared ``opencode.json`` beyond the generated defaults,
    which no turn reads any more. Names only."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return ["(the whole file: it could not be read)"]
    if not isinstance(loaded, dict):
        return ["(the whole file: it is not a JSON object)"]
    return sorted(str(k) for k in loaded if k not in SHARED_CONFIG_DEFAULT_KEYS)


def turn_notice(env_names: Iterable[str], shared_keys: Iterable[str]) -> Optional[str]:
    """One sentence naming what this turn ignored, or ``None``."""
    env_names, shared_keys = list(env_names), list(shared_keys)
    parts = []
    if env_names:
        parts.append(
            "these .env names, which only the platform or the container can set: "
            + ", ".join(env_names)
        )
    if shared_keys:
        parts.append(
            "these keys of the shared OpenCode config, since Trinity builds OpenCode's "
            "configuration for each turn: " + ", ".join(shared_keys)
        )
    if not parts:
        return None
    return "Trinity ignored " + "; and ".join(parts) + "."
