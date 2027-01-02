"""A credential ask may name only a secret.

A credential ask (trinity-enterprise#1066) fills ONE variable of the agent's
`.env` from the Workspace secret field. The name is what the agent chose; the
person types the value. So the name has to be one that carries a secret to
code that reads it by name, and never one that a program reads as a setting.

What is pinned here:

* the name ends in a secret word (`_API_KEY`, `_KEY`, `_TOKEN`, `_SECRET`,
  `_PASSWORD`, `_PASSPHRASE`, `_PAT`, `_CREDENTIAL`, any case); any other name
  is refused with the reason `not_a_credential_name`, and the refusal says the
  owner sets such a variable directly;
* the OpenCode runtime's documented `.env` settings that are not a secret stay
  askable by name: one named exception, not a widening of the rule;
* a name a program in the image reads to choose its account, identity or
  endpoint is reserved: every name in such a program's own namespace, the
  account names it reads outside it, and a runtime's own model credential on
  that runtime; each source of such names has a test that fails when it grows
  a name the policy does not reserve, and an ordinary third-party secret stays
  askable on every runtime;
* names the platform injects into every agent (`GITHUB_PAT`, `GEMINI_API_KEY`,
  the `TRINITY_` / `GIT_` / `OTEL_` / `CLAUDE_CODE_` families) are reserved,
  held in parity with `template_service`'s own list;
* a reserved name is named as `reserved` even when it ends in a secret word;
* the agent image refuses five more program-setting names from `.env`
  (`GIT_CONFIG_PARAMETERS`, `SHELLOPTS`, `PS4`, `PERL5OPT`, `PERL5DB`): a
  file line carrying one never reaches a spawned process or the agent server's
  own environment.

Every value in this file is inert.
"""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = str(_REPO / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

_EXECUTION_ENV = _REPO / "docker" / "base-image" / "agent_server" / "services" / "execution_env.py"

pytestmark = pytest.mark.unit


def _policy():
    from services import credential_ask_policy
    return credential_ask_policy


# ---------------------------------------------------------------------------
# 1. The name of a secret is accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "VAULT_SERVICE_TOKEN", "OP_SERVICE_ACCOUNT_TOKEN", "STRIPE_SECRET_KEY", "STRIPE_KEY",
    "API_KEY", "OPENAI_API_KEY", "DB_PASSWORD", "SIGNING_PASSPHRASE", "GITLAB_PAT",
    "MAILBOX_READ_CREDENTIAL", "CLIENT_SECRET", "my_token", "Service_Api_Key",
])
def test_the_name_of_a_secret_is_accepted(name):
    assert _policy().ask_name_problem(name) is None


# ---------------------------------------------------------------------------
# 2. Any other name is refused, by its own reason
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "EDITOR", "VISUAL", "BROWSER", "TMPDIR", "KUBECONFIG", "JAVA_TOOL_OPTIONS",
    "RUBYOPT", "LESSOPEN", "PIP_INDEX_URL", "UV_INDEX_URL", "REQUESTS_CA_BUNDLE",
    "PYTHONWARNINGS", "SSH_AUTH_SOCK", "AWS_CONFIG_FILE",
    "GOOGLE_APPLICATION_CREDENTIALS", "DATABASE_URL", "SENTRY_DSN",
    "TOKEN", "KEY_FILE", "TOKEN_PATH", "MY_SETTING",
])
def test_a_name_that_is_not_a_secret_is_refused(name):
    assert _policy().ask_name_problem(name) == "not_a_credential_name"


def test_the_refusal_says_who_sets_such_a_variable_and_which_names_an_ask_takes():
    policy = _policy()
    message = policy.refusal_message("not_a_credential_name")
    for ending in policy.CREDENTIAL_NAME_SUFFIXES:
        assert ending in message, ending
    assert "owner" in message and "Settings" in message and "Credentials" in message


