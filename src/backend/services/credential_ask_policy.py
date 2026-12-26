"""Which environment-variable NAME a credential ask may carry
(trinity-enterprise#1066).

An agent that needs a secret asks for it by name — one `credential` ask whose
`context.credential_name` says which `.env` variable the person is filling
through the Workspace secret field. The value itself never travels through an
ask; the name does, so the name is what this leaf validates.

The rule: an ask may name only a variable whose name ends in a secret word,
and never one that the platform, the agent's runtime, or a program the platform
runs for the agent (git, gh, npm, the MCP client, telemetry) reads to choose
the account, identity or endpoint it uses. Every other variable (endpoints,
proxies, loader and interpreter settings included) is the owner's to set.

It is stated by what a name IS, not by what it is not: a program reads its
settings under names of its own choosing, and every program the agent runs
(and each new version of it) adds more, so a list of the settings to refuse
cannot be complete; the names a secret is stored under can. What is left to
reserve is the secret-shaped names those programs read, and
`tests/unit/test_credential_ask_secret_names.py` derives them from the image's
own code, from what the backend writes into an agent's environment, and from
the programs the image pins.

Two callers, two rules. An agent's credential ask is held to
`ask_name_problem`. The edition's assistant panel, whose credential card
carries a variable name the platform's assistant proposes and a value that a
person who manages the agent types, calls the sink's `set_env_value` without
`ask_rule` and is held to `credential_name_problem`, the first three reasons
below over the names the platform writes for every agent and the ones the
agent does not take from its `.env`: the rule that card had before the ask
rule, so it stores every name it stored before. The ask rule starts from it
and is never looser.

Four rules, each a named reason the sink turns into a 422
`invalid_credential_name`:

* `not_a_name` — not the variable-name charset the agent's own `.env` reader
  sets (`credential_charset.is_credential_var_name`: a detector must never be
  narrower than the substitution engine it audits, ent#128);
* `too_long` — over `CREDENTIAL_NAME_MAX` characters;
* `reserved` — a name the agent runtime refuses to take from `.env` at all
  (`execution_env.PROTECTED_KEYS`, its prefix families, the routing and
  per-runtime endpoint names — a line the agent would silently drop) or one
  the PLATFORM writes (its MCP key, backend URL, agent name, the model
  credential and the subscription token — a line a person must never be asked
  to overwrite from a chat), including every name it injects at creation
  (`template_service._PLATFORM_INJECTED_EXACT` / `_PREFIXES`, parity-tested),
  every name in the namespace of a program the image runs for the agent
  (`PROGRAM_NAME_PREFIXES`) and the account names those programs read
  outside it (`PROGRAM_CREDENTIAL_NAMES`); and, when the caller knows the
  agent's runtime, the names that runtime reads as its model credential
  (`RUNTIME_CREDENTIAL_NAMES`) and the namespaces of the services its own
  tools sign in to (`RUNTIME_SERVICE_PREFIXES`), each an ordinary key on every
  other runtime;
* `not_a_credential_name` — the name does not end in a secret word
  (`CREDENTIAL_NAME_SUFFIXES`, any case), and is not one of the OpenCode
  runtime's documented `.env` settings (the one named exception below).

The agent-side set is MIRRORED here, not imported: the agent server ships as
its own image and structurally cannot be imported from the backend (Invariant
#5). `tests/unit/test_ent1066_credential_ask_kind.py` holds the two in parity
by loading the agent module by file path, so a name added to the agent's
protected set without being added here fails CI rather than a person.
"""

from __future__ import annotations

import re
from typing import Optional

from services.credential_charset import is_credential_var_name

#: The longest name a credential ask may carry. `skill_packaging.ENV_KEY_RE`
#: caps its own keys at 64 too; a longer name is a mistake, not a credential.
CREDENTIAL_NAME_MAX = 64

#: Names the PLATFORM writes into every agent's environment (its MCP key,
#: backend URL, agent name, the model credential and the subscription token).
#: Nobody sets one through the sink, the owner's own fill included.
FILL_RESERVED_PLATFORM_NAMES = frozenset({
    "TRINITY_MCP_API_KEY", "TRINITY_BACKEND_URL", "TRINITY_AGENT_NAME",
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
})

