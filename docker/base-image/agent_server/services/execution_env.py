"""Execution environment assembly for spawned runtime subprocesses (#1999).

Before this module, `.env` and the environment executions actually received
were two independent channels. The credential endpoints mirrored every
submitted key into the **long-lived agent-server process's** `os.environ`, and
every spawn passed `env={**os.environ, ...}` — so the file an operator inspects
and the values a subprocess inherits synced only inside one code path, in one
direction, with no delete phase.

Consequence (the reported bug): a key removed from `.env` by any non-mirroring
write path — SSH, `docker exec`, or an agent editing its own `.env` — kept
reaching every subsequently-spawned execution until the container restarted.
Invisible to `/proc/<pid>/environ` (an exec-time snapshot; runtime `os.environ`
mutations never appear there) and to `docker exec` (which gets the container
baseline, not this process's mutated env). **Credential revocation silently
failed**, and both standard inspection routes agreed with the file while
disagreeing with reality.

The fix makes the execution environment a pure function of three inspectable
inputs, rebuilt per spawn rather than accumulated in process state:

    INITIAL_ENV          the container baseline captured at import — what
                         `docker exec` shows. Never mutated.
    .env                 parsed fresh at every spawn; authoritative for
                         credentials, so a deleted key is deleted.
    RUNTIME_OVERRIDES    a small named dict for values that are deliberately
                         NOT `.env` credentials — the #1089 subscription-token
                         rotation and the #2114 boot-time subscription-shadow
                         arm (`arm_subscription_auth_guard`).

`RUNTIME_OVERRIDES` is applied AFTER the file, deliberately diverging from the
issue's sketched ordering. `/api/credentials/reload-token` rotates the
subscription token *without* writing `.env` (by design — "the subscription
token is not a .env credential"), so if a stale `CLAUDE_CODE_OAUTH_TOKEN` ever
appears in `.env` — an operator adding it by hand, a credential export that
captured it — file-last would silently serve the pre-rotation token and
re-open #1089 from the other side. An explicit hot-reload is the most recent
and most specific signal available; it wins. A `None` value means *force-unset*
(the `remove_api_key` case), which a plain dict merge cannot express.

No intra-package imports: this module is loadable standalone, so a test can
exercise it without importing the whole agent-server package.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

logger = logging.getLogger(__name__)

AGENT_HOME = Path("/home/developer")
ENV_FILE = AGENT_HOME / ".env"
# The `.env` the Gemini CLI prefers over `ENV_FILE`. Resolved at call time.
GEMINI_DOTENV = AGENT_HOME / ".gemini" / ".env"

# The container baseline: Docker `Config.Env` plus whatever `startup.sh`
# exported, captured at import — i.e. BEFORE any credential push can mirror
# into `os.environ`. This is exactly what `docker exec` shows an operator, and
# it is the reason the ghost class cannot recur: a key that is neither in the
# baseline nor in `.env` has no path into a spawned process.
INITIAL_ENV: Dict[str, str] = dict(os.environ)

# Env names `.env` may not set. `.env` is agent-writable (an execution can edit
# its own file), and this module now reads it at every spawn — a wider trigger
# than the old backend-only mirror. These names do not carry credentials; they
# redirect what the child process *executes* or *loads*, so a prompt-injected
# workspace could otherwise repoint the runtime binary or preload a shared
# object. Narrowing from the old mirror's "any key" is intentional.
PROTECTED_KEYS = frozenset({
    "PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "ENV", "IFS",
    # ent#787: Claude Code prepends this to every shell-form hook, the Bash
    # tool and stdio MCP servers, so a `.env` line would decide what runs them.
    "CLAUDE_CODE_SHELL_PREFIX",
    # trinity-enterprise#1001: the runtime is set at creation. `get_runtime()`
    # reads `os.environ` per request, so a mirrored `.env` value would run one
    # runtime under another's protection set (`RUNTIME_ENDPOINT_KEYS`).
    "AGENT_RUNTIME",
    # Node equivalents (#2010 review): every runtime here is a Node process, and
    # `NODE_OPTIONS=--require /tmp/x.js` is LD_PRELOAD for Node. NODE_REPL_*
    # and the loader flags are the same mechanism under other names.
    "NODE_OPTIONS", "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE",
    # git executes these as commands, so a .env key would be arbitrary
    # execution on the next fetch/push the agent runs.
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_PAGER",
    "GIT_EDITOR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT",
    # ent#615. `GIT_CONFIG_COUNT` was already here but its SLOTS were not, so
    # the guard covered the count and left the payload writable — and a slot
    # can set `core.sshCommand`, `core.pager`, `diff.external` or
    # `credential.helper`, i.e. the same execution vectors as the names above,
    # by another route.
    #
    # `GIT_CONFIG_NOSYSTEM` becomes load-bearing with ent#615: `/etc/gitconfig`
    # is now where the credential helper is registered (alongside the #1595 gc
    # guards), so ONE `.env` line would disable both — and a helper that
    # silently stops running is a fetch/push outage with no error that names it.
    # `GIT_ASKPASS`/`GIT_PROXY_COMMAND` are the other two git-executes-this
    # names.
    "GIT_CONFIG_NOSYSTEM", "GIT_ASKPASS", "GIT_PROXY_COMMAND",
    # trinity-enterprise#986: these relocate the Gemini CLI's settings (and its
    # extensions/commands dirs) away from the ~/.gemini/settings.json that the
    # platform keeps the usage-statistics opt-out in.
    "GEMINI_CLI_HOME", "GEMINI_CLI_SYSTEM_SETTINGS_PATH", "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
    # trinity-enterprise#1093: these could detach the `/etc/claude-code` file
    # tier's `env` (the vendor-traffic opt-out and the #1001 routing pins) from
    # the CLI: one relocates the managed-settings path (a stub on 2.1.322, but
    # that is its only purpose); the other keeps only the highest admin tier's
    # `env` (an org's remote managed settings, when present) instead of merging
    # every tier's. Refused on every runtime: no other runtime reads them, and a
    # runtime is set at creation.
    "CLAUDE_CODE_MANAGED_SETTINGS_PATH", "CLAUDE_CODE_DISABLE_ADMIN_ENV_UNION",
    # More program start-up settings. A backstop, kept short on purpose: the
    # owner's `.env` legitimately carries other settings, and which name a
    # credential ask may fill is decided by the backend (`credential_ask_policy`).
    "GIT_CONFIG_PARAMETERS", "SHELLOPTS", "PS4", "PERL5OPT", "PERL5DB",
})

# Prefix-matched companions to PROTECTED_KEYS: `GIT_CONFIG_KEY_<n>` /
# `GIT_CONFIG_VALUE_<n>` are an unbounded family, so they cannot be listed.
PROTECTED_KEY_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


# trinity-enterprise#1001: names that decide WHERE a runtime sends its traffic,
# and with it the API key or OAuth token that traffic carries. `.env` is
# agent-writable, so one line here would route every later turn through a host
# of the writer's choosing. A value from the container baseline still applies:
# a sanctioned proxy or endpoint is the platform's to set, never the file's.
#
# Proxy and TLS-trust names apply to every runtime (each one's HTTP client
# honours them), in both cases, because Claude Code and Gemini read the
# lowercase spelling first. `SSL_CERT_FILE` is Codex's CA bundle after
# `CODEX_CA_CERTIFICATE`.
ROUTING_KEYS = frozenset({
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED", "SSL_CERT_FILE",
})

# Each runtime's own endpoint names, protected on that runtime only, read from
# the CLI version the image pinned then (Claude Code 2.1.322, Codex 0.147.0,
# Gemini 0.62.0). Claude Code is now 2.1.355 (#5403): its binary was not
# re-read, and the changelog for 2.1.323 to 2.1.355 adds no endpoint name. A Claude agent's `.env` may still carry `OPENAI_BASE_URL` for its own
# MCP servers and scripts (`${OPENAI_BASE_URL}/v1` is a documented `.mcp.json`
# shape): Claude Code never reads it, and neither does that Codex.
RUNTIME_ENDPOINT_KEYS = {
    "claude": frozenset({
        "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "ANTHROPIC_AWS_BASE_URL",
        "ANTHROPIC_GOOGLE_CLOUD_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
        "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE",
        "ANTHROPIC_UNIX_SOCKET",
        # The CLI's fallback when ANTHROPIC_BASE_URL is empty (its Files API
        # calls, with the auth headers), so pinning one without the other
        # opens the second.
        "CLAUDE_CODE_API_BASE_URL",
    }),
    "codex": frozenset({
        "CODEX_REFRESH_TOKEN_URL_OVERRIDE", "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
        "CODEX_AUTHAPI_BASE_URL", "CODEX_EXEC_SERVER_URL",
        "CODEX_EXEC_SERVER_NOISE_REGISTRY_URL", "CODEX_CA_CERTIFICATE",
    }),
    "gemini": frozenset({
        "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL", "CODE_ASSIST_ENDPOINT",
    }),
    # trinity-enterprise#1385, read from OpenCode 1.18.32 and the provider SDKs
    # it bundles: the Anthropic and OpenAI SDKs take their endpoint from these
    # names when no `baseURL` option is set, the models catalog supplies a
    # provider's `api` URL, and the binary trusts the system CA store.
    #
    # The bundled models catalog also builds two providers' whole address from
    # a name: `neon` (`${NEON_AI_GATEWAY_BASE_URL}/v1`) and `databricks`
    # (`https://${DATABRICKS_HOST}/...`). A real turn on each, with the name in
    # `.env`, went to the address it named. Checked the same way and NOT read
    # for a model call at 1.18.32 (the call went to the provider's own host):
    # `OPENROUTER_BASE_URL`, `OPENAI_API_BASE`, `OLLAMA_HOST`,
    # `GOOGLE_GENERATIVE_AI_BASE_URL`, `GROQ_BASE_URL`, `AWS_ENDPOINT_URL` and
    # `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`; `AZURE_OPENAI_ENDPOINT` is not in the
    # binary at all (its Azure SDK builds the address from the resource name).
    "opencode": frozenset({
        "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
        "OPENCODE_MODELS_URL", "OPENCODE_MODELS_PATH", "SSL_CERT_DIR",
        "NEON_AI_GATEWAY_BASE_URL", "DATABRICKS_HOST",
    }),
}

# trinity-enterprise#1385: names a runtime reads that decide what it loads or
# which provider it calls, refused from `.env` on that runtime only. On
# OpenCode the model's `provider/` prefix is where the call goes, so the
# agent's model is the platform's to set (it is in the container env).
RUNTIME_PROTECTED_KEYS = {
    "opencode": frozenset({
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
        "AGENT_RUNTIME_MODEL",
    }),
}

# Whole families refused on one runtime. OpenCode reads dozens of `OPENCODE_*`
# names (config paths, extra config content, auth content, plugin and share
# switches), and its binary is a Bun executable, so a list of names would go
# stale on the next version; a family fails safe instead. A name the platform
# documents for `.env` is let through by `RUNTIME_ENV_ALLOW` below.
RUNTIME_PROTECTED_KEY_PREFIXES = {
    "opencode": ("OPENCODE_", "BUN_"),
}

# The `.env` names a protected family keeps, per runtime: the OpenCode
# settings the platform documents for an agent's `.env`. Exact names, plus
# `OPENCODE_PROVIDER_<ID>_<FIELD>` patterns.
#
# None of them is an address. A provider's address and its driver
# (`OPENCODE_PROVIDER_<ID>_BASE_URL` / `_NPM`, `OPENCODE_OLLAMA_BASE_URL`)
# decide where the agent's model calls go and with which key, so they are
# refused like the rest of the family (trinity-enterprise#1385): one written by
# the agent would send its next turn to a host of its choosing. A value in the
# container environment still applies, as for every protected name.
_OPENCODE_PROVIDER_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_OPENCODE_ENV_ALLOW_NAMES = frozenset({
    "OPENCODE_OLLAMA_MODELS", "OPENCODE_STALL_TIMEOUT_SEC", "OPENCODE_STALL_RETRIES",
})
_OPENCODE_ENV_ALLOW_PATTERNS = (
    re.compile(rf"OPENCODE_PROVIDER_{_OPENCODE_PROVIDER_ID}_(?:API_KEY|MODELS|IMAGES|CONTEXT)"),
)
RUNTIME_ENV_ALLOW = {
    "opencode": (_OPENCODE_ENV_ALLOW_NAMES, _OPENCODE_ENV_ALLOW_PATTERNS),
}

# trinity-enterprise#1093: Claude Code's vendor-traffic opt-out, held at "1" by
# the root-owned `managed-settings.d/70-vendor-telemetry.json`. Refused from
# `.env` on Claude only: other CLIs, SDKs and MCP servers read the generic
# `DISABLE_TELEMETRY` / `DISABLE_ERROR_REPORTING` too, and a Gemini or Codex
# agent may still set them for its own tools.
RUNTIME_OPT_OUT_KEYS = {
    "claude": frozenset({
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING",
    }),
}

# Refused from `.env` but never pinned to a value (`routing_pins`). OpenSSL
# opens `SSL_CERT_FILE` even when it is "", so an empty pin would break TLS for
# every child tool; Claude Code ignores `ANTHROPIC_UNIX_SOCKET` in every
# settings file, so there is no settings route to pin against.
_UNPINNED_ROUTING_KEYS = frozenset({"SSL_CERT_FILE", "ANTHROPIC_UNIX_SOCKET"})

# A pin's value when the container has none, where "" would not mean "the
# default": Gemini reads `CODE_ASSIST_ENDPOINT` with `??`, so "" would become
# the host.
_PIN_DEFAULTS = {"CODE_ASSIST_ENDPOINT": "https://cloudcode-pa.googleapis.com"}


def is_protected_key(key: str) -> bool:
    """True when `.env` may not set ``key`` (exact name or protected family)."""
    return (
        key in PROTECTED_KEYS
        or key.startswith(PROTECTED_KEY_PREFIXES)
        or is_routing_key(key)
        or is_opt_out_key(key)
        or is_runtime_protected_key(key)
        or is_source_fenced_key(key)
    )


def is_runtime_protected_key(key: str) -> bool:
    """True when this agent's runtime refuses ``key`` from `.env`: an exact
    name, or a member of a protected family that its allowlist does not keep."""
    family = runtime_family()
    if key in RUNTIME_PROTECTED_KEYS.get(family, ()):
        return True
    prefixes = RUNTIME_PROTECTED_KEY_PREFIXES.get(family, ())
    if not prefixes or not key.startswith(prefixes):
        return False
    names, patterns = RUNTIME_ENV_ALLOW.get(family, (frozenset(), ()))
    return not (key in names or any(p.fullmatch(key) for p in patterns))


def refused_env_names(env_file: Path = ENV_FILE) -> list:
    """The names `.env` sets that `build_execution_env` ignores, sorted, each
    as `display_env_name` shows it. Names only, for a notice the owner can
    read; never values. At most `REFUSED_FAMILY_NAMES_MAX` names, then one
    ``(and N more)`` entry."""
    names = sorted({display_env_name(key) for key in parse_env_file(env_file) if is_protected_key(key)})
    if len(names) > REFUSED_FAMILY_NAMES_MAX:
        rest = len(names) - REFUSED_FAMILY_NAMES_MAX
        names = names[:REFUSED_FAMILY_NAMES_MAX] + [f"(and {rest} more)"]
    return names


def refused_env_set(env_file: Path = ENV_FILE) -> frozenset:
    """The names `.env` gives a value that `build_execution_env` ignores, as
    written. For a check against a known name; `refused_env_names` is the form
    to show."""
    return frozenset(
        key for key, value in parse_env_file(env_file).items() if value.strip() and is_protected_key(key)
    )


# ---------------------------------------------------------------------------
# What the owner is shown about refused names (trinity-enterprise#1385)
# ---------------------------------------------------------------------------

# A name `.env` sets is agent-written text. It is shown as written only when it
# is a plain variable name of at most this length; anything else is shown in a
# fixed alphabet (`_SAFE_NAME_CHARS`, everything else as `\xNN` / `\uNNNN`),
# cut at this length and marked with its full length. So a shown name holds no
# control character, comma, quote or markup, and no space or bracket outside
# the cut marker (`...[N chars]`); one that was not plain is never a plain name
# either (it starts with a digit, or holds `.`, `-`, `\` or the cut marker), so
# it cannot read as another name. Used for the owner's
# record, the per-turn notice and the log lines below, on every runtime.
REFUSED_NAME_MAX_LEN = 128
_PLAIN_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SAFE_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")

# The record keeps every name refused by its exact name (a fixed, short list)
# and, of the names refused as members of a family (`OPENCODE_*`, `BUN_*`,
# `GIT_CONFIG_KEY_*`, ...), the first this many.
# Past that, `refused_names_truncated()` says the list is incomplete, so a flood
# of family names can neither grow the record nor push an exact name out of it.
REFUSED_FAMILY_NAMES_MAX = 32

# Shown name -> when a run environment last left it out (ISO-Z). Memory only:
# the agent can rewrite `.env`, not this process, so removing a line after it
# was refused does not remove it here. Lost when the agent server restarts.
_REFUSED_AT_SPAWN: Dict[str, str] = {}
_REFUSED_FAMILY_COUNT = 0
_REFUSED_TRUNCATED = False
_REFUSED_LOCK = threading.Lock()


def display_env_name(key: str) -> str:
    """``key`` as the owner is shown it (see `REFUSED_NAME_MAX_LEN`)."""
    if len(key) <= REFUSED_NAME_MAX_LEN and _PLAIN_ENV_NAME.fullmatch(key):
        return key
    shown = []
    used = 0
    for ch in key:
        if ch in _SAFE_NAME_CHARS:
            piece = ch
        else:
            point = ord(ch)
            piece = f"\\x{point:02x}" if point < 0x100 else (
                f"\\u{point:04x}" if point < 0x10000 else f"\\U{point:08x}")
        if used + len(piece) > REFUSED_NAME_MAX_LEN:
            return "".join(shown) + f"...[{len(key)} chars]"
        shown.append(piece)
        used += len(piece)
    return "".join(shown)


def _reports_refusals() -> bool:
    """The owner's record of refused names is kept on OpenCode only."""
    return runtime_family() == "opencode"