def test_the_reserved_refusal_says_who_sets_the_variable_and_where():
    """A reserved name is one the agent's owner sets (a runtime's model key, a
    tool's sign-in) or one the platform sets for the agent; the words name
    both, and the place the owner does it, so the person told is not left with
    nowhere to go."""
    message = _policy().refusal_message("reserved")
    assert "owner" in message and "Settings › Credentials" in message
    assert "platform" in message
    assert "itself" not in message


@pytest.mark.parametrize("reason", ["not_a_name", "too_long", "reserved", "not_a_credential_name"])
def test_every_reason_has_words_a_person_can_act_on(reason):
    message = _policy().refusal_message(reason)
    assert message and message.endswith(".")


@pytest.mark.parametrize("name", [
    "OPENCODE_OLLAMA_MODELS", "OPENCODE_STALL_TIMEOUT_SEC", "OPENCODE_STALL_RETRIES",
    "OPENCODE_PROVIDER_LMSTUDIO_MODELS", "OPENCODE_PROVIDER_LMSTUDIO_IMAGES",
    "OPENCODE_PROVIDER_LMSTUDIO_CONTEXT",
])
def test_the_opencode_settings_stay_askable_by_name(name):
    assert _policy().ask_name_problem(name) is None


@pytest.mark.parametrize("name", [
    # the exception is OpenCode's own names, not their endings on any name
    "MY_TOOL_MODELS", "STALL_RETRIES", "SERVICE_CONTEXT", "PROVIDER_IMAGES",
])
def test_the_opencode_exception_names_no_other_variable(name):
    assert _policy().ask_name_problem(name) == "not_a_credential_name"


# ---------------------------------------------------------------------------
# 3. Names the platform injects are reserved
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "GITHUB_PAT", "GEMINI_API_KEY", "GITHUB_REPO",
    "TRINITY_ANY_TOKEN", "GIT_ANY_TOKEN", "OTEL_ANY_TOKEN", "CLAUDE_CODE_ANY_TOKEN",
    "GIT_CONFIG_PARAMETERS",
])
def test_a_name_the_platform_injects_is_reserved(name):
    assert _policy().ask_name_problem(name) == "reserved"


def test_the_platform_injected_names_match_the_template_service_list():
    from services import template_service
    policy = _policy()
    assert set(policy.PLATFORM_INJECTED_ENV_NAMES) == set(template_service._PLATFORM_INJECTED_EXACT)
    assert set(policy.PLATFORM_INJECTED_ENV_NAME_PREFIXES) == set(
        template_service._PLATFORM_INJECTED_PREFIXES)


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "TRINITY_MCP_API_KEY", "GIT_CONFIG_KEY_0"])
def test_a_reserved_name_is_reserved_even_when_it_ends_in_a_secret_word(name):
    assert _policy().ask_name_problem(name) == "reserved"


# ---------------------------------------------------------------------------
# 4. The agent image refuses the same program settings from `.env`
# ---------------------------------------------------------------------------

_IMAGE_REFUSED = ("GIT_CONFIG_PARAMETERS", "SHELLOPTS", "PS4", "PERL5OPT", "PERL5DB")


@pytest.fixture
def agent_env(monkeypatch):
    """A fresh copy of the agent image's module, with an empty baseline, and
    the process environment's contents restored afterwards."""
    saved = dict(os.environ)
    spec = importlib.util.spec_from_file_location(
        f"_execution_env_ask_names_{len(sys.modules)}", _EXECUTION_ENV)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = {}
    for key in _IMAGE_REFUSED:
        os.environ.pop(key, None)
    yield mod
    os.environ.clear()
    os.environ.update(saved)


@pytest.mark.parametrize("name", _IMAGE_REFUSED)
def test_the_agent_image_refuses_the_name_from_env(agent_env, name):
    assert agent_env.is_protected_key(name)


