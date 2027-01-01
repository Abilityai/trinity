"""The owner's own model provider for an OpenCode agent (trinity-enterprise#1385).

An OpenCode agent's ``.env`` cannot say where its model calls go: the agent can
write that file, so the agent server refuses a provider's address and driver
from it (``execution_env.RUNTIME_ENV_ALLOW``) and takes them from the
container environment only. This is the one place an owner says "this agent
uses my own provider": a provider id and the address of its OpenAI-compatible
endpoint, stored on the agent's ownership row and written into the container
environment at create and recreate as ``OPENCODE_PROVIDER_<ID>_BASE_URL``.

Or (trinity-enterprise#1914) one of the providers built into OpenCode and the
account, project, region or instance to use there: ``{"id", "settings"}`` in
the same column, written as one ``OPENCODE_PROVIDER_<ID>_<FIELD>`` per field.
On a turn that uses such a provider the agent server takes these from the
container only, never from the agent's files.

* **Who.** The owner or an admin, as a person (the router's
  ``OwnedAgentByName`` + ``require_person``). The agent's own key cannot set
  the setting that decides where its own calls go.
* **No key.** A provider's key stays the agent's own credential in ``.env``
  (``OPENCODE_PROVIDER_<ID>_API_KEY``), so nothing secret is stored here
  (Invariant #12). It goes only to the address this setting names.
* **Not a platform provider.** An id the platform serves itself is refused, so
  a key the platform holds for that provider (the Anthropic key, the
  OpenRouter key, a managed source's key) is never sent to an owner's address.
* **When.** A container takes the address when it is created or recreated; a
  cold start recreates an OpenCode container whose environment no longer
  matches (``helpers.check_opencode_provider_env_matches``).
"""
from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from database import db

from services import model_source_service

logger = logging.getLogger(__name__)

#: The provider id as it is written before ``/`` in a model id. Lower case, so
#: ``OPENCODE_PROVIDER_<ID>_BASE_URL`` maps back to the same id on the agent
#: side (``opencode_provider.provider_env`` lower-cases it), and no ``-`` or
#: ``.``, so the key's name (``OPENCODE_PROVIDER_<ID>_API_KEY``) is a plain
#: variable name the owner can put in ``.env``.
PROVIDER_ID_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,39}")

#: Ids the platform serves itself, refused as an owner's own provider: the
#: runtime would send the platform's key for that provider to the owner's
#: address. ``ollama`` is not here: the platform holds no Ollama key, and an
#: owner's own Ollama address outranks the platform's for that agent.
RESERVED_PROVIDER_IDS = frozenset({"anthropic", "openai", "openrouter", "opencode", "managed"})

_ENV_PREFIX = "OPENCODE_PROVIDER_"

#: The container-env names that say where an OpenCode agent's model calls go
#: (``OPENCODE_PROVIDER_<ID>_BASE_URL`` / ``_NPM``, ``OPENCODE_OLLAMA_BASE_URL``).
#: The backend is their only writer, here; a recreate removes every one before
#: writing the agent's current setting, so a cleared or changed provider stops
#: applying. The names of a built-in provider's account fields
#: (``_ACCOUNT_NAMES``) are written and removed the same way.
_ADDRESS_NAME_RE = re.compile(r"OPENCODE_PROVIDER_[A-Za-z0-9][A-Za-z0-9._-]*_(?:BASE_URL|NPM)")
_OLLAMA_ALIAS = "OPENCODE_OLLAMA_BASE_URL"


class AccountField(NamedTuple):
    """One value the owner enters for a built-in provider."""

    name: str
    label: str
    placeholder: str
    required: bool = True
    #: Checked as an address; every other value against ``_ACCOUNT_VALUE_RE``.
    is_address: bool = False


class AccountProvider(NamedTuple):
    label: str
    #: What the agent's own `.env` holds for it, as the settings page says it.
    credentials: str
    fields: tuple[AccountField, ...]


_VERTEX_FIELDS = (
    AccountField("project", "Project", "my-project"),
    AccountField("location", "Location", "europe-west1", required=False),
)
_AZURE_FIELDS = (AccountField("resource", "Resource name", "my-resource"),)