def _refused_by_exact_name(key: str) -> bool:
    return (
        key in PROTECTED_KEYS
        or is_routing_key(key)
        or is_opt_out_key(key)
        or key in RUNTIME_PROTECTED_KEYS.get(runtime_family(), ())
        or (key in _SOURCE_FENCED_KEYS and model_source_marked())
    )


def _note_refused(key: str) -> None:
    """Record that a run environment left ``key`` out. Name only."""
    global _REFUSED_FAMILY_COUNT, _REFUSED_TRUNCATED
    if not _reports_refusals():
        return
    shown = display_env_name(key)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with _REFUSED_LOCK:
        if shown not in _REFUSED_AT_SPAWN and not _refused_by_exact_name(key):
            if _REFUSED_FAMILY_COUNT >= REFUSED_FAMILY_NAMES_MAX:
                _REFUSED_TRUNCATED = True
                return
            _REFUSED_FAMILY_COUNT += 1
        _REFUSED_AT_SPAWN[shown] = now


def refused_at_spawn() -> Dict[str, str]:
    """Copy of the record: shown name -> when it was last left out."""
    with _REFUSED_LOCK:
        return dict(_REFUSED_AT_SPAWN)


def refused_names_truncated() -> Optional[bool]:
    """Whether the record left out family names past its cap; ``None`` on a
    runtime that keeps no record."""
    if not _reports_refusals():
        return None
    with _REFUSED_LOCK:
        return _REFUSED_TRUNCATED