def test_a_line_setting_one_reaches_no_spawn_and_not_the_server(agent_env, tmp_path):
    env_file = tmp_path / ".env"
    lines = [f'{name}="inert-value"' for name in _IMAGE_REFUSED]
    env_file.write_text("\n".join(lines + ['SERVICE_TOKEN="inert-token-value"']) + "\n")

    spawn = agent_env.build_execution_env(env_file=env_file)
    agent_env.sync_process_env(env_file=env_file)

    assert spawn.get("SERVICE_TOKEN") == "inert-token-value"
    for name in _IMAGE_REFUSED:
        assert name not in spawn, name
        assert name not in os.environ, name
    assert agent_env.refused_env_names(env_file) == sorted(_IMAGE_REFUSED)


@pytest.mark.parametrize("name", _IMAGE_REFUSED)
def test_the_backend_reserves_what_the_image_refuses(name):
    assert _policy().ask_name_problem(name) == "reserved"


# ---------------------------------------------------------------------------
# 5. Names the agent's own programs read for their account are reserved
# ---------------------------------------------------------------------------
#
# The rule: a credential ask never names a variable that the platform, the
# agent's runtime, or a program the platform runs for the agent (git, gh, npm,
# the MCP client, telemetry) reads to choose the account, identity or endpoint
# it uses. A name that is not a secret's (an endpoint, a proxy, a loader or
# interpreter setting) is already refused by shape (section 2), so what is left
# to reserve is the secret-shaped names those programs read. They come from
# three sources, and each source has a test below that fails when it grows a
# name the policy does not reserve: the image's own code (scanned), what the
# backend writes into an agent's container environment (scanned), and the
# programs the image installs, at the versions it pins (an inventory tied to
# those pins).

_RUNTIMES = ("claude-code", "codex", "gemini-cli", "opencode")

_SECRET_SHAPED = re.compile(
    r"\b[A-Z][A-Z0-9_]*(?:_API_KEY|_KEY|_TOKEN|_SECRET|_PASSWORD|_PASSPHRASE|_PAT|_CREDENTIAL)\b")


def _problem(name, runtime=None):
    return _policy().ask_name_problem(name, runtime=runtime)


@pytest.mark.parametrize("name", [
    "ANTHROPIC_EXAMPLE_TOKEN", "CLAUDE_EXAMPLE_TOKEN", "CODEX_EXAMPLE_KEY",
    "GEMINI_EXAMPLE_API_KEY", "NPM_CONFIG_EXAMPLE_KEY",
    "npm_config_example_key", "TRINITY_EXAMPLE_TOKEN", "GIT_EXAMPLE_TOKEN",
    "OTEL_EXAMPLE_TOKEN", "OPENCODE_EXAMPLE_API_KEY", "BUN_EXAMPLE_TOKEN",
    "anthropic_example_token", "claude_example_token",
])
@pytest.mark.parametrize("runtime", (None,) + _RUNTIMES)
def test_every_name_in_a_program_s_own_namespace_is_reserved(name, runtime):
    """A program reads its settings, credentials included, under its own
    prefix, and a new version adds names there: the whole namespace is the
    program's, in any case."""
    assert _problem(name, runtime) == "reserved"


#: The versions the inventory below was read from. A change of any pin in the
#: image fails `test_the_inventory_is_read_from_the_versions_the_image_pins`
#: until the inventory is read again from the new version.
_INVENTORY_VERSIONS = {
    "claude-code": "2.1.355", "gemini-cli": "0.62.0", "codex": "0.147.0", "opencode": "1.18.32",
}