#: The built-in providers whose account the owner can set, and the values each
#: takes (trinity-enterprise#1914). The settings page draws its form from this.
#: The agent image's half, the variables OpenCode reads for each field, is
#: ``opencode_provider.BUILTIN_ACCOUNTS`` (a test compares the two).
ACCOUNT_PROVIDERS: dict[str, AccountProvider] = {
    "azure": AccountProvider("Azure", "AZURE_API_KEY", _AZURE_FIELDS),
    "azure-cognitive-services": AccountProvider(
        "Azure Cognitive Services", "AZURE_COGNITIVE_SERVICES_API_KEY", _AZURE_FIELDS),
    "amazon-bedrock": AccountProvider(
        "Amazon Bedrock", "AWS_BEARER_TOKEN_BEDROCK, or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY",
        (AccountField("region", "Region", "eu-central-1"),)),
    "google-vertex": AccountProvider("Google Vertex AI", "GOOGLE_APPLICATION_CREDENTIALS", _VERTEX_FIELDS),
    "google-vertex-anthropic": AccountProvider(
        "Google Vertex AI (Anthropic)", "GOOGLE_APPLICATION_CREDENTIALS", _VERTEX_FIELDS),
    "snowflake-cortex": AccountProvider(
        "Snowflake Cortex", "SNOWFLAKE_CORTEX_PAT", (AccountField("account", "Account", "myorg-myaccount"),)),
    "cloudflare-ai-gateway": AccountProvider(
        "Cloudflare AI Gateway", "CLOUDFLARE_API_TOKEN",
        (AccountField("account", "Account ID", "0123456789abcdef"),
         AccountField("gateway", "Gateway ID", "my-gateway"))),
    "gitlab": AccountProvider(
        "GitLab Duo", "GITLAB_TOKEN",
        (AccountField("instance_url", "Instance address", "https://gitlab.example.com", is_address=True),
         AccountField("ai_gateway_url", "AI gateway address", "https://gateway.example.com",
                      required=False, is_address=True))),
}

#: An account, project, region or gateway id: one plain word.
_ACCOUNT_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class OpenCodeProviderRefused(ValueError):
    """Not saved. ``field`` is the input the sentence is about."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


def env_name(provider_id: str) -> str:
    """``"lmstudio"`` -> ``OPENCODE_PROVIDER_LMSTUDIO_BASE_URL``."""
    return f"{_ENV_PREFIX}{provider_id.upper()}_BASE_URL"


def key_env_name(provider_id: str) -> str:
    """Where the provider's key goes, in the agent's own ``.env``:
    ``"lmstudio"`` -> ``OPENCODE_PROVIDER_LMSTUDIO_API_KEY``."""
    return f"{_ENV_PREFIX}{provider_id.upper()}_API_KEY"


def account_env_name(provider_id: str, field: str) -> str:
    """``("amazon-bedrock", "region")`` -> ``OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION``."""
    return f"{_ENV_PREFIX}{provider_id.upper().replace('-', '_')}_{field.upper()}"


_ACCOUNT_NAMES = frozenset(
    account_env_name(pid, field.name) for pid, account in ACCOUNT_PROVIDERS.items() for field in account.fields)


def is_address_name(name: str) -> bool:
    """Is ``name`` one this setting writes: an address, or a built-in
    provider's account field?"""
    return name == _OLLAMA_ALIAS or name in _ACCOUNT_NAMES or bool(_ADDRESS_NAME_RE.fullmatch(name))


def builtin_providers() -> list[dict[str, Any]]:
    """:data:`ACCOUNT_PROVIDERS` as the settings page reads it."""
    return [
        {
            "id": pid, "label": account.label, "credentials": account.credentials,
            "fields": [{"name": f.name, "label": f.label, "placeholder": f.placeholder, "required": f.required}
                       for f in account.fields],
        }
        for pid, account in ACCOUNT_PROVIDERS.items()
    ]


def _address(value: object, field: str, example: str | None = None) -> str:
    """An address checked for shape. Not contacted. A ``${NAME}`` in it is
    refused: OpenCode would fill it from the agent's environment. ``example`` is
    the address a refusal shows, when the field has its own."""
    try:
        text = value if isinstance(value, str) else ""
        root: str = (model_source_service.endpoint_root(text, example) if example
                     else model_source_service.endpoint_root(text))
    except model_source_service.ModelSourceRefused as exc:
        raise OpenCodeProviderRefused(field, exc.message) from exc
    if "${" in root:
        raise OpenCodeProviderRefused(field, "Write the whole address, with no ${...} placeholder in it.")
    return root