def is_routing_key(key: str) -> bool:
    """True when ``key`` decides where this agent's runtime sends its traffic."""
    return key in ROUTING_KEYS or key in RUNTIME_ENDPOINT_KEYS.get(runtime_family(), ())


def is_opt_out_key(key: str) -> bool:
    """True when ``key`` is this agent's runtime's vendor-traffic opt-out."""
    return key in RUNTIME_OPT_OUT_KEYS.get(runtime_family(), ())


def routing_pins(family: Optional[str] = None) -> Dict[str, str]:
    """``{name: value}`` that holds each routing name of ``family`` (default:
    this container's) at the container's own value, or at a value meaning "the
    CLI's default" when the container has none.

    For a runtime that reads these names from a file the agent can write, where
    only an explicit value wins: Claude Code's settings `env` (the policy
    drop-in `hooks/write-routing-env.py` keeps a copy of the Claude set) and
    the Gemini CLI's own `.env` loader.
    """
    family = family or runtime_family()
    names = (ROUTING_KEYS | RUNTIME_ENDPOINT_KEYS.get(family, frozenset())) - _UNPINNED_ROUTING_KEYS
    return {name: INITIAL_ENV.get(name, _PIN_DEFAULTS.get(name, "")) for name in sorted(names)}


_EXPORT_PREFIX = re.compile(r"^export\s+")