#: Secret-shaped names the programs the image installs read to choose their
#: account, identity or endpoint, with the runtime they are reserved on (None:
#: every runtime). Read from each program's documentation and its package at
#: the pinned version (Claude Code: its documentation and a 2.1.351 build);
#: names a program reads only under a mode switch the owner sets are listed
#: where the switch itself is not askable.
_PROGRAM_CREDENTIAL_NAMES = [
    # gh: its token names, which also decide the account of the GitHub API calls
    ("GH_TOKEN", None), ("GITHUB_TOKEN", None),
    ("GH_ENTERPRISE_TOKEN", None), ("GITHUB_ENTERPRISE_TOKEN", None),
    # Claude Code: its MCP client's secrets and its own connection tokens
    ("MCP_CLIENT_SECRET", None), ("MCP_XAA_IDP_CLIENT_SECRET", None),
    ("AGENT_PROXY_AUTH_TOKEN", None), ("ENVIRONMENT_SERVICE_KEY", None),
    ("CLOUDSDK_AUTH_ACCESS_TOKEN", None),
    # Codex and OpenCode read the OpenAI key as the model credential
    ("OPENAI_API_KEY", "codex"), ("OPENAI_API_KEY", "opencode"),
    # OpenCode: the OpenRouter provider's key
    ("OPENROUTER_API_KEY", "opencode"),
    # Gemini CLI: the Google key is a model credential beside GEMINI_API_KEY
    ("GOOGLE_API_KEY", "gemini-cli"), ("GOOGLE_CLOUD_ACCESS_TOKEN", "gemini-cli"),
    # inside a namespace, named for the reader
    ("ANTHROPIC_AUTH_TOKEN", None), ("ANTHROPIC_FOUNDRY_API_KEY", None),
    ("ANTHROPIC_IDENTITY_TOKEN", None), ("CLAUDE_TRUSTED_DEVICE_TOKEN", None),
    ("CODEX_API_KEY", None), ("CODEX_ACCESS_TOKEN", None), ("GEMINI_CLI_IDE_AUTH_TOKEN", None),
    ("OPENCODE_API_KEY", None), ("npm_config__password", None),
    ("OPENCODE_PROVIDER_LMSTUDIO_API_KEY", None), ("OPENCODE_PROVIDER_OPENROUTER_API_KEY", None),
    # Claude Code: the token it builds a git credential helper from
    ("SHR_GIT_PROXY_TOKEN", None),
    # OpenCode: the accounts of the services its web search tool calls
    # (packages/opencode/src/tool/websearch.ts, mcp-websearch.ts at v1.18.32)
    ("EXA_API_KEY", "opencode"), ("PARALLEL_API_KEY", "opencode"),
]

#: The services a runtime's own tools call, by the namespace their account
#: names live in, with the source that reads them at the pinned version.
_RUNTIME_TOOL_SERVICES = {
    "opencode": {
        "EXA_": "packages/opencode/src/tool/mcp-websearch.ts (EXA_API_KEY)",
        "PARALLEL_": "packages/opencode/src/tool/websearch.ts (PARALLEL_API_KEY)",
    },
}


@pytest.mark.parametrize("name", [
    "EXA_API_KEY", "PARALLEL_API_KEY", "exa_api_key", "EXA_EXAMPLE_TOKEN", "PARALLEL_EXAMPLE_SECRET",
])
def test_a_service_a_runtime_s_own_tool_signs_in_to_is_that_runtime_s(name):
    """A runtime's built-in tool chooses the account it calls its service with
    from that service's names, and a new version reads more of them there: the
    service's whole namespace is reserved on that runtime, and stays an
    ordinary third-party key on every other."""
    assert _problem(name, "opencode") == "reserved"
    assert _problem(name, _policy().ANY_RUNTIME) == "reserved"
    for other in (None, "claude-code", "codex", "gemini-cli"):
        assert _problem(name, other) is None, other


def test_a_runtime_that_cannot_be_told_reserves_every_runtime_s_tool_services(monkeypatch):
    """Where the runtime is unknown, every runtime's services are reserved,
    including a runtime that has services and no model key of its own."""
    policy = _policy()
    monkeypatch.setitem(policy.RUNTIME_SERVICE_PREFIXES, "claude", ("ACME_SEARCH_",))
    assert _problem("ACME_SEARCH_API_KEY", policy.ANY_RUNTIME) == "reserved"
    assert _problem("ACME_SEARCH_API_KEY", "claude-code") == "reserved"
    assert _problem("ACME_SEARCH_API_KEY", "codex") is None