#: Names the PLATFORM writes into an agent's environment. A credential ask may
#: never name one: the person would be overwriting the platform's own wiring.
#: `NVM_API_KEY` is the organisation's payment key, written into `.env` when
#: the agent is bound to Nevermined.
PLATFORM_WRITTEN_ENV_NAMES = FILL_RESERVED_PLATFORM_NAMES | {"NVM_API_KEY"}

#: Mirror of `template_service._PLATFORM_INJECTED_EXACT` / `_PREFIXES`: the
#: names Trinity injects into an agent at creation (the git credential, the
#: Gemini key, the repository, and the platform's own families). The platform
#: wires these; an ask does not. Held in parity by test (a leaf does not import
#: the template service).
PLATFORM_INJECTED_ENV_NAMES = frozenset({
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "GITHUB_PAT", "GITHUB_REPO",
})
PLATFORM_INJECTED_ENV_NAME_PREFIXES = ("TRINITY_", "GIT_", "OTEL_", "CLAUDE_CODE_")

#: Mirror of the agent image's `execution_env.PROTECTED_KEYS`.
_AGENT_PROTECTED_KEYS = frozenset({
    "PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "ENV", "IFS",
    "CLAUDE_CODE_SHELL_PREFIX",
    "AGENT_RUNTIME",
    "NODE_OPTIONS", "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE",
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_PAGER",
    "GIT_EDITOR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT",
    "GIT_CONFIG_NOSYSTEM", "GIT_ASKPASS", "GIT_PROXY_COMMAND",
    "GEMINI_CLI_HOME", "GEMINI_CLI_SYSTEM_SETTINGS_PATH", "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
    "CLAUDE_CODE_MANAGED_SETTINGS_PATH", "CLAUDE_CODE_DISABLE_ADMIN_ENV_UNION",
    "GIT_CONFIG_PARAMETERS", "SHELLOPTS", "PS4", "PERL5OPT", "PERL5DB",
})

#: Mirror of the union of the agent image's `execution_env.RUNTIME_OPT_OUT_KEYS`
#: values — reserved on every runtime here, as the endpoint names are below: a
#: credential ask does not know the runtime, and an opt-out is never a secret.
_AGENT_RUNTIME_OPT_OUT_KEYS = frozenset({
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING",
})

#: Mirror of the agent image's `execution_env.ROUTING_KEYS`.
_AGENT_ROUTING_KEYS = frozenset({
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED", "SSL_CERT_FILE",
})

#: Mirror of the union of the agent image's `execution_env.RUNTIME_ENDPOINT_KEYS`
#: values — every runtime's, since a credential ask does not know which
#: runtime the agent runs and an endpoint name is never a credential.
_AGENT_RUNTIME_ENDPOINT_KEYS = frozenset({
    # claude
    "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "ANTHROPIC_AWS_BASE_URL",
    "ANTHROPIC_GOOGLE_CLOUD_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
    "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE",
    "ANTHROPIC_UNIX_SOCKET", "CLAUDE_CODE_API_BASE_URL",
    # codex
    "CODEX_REFRESH_TOKEN_URL_OVERRIDE", "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
    "CODEX_AUTHAPI_BASE_URL", "CODEX_EXEC_SERVER_URL",
    "CODEX_EXEC_SERVER_NOISE_REGISTRY_URL", "CODEX_CA_CERTIFICATE",
    # gemini
    "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL", "CODE_ASSIST_ENDPOINT",
    # opencode (ANTHROPIC_BASE_URL is listed above)
    "OPENAI_BASE_URL", "OPENCODE_MODELS_URL", "OPENCODE_MODELS_PATH", "SSL_CERT_DIR",
    "NEON_AI_GATEWAY_BASE_URL", "DATABRICKS_HOST",
})

#: Mirror of the union of the agent image's `execution_env.RUNTIME_PROTECTED_KEYS`
#: values, reserved on every runtime for the same reason.
_AGENT_RUNTIME_PROTECTED_KEYS = frozenset({
    # opencode
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "AGENT_RUNTIME_MODEL",
})

#: Every name the agent does not take from its `.env` (the mirrors above).
_AGENT_REFUSED_ENV_NAMES = frozenset(
    _AGENT_PROTECTED_KEYS | _AGENT_ROUTING_KEYS
    | _AGENT_RUNTIME_ENDPOINT_KEYS | _AGENT_RUNTIME_OPT_OUT_KEYS
    | _AGENT_RUNTIME_PROTECTED_KEYS
)