def strip_protected_env_lines(path: Path) -> list:
    """Remove every line of a dotenv file that sets a `.env`-protected name and
    return those names, sorted.

    For `$CODEX_HOME/.env`: the Codex CLI loads it at start and it OVERWRITES
    the process env (only `CODEX_*` names are refused there), so the refusal in
    `build_execution_env` would not hold. `$CODEX_HOME` sits under the
    agent-writable `$TMPDIR`. A line counts when, after whitespace, a BOM and an
    optional `export`, it starts with a name followed by `=`; anything else is
    left exactly as written.

    A file this process cannot read, the CLI (same user) cannot read either, so
    that returns ``[]``. A protected line that cannot be removed raises
    `OSError`: running the CLI anyway would apply it.
    """
    try:
        if not path.is_file():
            return []
        raw = path.read_text(encoding="utf-8", errors="replace")
        mode = path.stat().st_mode & 0o777
    except OSError as e:
        logger.warning("could not read %s to remove protected names: %s", path, e)
        return []
    kept, removed = [], set()
    for line in raw.splitlines(keepends=True):
        body = _EXPORT_PREFIX.sub("", line.strip().lstrip("\ufeff").strip(), count=1)
        key, sep, _ = body.partition("=")
        key = key.strip()
        if sep and key and is_protected_key(key):
            removed.add(key)
            continue
        kept.append(line)
    if not removed:
        return []
    names = ", ".join(sorted(removed))
    _replace_file(path, "".join(kept).encode("utf-8"), mode)
    logger.warning(
        "removed %s from %s: the CLI loads that file over the process env, and "
        "these names are not settable from an agent's files", names, path,
    )
    return sorted(removed)