def test_the_tool_services_are_the_policy_s():
    assert {family: set(prefixes) for family, prefixes in
            _policy().RUNTIME_SERVICE_PREFIXES.items()} == {
        family: set(services) for family, services in _RUNTIME_TOOL_SERVICES.items()}


#: Every secret-shaped name the OpenCode source reads at the pinned version
#: (`process.env` and its provider plugins under packages/opencode/src and
#: packages/core/src), with what the policy does about it. Read again when the
#: pin moves (`test_the_inventory_is_read_from_the_versions_the_image_pins`).
_OPENCODE_SOURCE_NAMES = {
    # reserved on OpenCode agents
    "EXA_API_KEY": "reserved", "PARALLEL_API_KEY": "reserved",
    "OPENCODE_API_KEY": "reserved", "OPENCODE_SERVER_PASSWORD": "reserved",
    "OPENCODE_CONSOLE_TOKEN": "reserved", "GITHUB_TOKEN": "reserved",
    # a model provider's account: the open catalog decision
    "AICORE_SERVICE_KEY": "catalog", "SNOWFLAKE_CORTEX_TOKEN": "catalog",
    "SNOWFLAKE_CORTEX_PAT": "catalog", "GITLAB_TOKEN": "catalog",
    "CLOUDFLARE_API_TOKEN": "catalog", "CLOUDFLARE_API_KEY": "catalog",
    "CF_AIG_TOKEN": "catalog", "MODAL_PROXY_TOKEN": "catalog",
    # read only by `opencode github`, which the platform never runs
    "USE_GITHUB_TOKEN": "not-run",
}


@pytest.mark.parametrize("name", sorted(n for n, v in _OPENCODE_SOURCE_NAMES.items() if v == "reserved"))
def test_what_opencode_reads_for_its_own_accounts_is_reserved_there(name):
    assert _problem(name, "opencode") == "reserved"


@pytest.mark.parametrize("name,runtime", _PROGRAM_CREDENTIAL_NAMES)
def test_a_name_a_program_in_the_image_reads_for_its_account_is_reserved(name, runtime):
    assert _problem(name, runtime) == "reserved"
    # where the runtime is not known, every runtime's names are reserved
    assert _problem(name, _policy().ANY_RUNTIME) == "reserved"


def test_the_inventory_is_read_from_the_versions_the_image_pins():
    dockerfile = (_REPO / "docker" / "base-image" / "Dockerfile").read_text()
    pins = {
        "claude-code": re.search(r"ARG CLAUDE_CODE_VERSION=(\S+)", dockerfile).group(1),
        "gemini-cli": re.search(r"@google/gemini-cli@(\S+)", dockerfile).group(1),
        "codex": re.search(r"@openai/codex@(\S+)", dockerfile).group(1),
        "opencode": re.search(r"ARG OPENCODE_VERSION=(\S+)", dockerfile).group(1),
    }
    assert pins == _INVENTORY_VERSIONS


@pytest.mark.parametrize("name,runtime,other", [
    ("OPENAI_API_KEY", "codex", "claude-code"),
    ("OPENAI_API_KEY", "opencode", "gemini-cli"),
    ("OPENROUTER_API_KEY", "opencode", "claude-code"),
    ("GOOGLE_API_KEY", "gemini-cli", "claude-code"),
    ("GOOGLE_API_KEY", "gemini-cli", "codex"),
])
def test_a_runtime_s_model_credential_is_an_ordinary_secret_on_another_runtime(name, runtime, other):
    """These names are the model credential of one runtime and an ordinary
    third-party key everywhere else."""
    assert _problem(name, runtime) == "reserved"
    assert _problem(name, other) is None