#: Every name nobody sets through the sink, the owner's own fill included: a
#: line the agent would drop, or the platform's own wiring.
FILL_RESERVED_ENV_NAMES = FILL_RESERVED_PLATFORM_NAMES | _AGENT_REFUSED_ENV_NAMES

#: Every name a credential ask may not carry.
RESERVED_ENV_NAMES = frozenset(
    PLATFORM_WRITTEN_ENV_NAMES | PLATFORM_INJECTED_ENV_NAMES | _AGENT_REFUSED_ENV_NAMES
)

#: Mirror of the agent image's `execution_env.PROTECTED_KEY_PREFIXES` — an
#: unbounded family, matched by prefix.
RESERVED_ENV_NAME_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

#: Mirror of the agent image's `execution_env.RUNTIME_PROTECTED_KEY_PREFIXES`
#: values: families reserved except for the names below, which are the
#: OpenCode settings an agent's `.env` may carry that are not a secret. A
#: provider's key is the credential the runtime calls its model with, so it is
#: reserved with the rest of the family (the owner still sets it in `.env`, as
#: the image allows); its endpoint and driver (`_BASE_URL`, `_NPM`) are
#: reserved here on every runtime, since an endpoint name is never a credential.
RESERVED_ENV_NAME_RUNTIME_PREFIXES = ("OPENCODE_", "BUN_")
_RUNTIME_PREFIX_ASKABLE_NAMES = frozenset({
    "OPENCODE_OLLAMA_MODELS", "OPENCODE_STALL_TIMEOUT_SEC", "OPENCODE_STALL_RETRIES",
})
_RUNTIME_PREFIX_ASKABLE_PATTERNS = (
    re.compile(r"OPENCODE_PROVIDER_[A-Za-z0-9][A-Za-z0-9._-]*_(?:MODELS|IMAGES|CONTEXT)"),
)
#: The owner's own fill also sets a provider's key in that family, as it did
#: before the ask rule reserved it (the image takes it from `.env`).
_RUNTIME_PREFIX_FILLABLE_PATTERNS = (
    re.compile(r"OPENCODE_PROVIDER_[A-Za-z0-9][A-Za-z0-9._-]*_(?:API_KEY|MODELS|IMAGES|CONTEXT)"),
)

#: The namespaces of the programs the agent image runs for the agent: the
#: runtimes' CLIs and their vendors' clients (Claude Code and the Anthropic
#: SDKs, Codex, Gemini CLI; OpenCode's families are the runtime prefixes
#: above) and npm (every `npm_config_*` name is an npm setting, in either
#: case). A program reads its settings, credentials and endpoints included,
#: under its own prefix, and a new version adds names there, so the whole
#: namespace is reserved, matched without regard to case.
PROGRAM_NAME_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "CODEX_", "GEMINI_", "NPM_CONFIG_")

#: Names outside those namespaces that the same programs read to choose the
#: account or identity they act as: gh's token names (the platform exports
#: its git credential under the first two, and the gh broker steps aside when
#: one is set), and the client secrets and session tokens Claude Code reads
#: for its MCP client and its own connections (including the token it builds
#: a git credential helper from).
PROGRAM_CREDENTIAL_NAMES = frozenset({
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
    "MCP_CLIENT_SECRET", "MCP_XAA_IDP_CLIENT_SECRET",
    "AGENT_PROXY_AUTH_TOKEN", "ENVIRONMENT_SERVICE_KEY", "CLOUDSDK_AUTH_ACCESS_TOKEN",
    "SHR_GIT_PROXY_TOKEN",
})

#: Per runtime family, the names that runtime reads as its model credential
#: and that are an ordinary third-party key on every other runtime: reserved
#: on that runtime only. The sink reads the runtime from the agent's container
#: (`credential_sink`); a caller that cannot know it passes nothing, and
#: `ANY_RUNTIME` (the runtime could not be read) reserves every runtime's.
RUNTIME_CREDENTIAL_NAMES = {
    "codex": frozenset({"OPENAI_API_KEY"}),
    "gemini": frozenset({"GOOGLE_API_KEY", "GOOGLE_CLOUD_ACCESS_TOKEN"}),
    "opencode": frozenset({"OPENAI_API_KEY", "OPENROUTER_API_KEY"}),
}
ANY_RUNTIME = "*"