def _replace_file(path: Path, content: bytes, mode: int) -> None:
    """Atomic write beside ``path``; a symlink there is replaced, not followed."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# trinity-enterprise#1772: the Gemini CLI reads its `.env` with the npm `dotenv`
# parser, which takes more than `KEY=value` lines: `KEY: value`, a line break
# before the `=`, and U+2028/U+2029 as line ends.
_DOTENV_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_DOTENV_LINE_END = re.compile("[\n\r\u2028\u2029]")
_REMOVED_LINE = "# removed, not settable from this file"


def _protected_dotenv_names(text: str) -> Iterator[Tuple[str, int]]:
    """``(name, offset)`` of each `.env`-protected name the `dotenv` parser
    could take as a key in ``text``: first on its line (or after `export`) and
    followed by `=` or `:`. Quoting is not followed, so a line inside a
    multi-line value counts too: too many, never too few."""
    previous: Optional[str] = None
    previous_end = 0
    match = _DOTENV_NAME.search(text)
    while match:
        following = _DOTENV_NAME.search(text, match.end())
        after = text[match.end():following.start() if following else len(text)]
        if after.replace("\ufeff", "").lstrip()[:1] in ("=", ":") and is_protected_key(match.group()):
            before = text[previous_end:match.start()].replace("\ufeff", "")
            pieces = _DOTENV_LINE_END.split(before)
            first_on_line = (previous is None or len(pieces) > 1) and not pieces[-1].strip()
            if first_on_line or (previous == "export" and not before.strip()):
                yield match.group(), match.start()
        previous, previous_end = match.group(), match.end()
        match = following


def _git_slots(env_file: Path) -> Set[str]:
    """The `PROTECTED_KEY_PREFIXES` names a `dotenv` parser could read from
    ``env_file``. Empty for a file that cannot be read or is over the cap."""
    try:
        if not env_file.is_file() or env_file.stat().st_size > _ENV_FILE_MAX_BYTES:
            return set()
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return {name for name, _ in _protected_dotenv_names(text) if name.startswith(PROTECTED_KEY_PREFIXES)}


def strip_gemini_dotenv(path: Optional[Path] = None) -> List[str]:
    """Replace every line of the Gemini CLI's own `.env` that sets a
    `.env`-protected name by a comment; return those names, sorted.

    For `~/.gemini/.env` only. The CLI loads the first `.env` it finds, this one
    before `~/.env`, and sets each name its process env does not hold. It skips
    the refused names in `~/.env` by itself (`advanced.excludedEnvVars` in the
    root-owned `/etc/gemini-cli/settings.json`), but never in a `.gemini`
    folder. A missing file is not created: an empty one would hide `~/.env` from
    a CLI started in the agent's terminal.

    A comment, not a deletion, so the lines around it cannot join into a new
    assignment. A file the CLI could not read either returns ``[]``. One that
    cannot be rewritten, or is neither a file nor a folder (the CLI would wait
    on a pipe for its content), raises `OSError`.
    """
    path = path or GEMINI_DOTENV
    try:
        info = path.stat()
        regular = stat.S_ISREG(info.st_mode)
        text = path.read_bytes().decode("utf-8", "surrogateescape") if regular else ""
    except OSError:
        return []
    if not regular and not stat.S_ISDIR(info.st_mode):
        raise OSError(f"{path} is not a regular file")
    kept: List[str] = []
    removed: Set[str] = set()
    done = 0
    for name, offset in _protected_dotenv_names(text):
        removed.add(name)
        if offset < done:
            continue
        start = max(text.rfind("\n", done, offset), text.rfind("\r", done, offset)) + 1 or done
        ends = [at for at in (text.find("\n", offset), text.find("\r", offset)) if at != -1]
        kept += [text[done:start], _REMOVED_LINE]
        done = min(ends, default=len(text))
    if not removed:
        return []
    _replace_file(
        path, "".join([*kept, text[done:]]).encode("utf-8", "surrogateescape"), stat.S_IMODE(info.st_mode),
    )
    names = sorted(removed)
    logger.warning(
        "removed %s from %s: the Gemini CLI loads that file itself, and these "
        "names are not settable from an agent's files", ", ".join(map(display_env_name, names)), path,
    )
    return names


# NOTE (#1999, revised by #2023): the parsing below WAS byte-faithful to the export
# loop this replaces. That loop's exact quirks are a published contract — the
# ent#127 "is this credential set" predicate
# (`services/credential_requirements_service._env_pairs`) is *defined* as
# agreement with it, and its source is spliced into an in-container probe. This
# issue is about the LIFECYCLE (a removed key must stop applying), not about
# parsing; changing both at once would silently move that predicate under a
# security fix. Improving the parse — one matched quote pair instead of
# peeling every layer, unescaping what the writer escaped, honouring
# `export ` — is a real improvement and a separate change, with ent#127's
# parity test as its gate.

# `.env` is written by the platform but editable in-container; cap the read so
# a runaway file cannot be loaded into memory at every single spawn.
_ENV_FILE_MAX_BYTES = 1024 * 1024

# Values that are deliberately not `.env` credentials. `None` = force-unset.
_RUNTIME_OVERRIDES: Dict[str, Optional[str]] = {}

# API-key-style Claude auth names a subscription force-unsets (#2114). Claude
# Code prefers either of these over CLAUDE_CODE_OAUTH_TOKEN, so a stale value
# arriving via the `.env` merge silently shadows subscription auth at every
# spawn. ANTHROPIC_AUTH_TOKEN rides along: same precedence, same shadow class.
SUBSCRIPTION_SHADOW_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# trinity-enterprise#1597: a container on a managed model source. The backend
# writes the marker into the container baseline, with the source's token as
# `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` pinned to the source. Any other
# Anthropic credential reaching a spawn would travel to the source, so on such a
# container the spawn env fails closed: `.env` cannot replace the token, and the
# two other Claude credential names are removed from every spawn, last.
MODEL_SOURCE_ENV = "TRINITY_MODEL_SOURCE"
MODEL_SOURCE_MANAGED = "managed"
MODEL_SOURCE_TOKEN_KEY = "ANTHROPIC_AUTH_TOKEN"
MODEL_SOURCE_UNSET_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")

# trinity-enterprise#1350: the same fence on OpenCode, which can reach many
# providers. Every name that could pay, name a provider or its address, or
# describe the source itself comes from the platform alone: refused from `.env`,
# removed from every spawn, and then the source's own names are put back from
# the baseline. `TRINITY_EXTRA_SECRET_PREFIXES` is what gets redacted.
_SOURCE_FENCED_KEYS = frozenset({
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENROUTER_API_KEY", "OPENCODE_DEFAULT_PROVIDER_BASE_URL",
    "OPENCODE_OLLAMA_BASE_URL", "OPENCODE_OLLAMA_MODELS",
})
_SOURCE_FENCED_PREFIXES = ("OPENCODE_PROVIDER_",)
_SOURCE_OWN_PREFIXES = (MODEL_SOURCE_ENV, "TRINITY_EXTRA_SECRET_PREFIXES")

# Runtime names that mean "Claude Code" — mirrors the backend's
# CLAUDE_RUNTIME_NAMES (src/backend/services/agent_service/helpers.py),
# including its unset/empty→claude default. This module is deliberately
# import-free (loadable standalone), so the pair is kept by this comment,
# not by an import.
_CLAUDE_RUNTIME_NAMES = frozenset({"claude-code", "claude"})
# The other two families, mirroring `runtime_adapter._GEMINI_RUNTIMES` /
# `_CODEX_RUNTIMES` the same way.
_GEMINI_RUNTIME_NAMES = frozenset({"gemini-cli", "gemini"})
_CODEX_RUNTIME_NAMES = frozenset({"codex"})
_OPENCODE_RUNTIME_NAMES = frozenset({"opencode"})


def runtime_family() -> Optional[str]:
    """``"claude"``, ``"codex"``, ``"gemini"``, ``"opencode"`` or ``None`` for
    this container.

    Read from the container baseline, never from `.env` or `os.environ`: a
    `.env` `AGENT_RUNTIME` must not choose which endpoint names it may set.
    Unset/empty means Claude, as everywhere else.
    """
    runtime = (INITIAL_ENV.get("AGENT_RUNTIME") or "claude-code").lower()
    if runtime in _CLAUDE_RUNTIME_NAMES:
        return "claude"
    if runtime in _CODEX_RUNTIME_NAMES:
        return "codex"
    if runtime in _GEMINI_RUNTIME_NAMES:
        return "gemini"
    if runtime in _OPENCODE_RUNTIME_NAMES:
        return "opencode"
    return None


def model_source_managed() -> bool:
    """Is this container on a managed model source? Read from the container
    baseline only, never `.env`: the file cannot switch the fence on or off.
    Claude Code and OpenCode have a source env path (trinity-enterprise#1350)."""
    return (
        INITIAL_ENV.get(MODEL_SOURCE_ENV) == MODEL_SOURCE_MANAGED
        and runtime_family() in ("claude", "opencode")
    )


def model_source_marked() -> bool:
    """Does an OpenCode container's baseline mention a managed model source at
    all? True with ``model_source_managed()`` False is a marker this image
    cannot read: the fence holds and the turn is refused, so such a container
    never runs on another payer's key (trinity-enterprise#1350)."""
    return runtime_family() == "opencode" and any(
        name.startswith(MODEL_SOURCE_ENV) for name in list(INITIAL_ENV)
    )


def is_source_fenced_key(key: str) -> bool:
    """True when only the platform may set ``key``, because this OpenCode
    container is on a managed model source."""
    return (
        key in _SOURCE_FENCED_KEYS
        or key.startswith(_SOURCE_FENCED_PREFIXES + _SOURCE_OWN_PREFIXES)
    ) and model_source_marked()


# Keys whose file-supplied value build_execution_env has already WARNed about
# suppressing (names only). Per-key, actively invalidated: a key that stops
# being suppressed-from-file is discarded, so a key removed from `.env` and
# later re-added warns again instead of going silent for the process lifetime.
_SPAWN_SUPPRESS_WARNED: set = set()

# Keys this process has mirrored into `os.environ` from `.env`. Tracked so the
# mirror can *remove* what a newly-written `.env` no longer contains without
# ever touching a key that came from the container baseline.
_MIRRORED_KEYS: set = set()


# ---------------------------------------------------------------------------
# .env parsing
# ---------------------------------------------------------------------------

def format_env_line(key: str, value: str) -> str:
    """Encode one `KEY="value"` line — the exact inverse of
    :func:`unquote_env_value` (#2023).

    Lives beside its inverse on purpose. The encode half used to be inline in
    `routers/credentials.py` and the decode half elsewhere, which is how they
    came to disagree: the writer escaped `"` and the reader never reversed it,
    so every credential containing a quote round-tripped corrupted. Two halves
    of one encoding belong in one file, where a change to either is visibly a
    change to both.

    Backslash is escaped BEFORE quote. The other order is not merely untidy —
    it is undecodable: a value ending in `\\` would produce `KEY="a\\"`, whose
    closing quote reads as escaped.
    """
    # `\n` / `\r` are rejected, not escaped (#2023 review). The reader is
    # line-oriented, so a value containing a newline decodes such that a NEW KEY
    # appears in `build_execution_env` — and `PROTECTED_KEYS` refuses
    # `LD_PRELOAD` but not `ANTHROPIC_API_KEY`, `GITHUB_PAT` or
    # `CLAUDE_CODE_OAUTH_TOKEN`. Escaping them would make the encoding
    # reversible on paper while leaving every other `.env` consumer (a shell
    # sourcing the file, the ent#127 probe) reading two lines. Operator-supplied
    # input, and no credential format contains a newline, so refusing at the
    # writer is both safe and honest — the caller gets a named error instead of
    # a file that silently means something else.
    if "\n" in value or "\r" in value:
        raise ValueError(
            f"value for {key!r} contains a newline or carriage return; "
            ".env is line-oriented and such a value would define an extra key"
        )
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"'


def unquote_env_value(value: str) -> str:
    """Reverse the `.env` writer's quoting for ONE value (#2023).

    Strips a single matched quote pair and, inside a DOUBLE-quoted value only,
    reverses the writer's escaping (`routers/credentials.py`): `\\"` -> `"` and
    `\\\\` -> `\\`. Single-quoted values are taken literally, which is what a
    shell would do and what the writer never produces.

    Why not `.strip('"').strip("'")`, which is what this replaces: that removes
    quote CHARACTERS from both ends and never reverses `\\"`, so any credential
    containing a double quote round-tripped corrupted — injected as `a"b`,
    read back by the agent as `a\\"b`, and used to authenticate as the wrong
    string. It also ate a legitimate trailing quote from an unquoted value.

    One pass, not two sequential `.replace()` calls: reversing `\\\\` and then
    `\\"` would turn `\\\\"` (an escaped backslash followed by the closing
    context) into the wrong thing. A single scan consumes each escape exactly
    once.
    """
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        inner = value[1:-1]
        if value[0] != '"':
            return inner
        out = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner) and inner[i + 1] in ('"', "\\"):
                out.append(inner[i + 1])
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    return value