@pytest.mark.parametrize("name", [
    "STRIPE_SECRET_KEY", "NOTION_API_KEY", "SLACK_BOT_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN",
    "HF_TOKEN", "NPM_TOKEN", "AWS_SECRET_ACCESS_KEY", "LINEAR_API_KEY", "VAULT_SERVICE_TOKEN",
    "OP_SERVICE_ACCOUNT_TOKEN", "ELEVENLABS_API_KEY", "DB_PASSWORD", "GH_PAT",
    "GOOGLE_MAPS_API_KEY", "GROQ_API_KEY",
])
@pytest.mark.parametrize("runtime", (None, "*") + _RUNTIMES)
def test_an_ordinary_third_party_secret_stays_askable_on_every_runtime(name, runtime):
    assert _problem(name, runtime) is None


@pytest.mark.parametrize("label", [
    "claude-code", "claude", "codex", "gemini-cli", "gemini", "opencode", "Codex", "",
])
def test_the_runtime_a_label_names_is_the_one_the_image_runs(label, monkeypatch):
    """The backend reads the runtime from the container's label; the image
    decides it from the same value. The two agree on every known spelling."""
    spec = importlib.util.spec_from_file_location(
        f"_execution_env_ask_runtime_{len(sys.modules)}", _EXECUTION_ENV)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = {"AGENT_RUNTIME": label}
    assert _policy().runtime_family(label) == mod.runtime_family()


# --- the image's own code -------------------------------------------------

_IMAGE = _REPO / "docker" / "base-image"

#: Secret-shaped names the image's code mentions that no program in the agent
#: reads for its own account, each with what it is. A new name in the image is
#: either reserved by the policy or added here with its reason.
_IMAGE_NAMES_THAT_ARE_NOT_ITS_OWN_CREDENTIAL = {
    "API_KEY": "a field of the OpenCode provider grammar, read as OPENCODE_PROVIDER_<ID>_API_KEY",
    "ENV_OPENROUTER_API_KEY": "a Python constant whose value is the name OPENROUTER_API_KEY",
    "ENV_SOURCE_API_KEY": "a Python constant whose value is the reserved name TRINITY_MODEL_SOURCE_API_KEY",
    "MODEL_SOURCE_TOKEN_KEY": "a Python constant whose value is the name ANTHROPIC_AUTH_TOKEN",
    "CONFIG_KEY": "a Python constant naming a JSON key",
    "RUN_KEY": "a Python constant naming the `runs` key of template.yaml",
    "CC_KEY": "a shell variable of the image build",
    "SECRET_KEY": "a backend secret; never in an agent, named only so an MCP config cannot use it",
    "INTERNAL_API_SECRET": "a backend secret; never in an agent, named only so an MCP config cannot use it",
    "CREDENTIAL_ENCRYPTION_KEY": "a backend secret; never in an agent, named only so an MCP config cannot use it",
    "ADMIN_PASSWORD": "a backend secret; never in an agent, named only so an MCP config cannot use it",
    "AGENT_AUTH_SECRET": "the backend's master secret, named in a docstring; never in an agent",
    "PRIVATE_KEY": "part of a redaction pattern",
    "API_SECRET": "part of a redaction pattern",
    "AUTH_SECRET": "an example in a redaction docstring",
    "API_TOKEN": "an example in an MCP config docstring",
}


def _image_names():
    names = set()
    for path in _IMAGE.rglob("*"):
        if not path.is_file() or "node_modules" in path.parts or "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue  # a binary file
        names.update(_SECRET_SHAPED.findall(text))
    return names


def test_every_secret_name_the_image_reads_is_reserved_or_named_as_not_its_own():
    policy = _policy()
    names = _image_names()
    open_names = sorted(
        n for n in names
        if n not in _IMAGE_NAMES_THAT_ARE_NOT_ITS_OWN_CREDENTIAL
        and policy.ask_name_problem(n, runtime=policy.ANY_RUNTIME) is None)
    assert open_names == []
    # and the list above names nothing the image no longer mentions
    assert set(_IMAGE_NAMES_THAT_ARE_NOT_ITS_OWN_CREDENTIAL) <= names