#: Per runtime family, the namespaces of the services that runtime's own
#: built-in tools call: the tool chooses the account it calls with from names
#: there (OpenCode's web search reads `EXA_API_KEY` and `PARALLEL_API_KEY`),
#: and a new version may read more of them, so the whole namespace is reserved
#: on that runtime, in any case, like `PROGRAM_NAME_PREFIXES`. On every other
#: runtime these are ordinary third-party keys. A model provider's key is not
#: here: which providers an OpenCode turn may load is a separate decision.
RUNTIME_SERVICE_PREFIXES = {
    "opencode": ("EXA_", "PARALLEL_"),
}

#: Mirror of the agent image's `execution_env.runtime_family`, over the value
#: of the container's `trinity.agent-runtime` label (the same value the image
#: reads as `AGENT_RUNTIME`). Held in parity by test.
_RUNTIME_FAMILIES = {
    "claude-code": "claude", "claude": "claude", "codex": "codex",
    "gemini-cli": "gemini", "gemini": "gemini", "opencode": "opencode",
}

#: The endings a secret's name carries, matched on the upper-cased name. A
#: program names a setting for what it configures (`_OPTIONS`, `_PATH`,
#: `_COMMAND`, `_DIR`, `_FILE`, `_URL`, `_CONFIG`…) and a credential for what
#: it is. Connection strings (`DATABASE_URL`, `*_DSN`) are deliberately not
#: here: a URL-shaped name is also how a program is told where to connect.
CREDENTIAL_NAME_SUFFIXES = (
    "_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASSPHRASE", "_PAT", "_CREDENTIAL",
)


def _reserved_by_runtime_prefix(name: str) -> bool:
    if not name.startswith(RESERVED_ENV_NAME_RUNTIME_PREFIXES):
        return False
    return not _is_opencode_setting(name)


def _fill_reserved_by_runtime_prefix(name: str) -> bool:
    if not name.startswith(RESERVED_ENV_NAME_RUNTIME_PREFIXES):
        return False
    return not (name in _RUNTIME_PREFIX_ASKABLE_NAMES
                or any(p.fullmatch(name) for p in _RUNTIME_PREFIX_FILLABLE_PATTERNS))


def _is_opencode_setting(name: str) -> bool:
    """The named exception to the secret-name rule: the OpenCode settings the
    platform documents for an agent's `.env` (its model lists, image and
    context switches and stall watchdog), which trinity-enterprise#1385 kept
    askable. Each is a list of model ids, a number or a yes/no; none chooses an
    endpoint, a driver or a program (those `OPENCODE_*` names are reserved
    above). A value typed into one changes the models the agent's OpenCode
    providers list, their image and context settings, and how patiently a
    turn waits. This rule does not check that the provider id is one the
    agent already declares."""
    return name in _RUNTIME_PREFIX_ASKABLE_NAMES or any(
        p.fullmatch(name) for p in _RUNTIME_PREFIX_ASKABLE_PATTERNS)


def runtime_family(runtime: Optional[str]) -> Optional[str]:
    """``"claude"``, ``"codex"``, ``"gemini"``, ``"opencode"`` or None (not a
    runtime the image knows) for a runtime label; unset means Claude."""
    return _RUNTIME_FAMILIES.get((runtime or "claude-code").lower())


def _reserved_by_program(upper: str, runtime: Optional[str]) -> bool:
    if upper.startswith(PROGRAM_NAME_PREFIXES) or upper in PROGRAM_CREDENTIAL_NAMES:
        return True
    if runtime is None:
        return False
    family = None if runtime == ANY_RUNTIME else runtime_family(runtime)
    families = (set(RUNTIME_CREDENTIAL_NAMES) | set(RUNTIME_SERVICE_PREFIXES)
                if family is None else (family,))
    return any(upper in RUNTIME_CREDENTIAL_NAMES.get(f, ())
               or upper.startswith(RUNTIME_SERVICE_PREFIXES.get(f, ())) for f in families)


def credential_name_problem(name: object) -> Optional[str]:
    """Why nobody may set ``name`` in an agent's `.env` through the sink — one
    of ``not_a_name`` / ``too_long`` / ``reserved`` — or None. The rule of the
    owner's own fill (the assistant panel's credential card: the platform's
    assistant proposes the name, a person who manages the agent types the
    value): a name the platform writes for every agent, or one the agent
    does not take from its `.env`. A credential ask is held to
    `ask_name_problem`, which starts here."""
    if not is_credential_var_name(name):
        return "not_a_name"
    assert isinstance(name, str)
    if len(name) > CREDENTIAL_NAME_MAX:
        return "too_long"
    if (
        name in FILL_RESERVED_ENV_NAMES
        or name.startswith(RESERVED_ENV_NAME_PREFIXES)
        or _fill_reserved_by_runtime_prefix(name)
    ):
        return "reserved"
    return None