def parse_env_file(path: Path = ENV_FILE) -> Dict[str, str]:
    """Parse a `.env` file into a dict. Never raises.

    Matches the writer in `routers/credentials.py`, which emits
    `KEY="value"` with embedded `"` backslash-escaped. Tolerant of the shapes a
    human or an agent produces: `export KEY=value`, single quotes, no quotes,
    comments, blank lines, CRLF. A malformed line is skipped, not fatal — this
    runs on the spawn path, where refusing to parse would mean refusing to run.
    """
    try:
        if not path.is_file():
            return {}
        size = path.stat().st_size
        if size > _ENV_FILE_MAX_BYTES:
            logger.warning(
                "%s is %d bytes (> %d cap); ignoring it for execution env",
                path, size, _ENV_FILE_MAX_BYTES,
            )
            return {}
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning("could not read %s for execution env: %s", path, e)
        return {}

    parsed: Dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        parsed[key] = unquote_env_value(value.strip())
    return parsed


# ---------------------------------------------------------------------------
# Runtime overrides (#1089)
# ---------------------------------------------------------------------------

def set_runtime_override(key: str, value: Optional[str]) -> None:
    """Record a non-`.env` value for spawned processes. `None` = force-unset."""
    _RUNTIME_OVERRIDES[key] = value


def clear_runtime_override(key: str) -> None:
    _RUNTIME_OVERRIDES.pop(key, None)


def runtime_overrides() -> Mapping[str, Optional[str]]:
    """Read-only view — for diagnostics and tests, not for mutation."""
    return dict(_RUNTIME_OVERRIDES)


def arm_subscription_auth_guard() -> bool:
    """Arm force-unset overrides for API-key-style Claude auth when this
    container's boot baseline says subscription auth is active (#2114).

    Trigger: `INITIAL_ENV` carries a truthy `CLAUDE_CODE_OAUTH_TOKEN` on a
    Claude runtime. The baseline is trustworthy for this because the backend
    bakes the two auth vars mutually exclusively (subscription ⇒ token set,
    API key popped — lifecycle.py) and `startup.sh` exports the rotated
    override-file token BEFORE this server launches — so after any plain
    restart the current token IS the baseline while `_RUNTIME_OVERRIDES`
    starts empty. Without this arm, a stale `.env`-resident key re-shadows
    subscription auth on every spawn until the next hot-reload (#2114).

    Deliberately gated OFF for non-Claude runtimes: a vestigial subscription
    token baked into a pre-#1187 Gemini/Codex container must not strip a
    `.env` `ANTHROPIC_API_KEY` the agent's own scripts may use — on those
    runtimes the key never shadows anything (they authenticate from their own
    keys). Truthiness, not presence: the platform-key create path can bake an
    empty-string value, which must not arm.

    Called from agent-server boot (main.py), never at module import, so tests
    control `INITIAL_ENV` before arming. Idempotent; returns True when armed.
    """
    runtime = (INITIAL_ENV.get("AGENT_RUNTIME") or "claude-code").lower()
    if runtime not in _CLAUDE_RUNTIME_NAMES:
        return False
    if not INITIAL_ENV.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return False
    for key in SUBSCRIPTION_SHADOW_KEYS:
        set_runtime_override(key, None)
    logger.info(
        "subscription auth active (baseline token): spawn env force-unsets %s",
        ", ".join(SUBSCRIPTION_SHADOW_KEYS),
    )
    return True