# --- what the backend writes into an agent's environment ------------------

_BACKEND = _REPO / "src" / "backend"

#: A backend module that writes an agent's environment: its container's
#: (`env_vars`, `env_overrides=`) or its `.env` (`set_keys(`).
_ENV_WRITER = re.compile(r"set_keys\(|\benv_vars\b|env_overrides\s*=")

#: Every such module, and how the names it writes are checked here: "scan"
#: reads every secret-shaped string literal in the module; the others say why
#: not.
_ENV_WRITER_MODULES = {
    "services/agent_service/crud.py": "scan",
    "services/agent_service/lifecycle.py": "scan",
    "services/agent_service/pull_mode.py": "scan",
    "services/system_agent_service.py": "scan",
    "services/agent_mcp_key_service.py": "scan",
    "services/nevermined_delegation_service.py": "scan",
    "services/model_source_provider.py": "scan",
    "services/agent_opencode_provider_service.py": "scan",  # writes OPENCODE_PROVIDER_<ID>_BASE_URL, an address (trinity-enterprise#1385)
    "services/settings_service.py": "its agent names are OPENCODE_PROVIDER_ENV_KEYS, read below",
    "services/template_service.py": "its agent names are _PLATFORM_INJECTED_EXACT, read below",
    "services/agent_env_patch.py": "the `.env` patch library; it writes the names its caller gives",
    "services/credential_sink.py": "the credential ask's own writer: the names this policy allows",
    "services/compatibility/static_checks.py": "reads a template's declared variables; writes none",
}


_QUOTED = re.compile(r"['\"]([A-Za-z0-9_]+)['\"]")


def _names_it_may_write(source: str) -> set:
    """Every quoted name in a module, less a list the module only removes from
    the environment (#5581). That is a constant whose every use is
    ``for name in LIST: env_vars.pop(name, None)``: a name in it is never
    written. Only the list's own lines are left out, so the same name anywhere
    else in the module still counts, and any other use of the list brings all
    its names back."""
    tree = ast.parse(source)
    removals, uses = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            uses[node.id] = uses.get(node.id, 0) + 1
        if (isinstance(node, ast.For) and isinstance(node.iter, ast.Name)
                and isinstance(node.target, ast.Name) and not node.orelse
                and [ast.unparse(line) for line in node.body]
                == [f"env_vars.pop({node.target.id}, None)"]):
            removals[node.iter.id] = removals.get(node.iter.id, 0) + 1
    lines = source.splitlines()
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and removals.get(node.targets[0].id, 0) == uses.get(node.targets[0].id, 0) > 0):
            for number in range(node.lineno - 1, node.end_lineno):
                lines[number] = ""
    return set(_QUOTED.findall("\n".join(lines)))


def test_every_module_that_writes_an_agent_s_environment_is_accounted_for():
    found = {
        str(path.relative_to(_BACKEND))
        for top in ("services", "routers", "client_portal")
        for path in (_BACKEND / top).rglob("*.py")
        if _ENV_WRITER.search(path.read_text(errors="replace"))
    }
    assert found == set(_ENV_WRITER_MODULES)


def test_every_secret_the_backend_writes_into_an_agent_is_reserved():
    from services import settings_service, template_service
    policy = _policy()
    names = set(settings_service.OPENCODE_PROVIDER_ENV_KEYS) | set(template_service._PLATFORM_INJECTED_EXACT)
    for rel, how in _ENV_WRITER_MODULES.items():
        if how == "scan":
            names |= _names_it_may_write((_BACKEND / rel).read_text())
    secrets = sorted(n for n in names if _SECRET_SHAPED.fullmatch(n))
    assert "GH_TOKEN" in secrets and "TRINITY_MCP_API_KEY" in secrets  # the scan reads
    assert [n for n in secrets
            if policy.ask_name_problem(n, runtime=policy.ANY_RUNTIME) is None] == []