def _validate_account(pid: str, settings: Mapping[str, str]) -> dict[str, Any]:
    """``{"id", "settings"}`` for a provider in :data:`ACCOUNT_PROVIDERS`."""
    account = ACCOUNT_PROVIDERS.get(pid)
    if account is None:
        raise OpenCodeProviderRefused(
            "id", "Pick one of these providers: " + ", ".join(ACCOUNT_PROVIDERS)
            + ". For any other, enter the address of its OpenAI-compatible endpoint.")
    if set(settings) - {field.name for field in account.fields}:
        raise OpenCodeProviderRefused(
            "id", f"{account.label} takes only: {', '.join(field.name for field in account.fields)}.")
    checked = {}
    for field in account.fields:
        value = settings.get(field.name, "").strip()
        if not value and not field.required:
            continue
        if field.is_address:
            checked[field.name] = _address(value, field.name, field.placeholder)
        elif _ACCOUNT_VALUE_RE.fullmatch(value):
            checked[field.name] = value
        else:
            raise OpenCodeProviderRefused(
                field.name, f"Write the {field.label[0].lower()}{field.label[1:]} on its own, in letters, digits, "
                            f"'-', '_' or '.' (at most 128), for example '{field.placeholder}'.")
    return {"id": pid, "settings": checked}


def validate(
    provider_id: object, base_url: object = None, settings: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """``{"id", "base_url"}`` or, with ``settings``, ``{"id", "settings"}`` as it
    is stored, or :class:`OpenCodeProviderRefused`.

    The address is checked for shape only, as the setup step checks a local
    endpoint's address; it is not contacted, because the agent's container, not
    the backend, is what has to reach it.
    """
    pid = provider_id.strip() if isinstance(provider_id, str) else ""
    if settings is not None:
        return _validate_account(pid, settings)
    if not PROVIDER_ID_RE.fullmatch(pid):
        raise OpenCodeProviderRefused(
            "id",
            "Write the provider's name as it starts the agent's model id, in lower-case letters, "
            "digits or '_' (at most 40), for example 'lmstudio' for 'lmstudio/qwen3'.",
        )
    if pid in RESERVED_PROVIDER_IDS:
        raise OpenCodeProviderRefused(
            "id",
            f"'{pid}' is a provider Trinity sets up itself, so it can't be your own. "
            "Pick another name, for example 'lmstudio' or 'mylab'.",
        )
    return {"id": pid, "base_url": _address(base_url, "base_url")}


def get(agent_name: str) -> dict[str, Any] | None:
    return db.get_agent_opencode_provider(agent_name)


def _provider_env(provider: Mapping[str, Any] | None) -> dict[str, str]:
    """The container env a stored provider stands for. An account field the list
    does not have (any more) stands for nothing."""
    if not provider:
        return {}
    if "settings" not in provider:
        return {env_name(provider["id"]): provider["base_url"]}
    named = {account_env_name(provider["id"], field): value for field, value in provider["settings"].items()}
    return {name: value for name, value in named.items() if name in _ACCOUNT_NAMES}


def container_env(agent_name: str | None) -> dict[str, str]:
    """The container env the agent's own provider adds: one address name, the
    names of its account fields, or nothing. A read that fails adds nothing, so
    the agent's turns on that provider are refused by name rather than sent
    anywhere else."""
    if not agent_name:
        return {}
    try:
        provider = db.get_agent_opencode_provider(agent_name)
    except Exception:
        logger.warning("[OpenCode] could not read %s's own provider", agent_name, exc_info=True)
        return {}
    return _provider_env(provider)


def apply_container_env(env_vars: dict[str, str], agent_name: str | None) -> None:
    """Replace every name this setting writes in ``env_vars`` with the agent's setting."""
    for name in [key for key in env_vars if is_address_name(key)]:
        del env_vars[name]
    env_vars.update(container_env(agent_name))


def container_env_matches(env: Mapping[str, str], agent_name: str | None) -> bool:
    """Does a container's env carry exactly the agent's setting? A read that
    fails matches, so the start path never recreates on a DB error."""
    try:
        provider = db.get_agent_opencode_provider(agent_name) if agent_name else None
    except Exception:  # noqa: BLE001
        return True
    actual = {key: value for key, value in env.items() if is_address_name(key)}
    return actual == _provider_env(provider)