# ---------------------------------------------------------------------------
# The spawn-path entry point
# ---------------------------------------------------------------------------

def build_execution_env(
    extra: Optional[Mapping[str, str]] = None,
    env_file: Path = ENV_FILE,
    *,
    drop: Iterable[str] = (),
) -> Dict[str, str]:
    """Assemble the environment for one spawned runtime subprocess.

    Precedence, lowest to highest: container baseline → `.env` → runtime
    overrides → `extra` → `drop`. `extra` is after the file so `EXECUTION_TAG_NAME`
    (#407 orphan sweep) can never be displaced by a `.env` key of the same name.
    `drop` (#3470) removes keys LAST: a per-spawn OAuth credential has to take
    `ANTHROPIC_API_KEY` away from that one spawn, because Claude Code prefers the
    key over the token, and a mapping cannot express an absence.
    """
    env: Dict[str, str] = dict(INITIAL_ENV)
    # Read at boot only (`write-runtime-config.py`); it holds what the owner
    # keeps for themselves (trinity-enterprise#1636), so no turn carries it.
    env.pop("AGENT_GUARDRAILS", None)
    managed = model_source_managed()

    file_env = parse_env_file(env_file)
    # trinity-enterprise#1385: every branch of this loop that leaves a name out
    # records it for the owner (`_note_refused`, a no-op off OpenCode; a test
    # holds each `continue` here to it).
    for key, value in file_env.items():
        if is_source_fenced_key(key) or (
            managed and (key == MODEL_SOURCE_TOKEN_KEY or key in MODEL_SOURCE_UNSET_KEYS)
        ):
            _note_refused(key)
            logger.warning(
                "ignoring %s from .env: this agent's model use goes through a "
                "managed model source, which only the platform sets", display_env_name(key),
            )
            continue
        if is_routing_key(key):
            _note_refused(key)
            logger.warning(
                "ignoring %s from .env: it decides where the runtime sends its "
                "traffic and credentials, so only the platform or the container "
                "can set it", display_env_name(key),
            )
            continue
        if is_opt_out_key(key):
            _note_refused(key)
            logger.warning(
                "ignoring %s from .env: it is part of the runtime's vendor-traffic "
                "opt-out, which the platform holds on", display_env_name(key),
            )
            continue
        if is_protected_key(key):
            _note_refused(key)
            logger.warning(
                "ignoring %s from .env: it controls what the runtime executes "
                "or loads and is not settable from credentials", display_env_name(key),
            )
            continue
        env[key] = value

    # trinity-enterprise#1001: the Gemini CLI loads `~/.env` (or
    # `~/.gemini/.env`) itself and sets each name the process env does not
    # already hold, "" included. So a name refused above is handed over pinned,
    # never absent, or that loader would set it from the same file.
    #
    # trinity-enterprise#1772: every other exact name is held by the root-owned
    # `/etc/gemini-cli/settings.json`, because "" is not "unset" for some of them
    # (git runs an empty GIT_SSH_COMMAND). The git slots are a family, which that
    # list cannot name, so each one the file sets is pinned here; with no
    # GIT_CONFIG_COUNT git reads none of them.
    if runtime_family() == "gemini":
        for key, value in routing_pins("gemini").items():
            env.setdefault(key, value)
        for key in _git_slots(env_file):
            env.setdefault(key, "")

    # list(): spawns run this in executor threads while the async reload
    # endpoint mutates the dict on the event loop — a key ADDED mid-iteration
    # would raise "dictionary changed size during iteration" and fail a spawn.
    for key, value in list(_RUNTIME_OVERRIDES.items()):
        if value is None:
            # A force-unset that swallows a value `.env` supplied is worth one
            # WARNING (names only, #2114) — per key and actively invalidated,
            # so a key removed from `.env` and later re-added warns again.
            suppressed_from_file = key in file_env and not is_protected_key(key)
            if suppressed_from_file:
                if key not in _SPAWN_SUPPRESS_WARNED:
                    logger.warning(
                        "spawn env suppresses %s present in .env (runtime "
                        "override force-unset — if this key previously "
                        "authenticated this agent, its auth source has "
                        "changed)", key,
                    )
                    _SPAWN_SUPPRESS_WARNED.add(key)
            else:
                _SPAWN_SUPPRESS_WARNED.discard(key)
            env.pop(key, None)
        else:
            env[key] = value

    if extra:
        env.update(extra)
    for key in drop:
        env.pop(key, None)
    if managed:
        # trinity-enterprise#1597: last, so no layer above can put another
        # credential on the route the baseline pins to the source.
        for key in MODEL_SOURCE_UNSET_KEYS:
            env.pop(key, None)
        if MODEL_SOURCE_TOKEN_KEY in INITIAL_ENV:
            env[MODEL_SOURCE_TOKEN_KEY] = INITIAL_ENV[MODEL_SOURCE_TOKEN_KEY]
        else:
            env.pop(MODEL_SOURCE_TOKEN_KEY, None)
    if model_source_marked():
        # trinity-enterprise#1350: last, the same way, for OpenCode.
        for key in [name for name in env if is_source_fenced_key(name)]:
            del env[key]
        for key, value in INITIAL_ENV.items():
            if key.startswith(_SOURCE_OWN_PREFIXES):
                env[key] = value
    return env


# ---------------------------------------------------------------------------
# Per-spawn credential override (#3470)
# ---------------------------------------------------------------------------

# Response header the agent sets when a request's `auth_override` was applied
# to the spawn. The backend reads it to tell "ran on the credential I sent"
# from "an older image ignored the field and ran on its baseline" — a 429 body
# carries no metadata, so the header is the only channel that works on the
# failure path too. Mirrored by name in the backend
# (`subscription_auto_switch.AUTH_OVERRIDE_HEADER`).
AUTH_OVERRIDE_HEADER = "X-Trinity-Auth-Override"


_OVERRIDE_IGNORED_WARNED = False


def _warn_override_ignored() -> None:
    """Once per process, names only (trinity-enterprise#1597, D6a)."""
    global _OVERRIDE_IGNORED_WARNED
    if not _OVERRIDE_IGNORED_WARNED:
        logger.warning(
            "per-turn credential override ignored: this agent's model use goes "
            "through a managed model source"
        )
        _OVERRIDE_IGNORED_WARNED = True