_DROPS = 'GONE = ("ACME_KEY",)\nfor name in GONE:\n    env_vars.pop(name, None)\n'


def test_a_name_that_is_only_removed_is_not_one_the_backend_writes():
    assert _names_it_may_write(_DROPS) == set()


@pytest.mark.parametrize("write", [
    'env_vars["ACME_KEY"] = value',
    'env_vars.update({"ACME_KEY": value})',
    "for name in GONE:\n    env_vars[name] = value",
    "env_vars.update(dict.fromkeys(GONE, value))",
    "for name in GONE:\n    env_vars.pop(name, None)\n    env_vars[name] = value",
])
def test_a_name_that_is_also_written_still_counts(write):
    assert _names_it_may_write(_DROPS + write) == {"ACME_KEY"}


# ---------------------------------------------------------------------------
# The owner's own fill keeps its rule
# ---------------------------------------------------------------------------
#
# The edition's assistant panel also fills an agent's variable, not in answer
# to an agent's ask: its credential card carries a name the platform's
# assistant proposes and a value a person who manages the agent types, and it
# calls `credential_name_problem` and then the sink's `set_env_value` without
# `ask_rule`. That fill keeps the rule it had before the ask rule above: it
# refuses only a name the platform writes for the agent or one the agent does
# not take from its `.env`, so it stores every name it stored before.

#: Names an owner's own fill stores, though an ask may not name them.
_ONLY_THE_OWNER_FILLS = [
    "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "GEMINI_API_KEY", "OPENAI_API_KEY",
    "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "NVM_API_KEY", "DATABASE_URL", "SENTRY_DSN",
    "OPENCODE_PROVIDER_GROQ_API_KEY", "EXA_API_KEY", "TRINITY_ANY_TOKEN",
]
_OWNER_FILLED = _ONLY_THE_OWNER_FILLS + ["SLACK_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "VAULT_SERVICE_TOKEN"]

#: What the owner's fill still refuses, and why.
_OWNER_REFUSED = [
    ("ANTHROPIC_API_KEY", "reserved"), ("CLAUDE_CODE_OAUTH_TOKEN", "reserved"),
    ("TRINITY_MCP_API_KEY", "reserved"), ("TRINITY_BACKEND_URL", "reserved"),
    ("PATH", "reserved"), ("GIT_CONFIG_PARAMETERS", "reserved"), ("PERL5OPT", "reserved"),
    ("GIT_CONFIG_KEY_0", "reserved"), ("HTTPS_PROXY", "reserved"),
    ("OPENCODE_MODELS_URL", "reserved"), ("not a name", "not_a_name"), ("K" * 65, "too_long"),
]


@pytest.mark.parametrize("name", _OWNER_FILLED)
def test_the_owner_s_own_fill_stores_every_name_it_stored_before(name):
    assert _policy().credential_name_problem(name) is None


@pytest.mark.parametrize("name,reason", _OWNER_REFUSED)
def test_the_owner_s_own_fill_still_refuses_what_the_platform_or_the_agent_owns(name, reason):
    assert _policy().credential_name_problem(name) == reason


@pytest.mark.parametrize("name", _ONLY_THE_OWNER_FILLS)
def test_an_ask_may_not_name_what_only_the_owner_fills(name):
    policy = _policy()
    assert policy.ask_name_problem(name, runtime=policy.ANY_RUNTIME) is not None


@pytest.mark.parametrize("name", [n for n, _ in _OWNER_REFUSED] + _OWNER_FILLED)
def test_the_ask_rule_is_never_looser_than_the_owner_s(name):
    policy = _policy()
    if policy.credential_name_problem(name) is not None:
        assert policy.ask_name_problem(name) == policy.credential_name_problem(name)