def ask_name_problem(name: object, *, runtime: Optional[str] = None) -> Optional[str]:
    """Why ``name`` may not be the variable a credential ask fills — one of
    ``not_a_name`` / ``too_long`` / ``reserved`` / ``not_a_credential_name`` —
    or None when it may. Never looser than `credential_name_problem`. Reserved
    is checked before shape, so a reserved name is named as reserved even when
    it ends in a secret word. ``runtime`` is the agent's runtime label when the
    caller knows it (`ANY_RUNTIME` when it could not be read); it adds that
    runtime's own model credential names."""
    problem = credential_name_problem(name)
    if problem is not None:
        return problem
    assert isinstance(name, str)
    if (
        name in RESERVED_ENV_NAMES
        or name.startswith(RESERVED_ENV_NAME_PREFIXES)
        or name.startswith(PLATFORM_INJECTED_ENV_NAME_PREFIXES)
        or _reserved_by_runtime_prefix(name)
        or _reserved_by_program(name.upper(), runtime)
    ):
        return "reserved"
    if not (name.upper().endswith(CREDENTIAL_NAME_SUFFIXES) or _is_opencode_setting(name)):
        return "not_a_credential_name"
    return None


def refusal_message(reason: Optional[str]) -> str:
    """The words for a refused name, for the agent that raised the ask and for
    the person who answers it. Never echoes the name or a value."""
    if reason == "too_long":
        return f"The variable name is longer than {CREDENTIAL_NAME_MAX} characters."
    if reason == "reserved":
        # Either is true of every reserved name: a runtime's model key or a
        # tool's sign-in is the owner's, the rest the platform writes for the
        # agent. Neither can be set from an ask.
        return ("The agent's owner sets this variable, in the agent's Settings › "
                "Credentials, or the platform sets it for the agent; a credential ask "
                "cannot set it.")
    if reason == "not_a_credential_name":
        endings = ", ".join(CREDENTIAL_NAME_SUFFIXES[:-1]) + " or " + CREDENTIAL_NAME_SUFFIXES[-1]
        return ("A credential ask fills a secret, so the variable name must end in "
                f"{endings}. A variable that is not a secret is set by the agent's "
                "owner directly, in the agent's Settings › Credentials.")
    return ("The variable name must be letters, digits and '_', not starting with a "
            "digit.")


def fill_refusal_message(reason: Optional[str]) -> str:
    """The words for a name `credential_name_problem` refuses: what a variable
    name must be, or why nobody sets this one. Never echoes the name."""
    if reason == "too_long":
        return f"A variable name is at most {CREDENTIAL_NAME_MAX} characters."
    if reason == "reserved":
        return ("The platform sets this variable for the agent, or the agent does not read it "
                "from its .env.")
    return ("A variable name is letters, digits and '_', not starting with a digit.")


def key_env_refusal_message(reason: Optional[str]) -> str:
    """The words for a destination's `key_env` that `ask_name_problem`
    refuses: the variable in the asking agent's own environment that holds its
    key to the other Trinity. Never echoes the name."""
    head = ("destination.key_env must name the variable in YOUR environment that holds your "
            "key to that Trinity")
    if reason == "not_a_credential_name":
        endings = ", ".join(CREDENTIAL_NAME_SUFFIXES[:-1]) + " or " + CREDENTIAL_NAME_SUFFIXES[-1]
        return f"{head}, and a key's variable name ends in {endings}."
    if reason == "reserved":
        return (f"{head}. This one is a variable the platform sets for you, or one the platform "
                "or a program it runs for you reads for its own account, so it cannot carry your "
                "key.")
    if reason == "too_long":
        return f"{head}: a variable name of at most {CREDENTIAL_NAME_MAX} characters."
    return (f"{head}: letters, digits and '_', not starting with a digit, at most "
            f"{CREDENTIAL_NAME_MAX} characters.")


def credential_name_of(context: object) -> Optional[str]:
    """The name a stored credential row carries, or None when the row carries
    none that passes the ask rule. Read at answer time as well as at raise
    time: a row can arrive through the file channel, which validates nothing."""
    if not isinstance(context, dict):
        return None
    name = context.get("credential_name")
    return name if ask_name_problem(name) is None else None
