"""The owner's own model provider for an OpenCode agent (trinity-enterprise#1385).

An OpenCode agent's ``.env`` cannot say where its model calls go: the agent can
write that file, so the agent server refuses a provider's address and driver
from it (``execution_env.RUNTIME_ENV_ALLOW``) and takes them from the
container environment only. This is the one place an owner says "this agent
uses my own provider": a provider id and the address of its OpenAI-compatible
endpoint, stored on the agent's ownership row and written into the container
environment at create and recreate as ``OPENCODE_PROVIDER_<ID>_BASE_URL``.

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
#: applying.
_ADDRESS_NAME_RE = re.compile(r"OPENCODE_PROVIDER_[A-Za-z0-9][A-Za-z0-9._-]*_(?:BASE_URL|NPM)")
_OLLAMA_ALIAS = "OPENCODE_OLLAMA_BASE_URL"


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


def is_address_name(name: str) -> bool:
    return name == _OLLAMA_ALIAS or bool(_ADDRESS_NAME_RE.fullmatch(name))


def validate(provider_id: object, base_url: object) -> dict[str, str]:
    """``{"id", "base_url"}`` as it is stored, or :class:`OpenCodeProviderRefused`.

    The address is checked for shape only, as the setup step checks a local
    endpoint's address; it is not contacted, because the agent's container, not
    the backend, is what has to reach it.
    """
    pid = provider_id.strip() if isinstance(provider_id, str) else ""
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
    try:
        root = model_source_service.endpoint_root(base_url if isinstance(base_url, str) else "")
    except model_source_service.ModelSourceRefused as exc:
        raise OpenCodeProviderRefused("base_url", exc.message) from exc
    return {"id": pid, "base_url": root}


def get(agent_name: str) -> dict[str, str] | None:
    return db.get_agent_opencode_provider(agent_name)


def container_env(agent_name: str | None) -> dict[str, str]:
    """The container env the agent's own provider adds: one address name, or
    nothing. A read that fails adds nothing, so the agent's turns on that
    provider are refused by name rather than sent anywhere else."""
    if not agent_name:
        return {}
    try:
        provider = db.get_agent_opencode_provider(agent_name)
    except Exception:
        logger.warning("[OpenCode] could not read %s's own provider", agent_name, exc_info=True)
        return {}
    if not provider:
        return {}
    return {env_name(provider["id"]): provider["base_url"]}


def apply_container_env(env_vars: dict[str, str], agent_name: str | None) -> None:
    """Replace every address name in ``env_vars`` with the agent's setting."""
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
    expected = {env_name(provider["id"]): provider["base_url"]} if provider else {}
    actual = {key: value for key, value in env.items() if is_address_name(key)}
    return actual == expected