def auth_override_env_layers(override) -> tuple:
    """``(extra, drop)`` for `build_execution_env` from a request's
    `auth_override`, or ``({}, ())`` when there is nothing to apply.

    `oauth_token`: set the token, drop every key Claude Code would prefer over
    it (`SUBSCRIPTION_SHADOW_KEYS` — the #2114 class, applied to one spawn).
    `api_key`: set the key, drop the OAuth token so the spawn's auth source is
    unambiguous in `/proc/<pid>/environ` even though the key would win anyway.

    On a managed model source (trinity-enterprise#1597) nothing is applied: the
    route is pinned to the source, so the credential would be sent there.
    """
    kind = getattr(override, "kind", lambda: None)() if override is not None else None
    if kind and model_source_managed():
        _warn_override_ignored()
        return {}, ()
    secret = override.secret() if kind else None
    if kind == "oauth_token" and secret:
        return {"CLAUDE_CODE_OAUTH_TOKEN": secret}, tuple(SUBSCRIPTION_SHADOW_KEYS)
    if kind == "api_key" and secret:
        return {"ANTHROPIC_API_KEY": secret}, ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")
    return {}, ()


# #4156: Claude Code's auto-memory directory (`~/.claude/projects/<project>/
# memory/`) is ONE directory for everyone the agent serves, and its system
# prompt tells the model to save there when "the user explicitly asks you to
# remember something". On a turn that serves someone other than the owner that
# competes with `write_user_memory` and can land a person's note where every
# other user's turn reads it. Claude Code (2.1.281 through 2.1.322; the pin is now 2.1.355) reads this
# variable: truthy (1/true/yes/on) takes the memory system out of the spawn.
AUTO_MEMORY_OFF_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"


def auto_memory_env_layer(disable: bool) -> Dict[str, str]:
    """The `extra` layer for a spawn that must not use the shared auto-memory.

    An `extra` key outranks `.env`, so a falsy value an agent wrote there (which
    Claude Code reads as "forced on") cannot re-enable it for this spawn. A turn
    that keeps auto-memory gets nothing, i.e. today's env, byte for byte."""
    return {AUTO_MEMORY_OFF_ENV: "1"} if disable else {}


def auto_memory_spawn_kwargs(runtime, disable) -> Dict[str, bool]:
    """The runtime keyword for a turn the backend marked `disable_auto_memory`
    (#4156), or ``{}`` — for a turn that keeps it, and for a runtime without
    Claude Code's auto-memory. Every entry point that reaches the runtime
    (`/api/chat`, `/api/task`, the #1083 async path, the pull worker) builds
    its keyword through here, so none of them can drop it on its own."""
    if disable and getattr(runtime, "supports_auto_memory_switch", False):
        return {"disable_auto_memory": True}
    return {}


# ---------------------------------------------------------------------------
# Process-env mirror (for in-process readers, not for spawning)
# ---------------------------------------------------------------------------

def sync_process_env(env_file: Path = ENV_FILE) -> Dict[str, int]:
    """Re-point this process's `os.environ` at the current `.env`.

    Spawned executions no longer depend on this — `build_execution_env` reads
    the file directly. It still runs because platform code inside the agent
    server reads credentials from `os.environ` (the error classifier's
    `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN` probes, `AGENT_RUNTIME`,
    `GOOGLE_API_KEY`) and because the credential sanitizer builds its redaction
    set from it.

    Unlike the loop it replaces, this has a **delete phase**: a key this
    process previously mirrored that the newly-written `.env` no longer
    contains is removed — restored to its container-baseline value when it has
    one, popped when it does not. Only keys we ourselves mirrored are eligible,
    so a baseline-only key is never deleted.
    """
    file_env = {
        k: v for k, v in parse_env_file(env_file).items()
        if not is_protected_key(k)
    }

    stale = sorted(_MIRRORED_KEYS - set(file_env))
    for key in stale:
        baseline = INITIAL_ENV.get(key)
        if baseline is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = baseline
    _MIRRORED_KEYS.difference_update(stale)
    removed = len(stale)

    for key, value in file_env.items():
        os.environ[key] = value
        _MIRRORED_KEYS.add(key)

    if removed:
        # Names only — never values (#1999 is a credential-handling path).
        logger.info(
            "credential sync: %d key(s) present in .env, %d stale key(s) "
            "cleared from the process env", len(file_env), removed,
        )
    return {"applied": len(file_env), "removed": removed}


def env_drift_report(env_file: Path = ENV_FILE) -> list:
    """Per-key drift between `.env` and this process's env — NAMES ONLY.

    The reported bug took hours to root-cause because every inspection route
    (`/proc/<pid>/environ`, `docker exec`) agreed with the file and disagreed
    with reality. This is the missing route: one call that shows where the two
    channels differ. Values are never included — only whether each key is
    present on each side and whether the two agree.
    """
    file_env = parse_env_file(env_file)
    # Force-unset keys are part of the drift story even when absent from
    # `.env` and never mirrored — without them a suppressed key could read
    # all-green here while every spawn omits it, which is exactly the
    # "inspection agrees with the file, disagrees with reality" failure this
    # report exists to end (#2114).
    force_unset = {k for k, v in _RUNTIME_OVERRIDES.items() if v is None}
    report = []
    for key in sorted(set(file_env) | set(_MIRRORED_KEYS) | force_unset):
        in_file = key in file_env
        in_proc = key in os.environ
        report.append({
            "key": key,
            "in_file": in_file,
            "in_process_env": in_proc,
            "equal": bool(in_file and in_proc and file_env[key] == os.environ[key]),
            "suppressed_for_spawn": key in force_unset,
        })
    if _reports_refusals():
        report = _with_refusals(report)
    return report


def _with_refusals(report: list) -> list:
    """trinity-enterprise#1385, OpenCode only: each row's name as
    `display_env_name` shows it, plus `refused_for_spawn` (the next run
    environment leaves the name out, or one already did since this server
    started) and `last_refused_at` (when one last did, else None); then a row
    for each recorded name `.env` no longer holds."""
    recorded = refused_at_spawn()
    out, seen = [], set()
    for row in report:
        key = row["key"]
        shown = display_env_name(key)
        last = recorded.get(shown)
        out.append({
            **row,
            "key": shown,
            "refused_for_spawn": bool(last) or (row["in_file"] and is_protected_key(key)),
            "last_refused_at": last,
        })
        seen.add(shown)
    for shown in sorted(set(recorded) - seen):
        out.append({
            "key": shown,
            "in_file": False,
            "in_process_env": shown in os.environ,
            "equal": False,
            "suppressed_for_spawn": False,
            "refused_for_spawn": True,
            "last_refused_at": recorded[shown],
        })
    return out
