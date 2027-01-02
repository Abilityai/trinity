"""Custom-provider block for the generated OpenCode config (Abilityai/lilu#257 step 6).

OpenCode routes ``-m <provider>/<model>`` through a provider entry in
``opencode.json``. Providers that models.dev knows about resolve themselves; a
**local Ollama** does not — it has to be declared, with an npm package to drive
it and a base URL to reach it::

    "provider": {
      "ollama": {
        "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": "http://<host>:11434/v1"},
        "models": {"gemma4:12b": {}}
      }
    }

**Where it is emitted.** Here, in the runtime, not in ``startup.sh``. The turn
config is already built per turn by
``opencode_runtime._prepare_turn_config`` — so the provider block is computed
from the environment the turn actually runs with (the agent's ``.env`` is
re-read at every spawn, #1999), so a changed model list or key takes effect on
the next turn. A provider's address and driver are not taken from ``.env``
(trinity-enterprise#1385): the agent can write that file, so those names come
from the container environment only, and a changed address reaches the agent
when its container is recreated.

**Where the values come from.**

``OPENCODE_OLLAMA_BASE_URL``
    The Ollama root, e.g. ``http://ollama.example.com:11434``. ``/v1`` is appended
    when absent — Ollama's OpenAI-compatible surface lives there, and the
    root URL is what an operator has at hand. **Unset and the turn is not on
    ``ollama/…`` ⇒ no block is emitted** and OpenCode's own providers are
    untouched (graceful degradation: an agent that never asks for
    ``ollama/…`` is unaffected).

    **Unset and the turn IS on ``ollama/…`` ⇒ the base URL is DERIVED from
    the container's default gateway** (Abilityai/lilu#272). Ollama on the
    host answers on the gateway address and refuses ``localhost`` from inside
    the container, so the one value that works appeared in no config and no
    env — unknowable without inspecting the host, and OpenCode's failure for
    the undeclared provider is the opaque ``err_411e3b55`` in 1.6s. The
    gateway is read per turn from :data:`PROC_NET_ROUTE` rather than baked
    into a config key, because it is a property of the network the container
    is attached to, not a setting: hard-coding it would be wrong the first
    time the agent network is renumbered. The env var still wins when set.

``AGENT_RUNTIME_MODEL`` / the turn's ``-m``
    The pinned model. ``runtime: {type: opencode, model: "ollama/gemma4:12b"}``
    therefore works on its own — the model being requested is always declared,
    so no operator has to maintain a parallel list to use one model.

``OPENCODE_OLLAMA_MODELS``
    Optional, comma-separated, for the *extra* models a turn may switch to
    (``gemma4:12b, ministral-3:14b``). Entries may carry the ``ollama/``
    prefix or not.

An operator-declared ``provider.ollama`` already present in the shared config
wins on ``options``/``npm`` — the env is a default, not an override — and its
model map is *unioned* with the models above rather than replaced, so a pinned
model can never be missing from a config an operator has customised.

**Any provider is configuration** (Abilityai/lilu#653). The Ollama block above
is one instance of a general grammar, read from the SAME spawn env the
``opencode`` child gets (the agent's ``.env`` over the container baseline; the
``BASE_URL`` and ``NPM`` fields, and ``OPENCODE_OLLAMA_BASE_URL``, from the
container baseline only, see ``execution_env.RUNTIME_ENV_ALLOW``)::

    OPENCODE_PROVIDER_<ID>_BASE_URL   absolute http(s) URL of the endpoint
    OPENCODE_PROVIDER_<ID>_API_KEY    -> provider.<id>.options.apiKey
    OPENCODE_PROVIDER_<ID>_MODELS     comma-separated, '<id>/' prefix optional
    OPENCODE_PROVIDER_<ID>_NPM        driver; only the pre-seeded
                                      ``@ai-sdk/openai-compatible`` is accepted

``<ID>`` is lower-cased into the provider id (``..._LMSTUDIO_...`` ->
``lmstudio/<model>``). ``OPENCODE_OLLAMA_BASE_URL`` / ``OPENCODE_OLLAMA_MODELS``
remain as aliases of ``<ID>=OLLAMA`` (the canonical name wins on a base URL;
model lists are unioned). For ``ollama`` only, the base URL falls back to
``OPENCODE_DEFAULT_PROVIDER_BASE_URL`` — the platform setting the backend
injects into the container env at create/recreate — and then to the derived
gateway, so the order is the agent's own address (container env) > platform >
gateway.

``openrouter/…`` needs no block: it is a built-in OpenCode provider and reads
``OPENROUTER_API_KEY`` from the child env. A turn on it with no key anywhere is
refused by :func:`require_openrouter_key` with a named error — never left to
fall through to some other provider's credentials. An optional
``OPENCODE_PROVIDER_OPENROUTER_*`` block pins a proxy base URL or declares
models.

**A built-in provider's account is configuration too** (trinity-enterprise#1914).
On a turn that uses a provider of :data:`BUILTIN_ACCOUNTS`, its account,
project, region or instance comes from the owner's setting
(``OPENCODE_PROVIDER_<ID>_<FIELD>`` in the container env) or the container's own
variables, not from ``.env``.

A driver other than the pre-seeded one is refused by name at config time: the
image ships exactly one, and OpenCode would otherwise fetch the package from
the npm registry in the middle of a turn.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import struct
from typing import Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlparse

from ..model_context import resolve_context_window
from ._runtime_config import opencode_images_override

logger = logging.getLogger(__name__)

#: Abilityai/lilu#660 — the per-model field the 1.18.32 binary gates image
#: parts on. A config-declared model's `capabilities.input.image` is
#: `modalities.input.includes("image")`, else models.dev, else false; and
#: `input.text` is `modalities.input.includes("text")` once `modalities` is
#: set at all, so "text" MUST be listed too or text input is switched off.
IMAGE_MODALITIES = {"input": ["text", "image"], "output": ["text"]}

#: Provider id as it appears in ``-m ollama/<model>``.
OLLAMA_PROVIDER_ID = "ollama"

#: Driver package for any OpenAI-compatible endpoint. Pre-seeded into the image
#: at ``/opt/trinity/opencode/node_modules`` — OpenCode does NOT fetch it on
#: demand (measured), and a cold container must not depend on the npm registry.
OPENAI_COMPATIBLE_NPM = "@ai-sdk/openai-compatible"

#: Drivers present in the image's seeded ``node_modules``. Anything else would
#: be installed from the npm registry at turn time, which a turn must never do.
SEEDED_NPM_DRIVERS = frozenset({OPENAI_COMPATIBLE_NPM})

#: ``OPENCODE_PROVIDER_<ID>_<FIELD>`` — the general per-provider grammar.
ENV_PROVIDER_PREFIX = "OPENCODE_PROVIDER_"
PROVIDER_ENV_FIELDS = ("BASE_URL", "API_KEY", "MODELS", "NPM")

#: Said with every "no address" refusal (trinity-enterprise#1385): an address
#: written in the agent's `.env` is ignored (`execution_env` refuses
#: `OPENCODE_PROVIDER_<ID>_BASE_URL` / `_NPM` and `OPENCODE_OLLAMA_BASE_URL`
#: there), so a provider declared in `.env` can read as unset when its line is
#: present.
ADDRESS_NOT_FROM_ENV = (
    "A provider's address and driver are not taken from the agent's .env: "
    "the agent can write that file."
)

#: Where the owner sets the agent's own provider (trinity-enterprise#1385), the
#: provider names that setting takes and the ones it refuses: copies of
#: ``PROVIDER_ID_RE`` and ``RESERVED_PROVIDER_IDS`` in the backend's
#: ``agent_opencode_provider_service``, which this image cannot import (tests
#: compare them).
OWNER_PROVIDER_SETTING = "Settings -> General -> Your own model provider"
OWNER_PROVIDER_ID_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,39}")
OWNER_PROVIDER_RESERVED_IDS = frozenset({"anthropic", "openai", "openrouter", "opencode", "managed"})


def owner_provider_step(provider_id: str) -> str:
    """What the owner does to give ``provider_id`` an address: nothing in the
    agent's ``.env`` is carried over, because the agent could have written it.
    Never names a step the setting would refuse."""
    names = f"{ENV_PROVIDER_PREFIX}{provider_id.upper()}_*"
    if provider_id in OWNER_PROVIDER_RESERVED_IDS:
        return (
            f"The agent's {OWNER_PROVIDER_SETTING} does not take {provider_id!r}, which Trinity "
            f"sets up itself. Remove the {names} lines from the agent's .env to use it as Trinity "
            "sets it up. For an endpoint of your own, pick another name, use it in the model id's "
            "prefix and in those lines, and the agent's owner enters it with the endpoint's "
            "address in that setting, then stops and starts the agent."
        )
    if OWNER_PROVIDER_ID_RE.fullmatch(provider_id):
        name = f"the name {provider_id!r}"
    else:
        name = (
            f"a name of lower-case letters, digits and '_' (that setting does not "
            f"take {provider_id!r}; change the model id's prefix and the {names} names "
            "in the agent's .env to match)"
        )
    step = (
        f"The agent's owner enters {name} and the endpoint's address under the "
        f"agent's {OWNER_PROVIDER_SETTING}, then stops and starts the agent."
    )
    if provider_id != OLLAMA_PROVIDER_ID:
        step += (
            " That setting holds one provider: to keep another one that is set there, "
            f"remove the {names} lines from the agent's .env instead."
        )
    return step


# ---------------------------------------------------------------------------
# The account of a built-in provider (trinity-enterprise#1914)
# ---------------------------------------------------------------------------

class AccountValue(NamedTuple):
    """One value that picks a built-in provider's account, project, region or
    instance."""

    #: What a refusal calls it.
    label: str
    #: Every variable OpenCode reads for it. The order it takes them in differs
    #: per provider, so they are always held, set and left out together.
    names: Tuple[str, ...]
    #: The owner's own field, ``OPENCODE_PROVIDER_<ID>_<FIELD>`` in the
    #: container env (:func:`owner_account_env_name`). None: the owner's setting
    #: has no field for it.
    owner_field: Optional[str] = None
    #: Variables OpenCode reads in its place: held with it, never set.
    instead: Tuple[str, ...] = ()


class BuiltinAccount(NamedTuple):
    values: Tuple[AccountValue, ...]
    #: The provider's own key variables, first match, for a provider that has
    #: more than one driver: the key every one of them is called with.
    keys: Tuple[str, ...] = ()
    #: Another provider's keys, left out of a turn on this one.
    drop: Tuple[str, ...] = ()
    #: A key OpenCode calls some of the provider's models with at an address
    #: that names no account, whatever the values say: held like them, and left
    #: out once the owner gave one.
    placeless_keys: Tuple[str, ...] = ()


_VERTEX_VALUES = (
    AccountValue("project",
                 ("GOOGLE_VERTEX_PROJECT", "GOOGLE_CLOUD_PROJECT", "GCP_PROJECT", "GCLOUD_PROJECT"),
                 "PROJECT", instead=("GOOGLE_VERTEX_ENDPOINT",)),
    AccountValue("location",
                 ("GOOGLE_VERTEX_LOCATION", "GOOGLE_CLOUD_LOCATION", "VERTEX_LOCATION"), "LOCATION"),
)

#: Provider id -> what picks its account. Read from OpenCode 1.18.32: its
#: per-provider loaders, the ``${NAME}`` addresses of its built-in model catalog
#: and the SDKs it bundles. On a turn that uses the provider these come from the
#: owner's setting or the container, never from the agent's files
#: (:func:`apply_provider_account`). The one place to change that: a provider,
#: a name or an owner field is one line here, and one in the backend's
#: ``agent_opencode_provider_service.ACCOUNT_PROVIDERS`` when the owner can set
#: it (a test compares the two).
BUILTIN_ACCOUNTS: Mapping[str, BuiltinAccount] = {
    "azure": BuiltinAccount(
        (AccountValue("resource name", ("AZURE_RESOURCE_NAME",), "RESOURCE"),),
        keys=("AZURE_API_KEY",), drop=("ANTHROPIC_API_KEY",)),
    "azure-cognitive-services": BuiltinAccount(
        (AccountValue("resource name", ("AZURE_COGNITIVE_SERVICES_RESOURCE_NAME",), "RESOURCE"),),
        keys=("AZURE_COGNITIVE_SERVICES_API_KEY", "AZURE_API_KEY"), drop=("ANTHROPIC_API_KEY",)),
    "amazon-bedrock": BuiltinAccount((AccountValue("region", ("AWS_REGION",), "REGION"),)),
    "google-vertex": BuiltinAccount(_VERTEX_VALUES, placeless_keys=("GOOGLE_VERTEX_API_KEY",)),
    "google-vertex-anthropic": BuiltinAccount(_VERTEX_VALUES),
    "snowflake-cortex": BuiltinAccount((AccountValue("account", ("SNOWFLAKE_ACCOUNT",), "ACCOUNT"),)),
    "cloudflare-ai-gateway": BuiltinAccount((
        AccountValue("account", ("CLOUDFLARE_ACCOUNT_ID",), "ACCOUNT"),
        AccountValue("gateway", ("CLOUDFLARE_GATEWAY_ID",), "GATEWAY"))),
    "gitlab": BuiltinAccount((
        AccountValue("instance address", ("GITLAB_INSTANCE_URL",), "INSTANCE_URL"),
        AccountValue("AI gateway address", ("GITLAB_AI_GATEWAY_URL",), "AI_GATEWAY_URL"))),
    # The owner's setting has no field for these; it can take the endpoint's
    # full address instead.
    "cloudflare-workers-ai": BuiltinAccount((AccountValue("account", ("CLOUDFLARE_ACCOUNT_ID",)),)),
    "infomaniak": BuiltinAccount((AccountValue("product", ("INFOMANIAK_PRODUCT_ID",)),)),
    "sap-ai-core": BuiltinAccount((
        AccountValue("deployment", ("AICORE_DEPLOYMENT_ID",)),
        AccountValue("resource group", ("AICORE_RESOURCE_GROUP",)))),
    "watsonx": BuiltinAccount((AccountValue("project", ("WATSONX_AI_PROJECT_ID",)),)),
    "salad-cloud": BuiltinAccount((AccountValue("address", ("SALAD_CLOUD_BASE_URL",)),)),
}


def owner_account_env_name(provider_id: str, field: str) -> str:
    """``("amazon-bedrock", "REGION")`` -> ``OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION``,
    as the backend writes it. `.env` cannot set it (`execution_env.RUNTIME_ENV_ALLOW`)."""
    return f"{ENV_PROVIDER_PREFIX}{provider_id.upper().replace('-', '_')}_{field}"


def account_env_names(provider_id: Optional[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """``(held, dropped)`` for `execution_env.hold_env_names` on a turn that
    uses ``provider_id``; both empty for a provider not in the table."""
    account = BUILTIN_ACCOUNTS.get(provider_id or "")
    if account is None:
        return (), ()
    names = [name for value in account.values for name in (*value.names, *value.instead)]
    return (*names, *account.placeless_keys), account.drop


def address_form_lines(env: Mapping[str, str]) -> Tuple[str, ...]:
    """The names in ``env`` that declare an endpoint (its key, its models) under
    the id of a provider whose account the owner set. They are the setting's
    other form: the key was for the address it was entered with, so it is not
    sent to the account, and with that address gone the declaration would
    refuse every turn."""
    owned = {
        provider_id.replace("-", "_") for provider_id, account in BUILTIN_ACCOUNTS.items()
        if any(value.owner_field and (env.get(owner_account_env_name(provider_id, value.owner_field)) or "").strip()
               for value in account.values)
    }
    return tuple(
        name for name, value in env.items()
        if any(provider_id.replace("-", "_") in owned and "BASE_URL" not in fields
               for provider_id, fields in provider_env({name: value}).items())
    )


def uses_builtin_account(provider_id: Optional[str], env: Mapping[str, str]) -> bool:
    """Is a turn on ``provider_id`` called at an account of its built-in
    provider? Not when the owner gave the provider an address of its own."""
    return provider_id in BUILTIN_ACCOUNTS and "BASE_URL" not in provider_env(env).get(provider_id or "", {})


def account_step(provider_id: str) -> str:
    """What the owner does to say which account ``provider_id`` uses."""
    if any(value.owner_field for value in BUILTIN_ACCOUNTS[provider_id].values):
        step = f"The agent's owner picks {provider_id!r} under the agent's {OWNER_PROVIDER_SETTING} and enters it there"
    else:
        step = (
            f"The agent's {OWNER_PROVIDER_SETTING} has no field for it. The agent's owner can enter the "
            "endpoint's full address there instead, under a name of lower-case letters, digits and '_', "
            "and use that name in the model id's prefix"
        )
    return f"{step}, then stops and starts the agent. That setting holds one provider."


def placeless_key_step(provider_id: str) -> str:
    """What the owner does instead of a key of ``placeless_keys``."""
    return (
        "A call with that key goes to no project or location, whoever set them. Give the agent a Google "
        "service account instead (GOOGLE_APPLICATION_CREDENTIALS in its .env) and remove the key. "
        f"The project and location of {provider_id!r} come from the agent's {OWNER_PROVIDER_SETTING}."
    )


def _google_sign_in(env: Mapping[str, str]) -> bool:
    """Does ``env`` point the Google sign-in library at a credential file?"""
    if any((env.get(name) or "").strip() for name in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials")):
        return True
    home = env.get("HOME") or ""
    return bool(home) and os.path.exists(
        os.path.join(home, ".config", "gcloud", "application_default_credentials.json"))


def apply_provider_account(
    provider_id: Optional[str], env: Dict[str, str], from_file: Iterable[str]
) -> None:
    """Write the owner's values for the turn's provider into ``env``, or raise
    when only the agent's `.env` gives one (trinity-enterprise#1914).

    ``env`` has been through `execution_env.hold_env_names`, so it carries the
    container's values only; ``from_file`` is what that returned. A value given
    nowhere is left to OpenCode, as before; one `.env` alone gave is refused
    rather than replaced by the provider's default, which would send the turn
    to a region or an instance nobody chose."""
    if provider_id is None or provider_id not in BUILTIN_ACCOUNTS:
        return
    from_file = frozenset(from_file)
    account = BUILTIN_ACCOUNTS[provider_id]
    labels, names = [], []
    keys = [key for key in account.placeless_keys if key in from_file or key in env]
    for value in account.values:
        own = (env.get(owner_account_env_name(provider_id, value.owner_field)) or "").strip() \
            if value.owner_field else ""
        if own:
            env.update(dict.fromkeys(value.names, own))
            for name in (*value.instead, *account.placeless_keys):
                env.pop(name, None)
            continue
        read = (*value.names, *value.instead)
        ignored = [name for name in read if name in from_file]
        if ignored and not any((env.get(name) or "").strip() for name in read):
            labels.append(value.label)
            names.extend(ignored)
    reasons = []
    if names:
        reasons.append(
            f"OpenCode provider {provider_id!r} has no {' and no '.join(labels)} set by the agent's owner: "
            f"{', '.join(names)} in the agent's .env is ignored on a turn that uses this provider. The "
            "account, project, region or instance of a turn's model provider is not taken from the "
            f"agent's files: the agent can write them. {account_step(provider_id)}"
        )
    # The key was the only credential: OpenCode would look for another one and
    # fail with a reason that names neither.
    if keys and not any(key in env for key in keys) and not _google_sign_in(env):
        reasons.append(
            f"{', '.join(keys)} is not used on a turn with the OpenCode provider {provider_id!r}, and the "
            f"agent has no other Google credential. {placeless_key_step(provider_id)}"
        )
    if reasons and uses_builtin_account(provider_id, env):
        raise OpenCodeProviderConfigError(" ".join(reasons))


def _provider_key(provider_id: Optional[str], env: Mapping[str, str]) -> Optional[str]:
    """The key every model of a turn's built-in provider is called with, for a
    provider the table gives one (``BuiltinAccount.keys``)."""
    if provider_id is None or not uses_builtin_account(provider_id, env):
        return None
    for name in BUILTIN_ACCOUNTS[provider_id].keys:
        if (env.get(name) or "").strip():
            return env[name].strip()
    return None


#: Platform-tier Ollama base URL, injected by the backend from the
#: ``opencode_default_provider_base_url`` setting. A distinct name (not the
#: alias) so any agent-level declaration outranks it whatever layer it is in.
ENV_PLATFORM_BASE_URL = "OPENCODE_DEFAULT_PROVIDER_BASE_URL"

OPENROUTER_PROVIDER_ID = "openrouter"
ENV_OPENROUTER_API_KEY = "OPENROUTER_API_KEY"

#: Providers OpenCode resolves on its own (models.dev): a block for one of
#: these may omit the base URL. Every other declared provider needs one.
BUILTIN_PROVIDER_IDS = frozenset({OPENROUTER_PROVIDER_ID})

_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

ENV_BASE_URL = "OPENCODE_OLLAMA_BASE_URL"
ENV_EXTRA_MODELS = "OPENCODE_OLLAMA_MODELS"
ENV_RUNTIME_MODEL = "AGENT_RUNTIME_MODEL"

#: The kernel's routing table as seen from inside the container. Read to learn
#: the default gateway, which is the host as the container can address it.
PROC_NET_ROUTE = "/proc/net/route"

#: Ollama's fixed listen port. Only the HOST half is derived — an operator who
#: moved the port sets :data:`ENV_BASE_URL` in full, which still wins.
OLLAMA_DEFAULT_PORT = 11434


class OpenCodeProviderConfigError(ValueError):
    """A provider declaration that cannot be built. Carries the reason text.

    Named rather than swallowed: a typo'd base URL must fail with the env var
    name (quality bar 6), not degrade into OpenCode's own "unknown provider".
    """


class OpenCodeProviderCredentialError(OpenCodeProviderConfigError):
    """A turn on a provider whose credential is configured nowhere.

    A subclass so every existing ``except OpenCodeProviderConfigError`` site
    already turns it into the same named 400.
    """


def provider_env_name(provider_id: str, field: str) -> str:
    """``("ollama", "BASE_URL")`` -> ``OPENCODE_PROVIDER_OLLAMA_BASE_URL``."""
    return f"{ENV_PROVIDER_PREFIX}{provider_id.upper()}_{field}"


def provider_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, Dict[str, str]]:
    """Every ``OPENCODE_PROVIDER_<ID>_<FIELD>`` with a non-blank value.

    Returns ``{provider_id: {FIELD: value}}``. Unknown suffixes are ignored
    (a typo there is not a declaration), as are blank values (an unset
    ``${VAR}`` substitution must not declare an empty endpoint).
    """
    source = os.environ if env is None else env
    declared: Dict[str, Dict[str, str]] = {}
    for key, value in source.items():
        if not key.startswith(ENV_PROVIDER_PREFIX) or not (value or "").strip():
            continue
        rest = key[len(ENV_PROVIDER_PREFIX):]
        for field in PROVIDER_ENV_FIELDS:
            suffix = f"_{field}"
            if rest.endswith(suffix) and len(rest) > len(suffix):
                provider_id = rest[: -len(suffix)].lower()
                if _PROVIDER_ID_RE.match(provider_id):
                    declared.setdefault(provider_id, {})[field] = value.strip()
                break
    return declared


def _refuse_placeholder(address: str, env_var: str) -> None:
    """OpenCode fills ``${NAME}`` in an address from the turn's environment,
    which the agent's `.env` is part of (trinity-enterprise#1914)."""
    if "${" not in address:
        return
    [declared] = provider_env({env_var: "set"}) or [None]
    step = "Write the whole address."
    if declared:
        step = (
            f"The agent's owner enters the whole address again, under the name {declared!r}, in the agent's "
            f"{OWNER_PROVIDER_SETTING}, then stops and starts the agent. Until then every turn of this agent "
            "is refused."
        )
    raise OpenCodeProviderConfigError(
        f"{env_var} holds a ${{...}} placeholder, which OpenCode would fill from the turn's environment. {step}"
    )


def normalize_base_url(raw: Optional[str], *, env_var: str = ENV_BASE_URL) -> Optional[str]:
    """``http://host:11434`` → ``http://host:11434/v1``. ``None``/blank → ``None``.

    Raises :class:`OpenCodeProviderConfigError` for anything that is not an
    absolute http(s) URL, naming ``env_var`` so the operator knows what to fix.
    """
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise OpenCodeProviderConfigError(
            f"{env_var}={raw!r} is not an absolute http(s) URL. "
            "Use the Ollama root, e.g. 'http://10.0.0.5:11434'."
        )
    _refuse_placeholder(candidate, env_var)
    trimmed = candidate.rstrip("/")
    # Idempotent: re-normalizing an already-normalized value is a no-op, so an
    # operator who *did* write the /v1 suffix does not get '/v1/v1'.
    if trimmed.endswith("/v1"):
        return trimmed
    return f"{trimmed}/v1"


def validate_endpoint_url(raw: str, *, env_var: str) -> str:
    """An OpenAI-compatible endpoint URL, used as given (no ``/v1`` appended:
    unlike an Ollama root, an endpoint's path is part of its address)."""
    candidate = raw.strip().rstrip("/")
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise OpenCodeProviderConfigError(
            f"{env_var}={raw!r} is not an absolute http(s) URL. Use the "
            "endpoint's OpenAI-compatible base, e.g. 'https://host/api/v1'."
        )
    _refuse_placeholder(candidate, env_var)
    return candidate


def _strip_provider(model: str, provider_id: str = OLLAMA_PROVIDER_ID) -> Optional[str]:
    """``ollama/gemma4:12b`` → ``gemma4:12b``; a bare name passes through.

    Returns ``None`` for a model that belongs to a different provider — its
    name must not leak into this provider's model map.
    """
    candidate = (model or "").strip()
    if not candidate:
        return None
    if "/" not in candidate:
        return candidate
    provider, _, rest = candidate.partition("/")
    if provider != provider_id:
        return None
    return rest.strip() or None


def model_provider(
    *, model: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> Optional[str]:
    """The provider half of the model this turn will actually run.

    The turn's own ``-m`` wins over the agent-wide pin, mirroring
    :func:`resolve_models`' ordering: a turn that overrides the model must be
    judged on the model it overrode to.
    """
    source = os.environ if env is None else env
    for candidate in (model, source.get(ENV_RUNTIME_MODEL)):
        name = (candidate or "").strip()
        if not name:
            continue
        provider, _, rest = name.partition("/")
        if not rest.strip():
            return None
        return provider.strip() or None
    return None


def read_default_gateway(route_path: str = PROC_NET_ROUTE) -> Optional[str]:
    """The container's default-gateway IPv4 address, or ``None``.

    ``/proc/net/route`` is whitespace-separated with a header row; the default
    route is the one whose ``Destination`` is all-zero. ``Gateway`` is a
    little-endian hex word — ``01001CAC`` is ``172.28.0.1``, NOT ``1.0.28.172``
    — so the bytes are unpacked with an explicit ``<L`` rather than formatted
    in string order.

    Returns ``None`` (never raises) when the file is missing, unreadable, has
    no default route, or has an on-link default with no gateway: the caller
    decides whether an absent gateway is fatal, and for a non-Ollama turn it
    is not.
    """
    try:
        with open(route_path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        logger.warning("[OpenCode] cannot read %s (%s)", route_path, exc)
        return None

    for line in lines[1:]:  # row 0 is the header
        fields = line.split()
        if len(fields) < 3 or fields[1] != "00000000":
            continue
        gateway_hex = fields[2]
        if gateway_hex == "00000000":
            continue  # on-link default route: no next hop to talk to
        try:
            packed = struct.pack("<L", int(gateway_hex, 16))
        except (ValueError, struct.error):
            continue
        return socket.inet_ntoa(packed)
    return None


def derive_gateway_base_url(route_path: str = PROC_NET_ROUTE) -> Optional[str]:
    """``http://<default-gateway>:11434/v1``, or ``None`` if no gateway."""
    gateway = read_default_gateway(route_path)
    if not gateway:
        return None
    return normalize_base_url(f"http://{gateway}:{OLLAMA_DEFAULT_PORT}")


def configured_ollama_base_url(env: Mapping[str, str]) -> Optional[str]:
    """The Ollama base URL from configuration, before the gateway fallback.

    Canonical ``OPENCODE_PROVIDER_OLLAMA_BASE_URL``, then the
    ``OPENCODE_OLLAMA_BASE_URL`` alias, then the platform tier. Each is
    normalized under its own name, so a malformed value fails naming the
    variable that holds it rather than falling through to the next tier.
    """
    for env_var in (provider_env_name(OLLAMA_PROVIDER_ID, "BASE_URL"),
                    ENV_BASE_URL, ENV_PLATFORM_BASE_URL):
        configured = normalize_base_url(env.get(env_var), env_var=env_var)
        if configured:
            return configured
    return None


def resolve_base_url(
    *,
    model: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    route_path: str = PROC_NET_ROUTE,
) -> Optional[str]:
    """The base URL for this turn: env first, then the derived gateway.

    ``None`` means "nothing to declare" — either the env is unset and the turn
    is not on ``ollama/…`` (the Anthropic/OpenRouter case, which must stay a
    no-op), or it is and no gateway could be read, which the caller turns into
    a NAMED failure rather than an opaque one.
    """
    source = os.environ if env is None else env
    configured = configured_ollama_base_url(source)
    if configured:
        return configured
    if model_provider(model=model, env=source) != OLLAMA_PROVIDER_ID:
        return None
    derived = derive_gateway_base_url(route_path)
    if derived:
        # INFO, with the value: when a turn fails against a local Ollama the
        # first question is which host it dialled, and "derived" vs "set" is
        # the difference between fixing the network and fixing the .env.
        logger.info(
            "[OpenCode] %s is unset; DERIVED ollama base URL %s from the "
            "container default gateway (%s)",
            ENV_BASE_URL, derived, route_path,
        )
    return derived


def resolve_models(
    *, model: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> List[str]:
    """The Ollama model ids to declare, de-duplicated, first-seen order.

    Order is deliberate: the turn's own model first, so the id a failure would
    be attributed to is the first thing in the emitted config.
    """
    source = os.environ if env is None else env
    return _provider_models(
        OLLAMA_PROVIDER_ID,
        model=model,
        env=source,
        extra=(source.get(provider_env_name(OLLAMA_PROVIDER_ID, "MODELS")),
               source.get(ENV_EXTRA_MODELS)),
    )


def _provider_models(
    provider_id: str,
    *,
    model: Optional[str],
    env: Mapping[str, str],
    extra: Iterable[Optional[str]] = (),
) -> List[str]:
    """Turn model, agent pin, then each comma-separated ``extra`` list,
    de-duplicated, first-seen order.

    The turn model and the pin are full ``provider/model`` ids, kept only when
    they belong to ``provider_id``. A declared list entry is already scoped to
    this provider, so its ``<id>/`` prefix is optional and anything else is
    the model id verbatim — OpenRouter ids carry their own slash
    (``qwen/qwen3-coder``) and must not be mistaken for a foreign provider.
    """
    resolved: List[str] = []

    def _add(name: Optional[str]) -> None:
        if name and name not in resolved:
            resolved.append(name)

    for candidate in (model, env.get(ENV_RUNTIME_MODEL)):
        _add(_strip_provider(candidate or "", provider_id))
    prefix = f"{provider_id}/"
    for listing in extra:
        for entry in (listing or "").split(","):
            name = entry.strip()
            if name.startswith(prefix):
                name = name[len(prefix):].strip()
            _add(name or None)
    return resolved


def build_ollama_provider(base_url: str, models: Iterable[str]) -> Dict[str, object]:
    """The literal ``provider.ollama`` value OpenCode expects."""
    return {
        "npm": OPENAI_COMPATIBLE_NPM,
        "options": {"baseURL": base_url},
        "models": {name: {} for name in models},
    }


def _declared_base_url(config: Optional[Mapping[str, object]]) -> Optional[str]:
    """``provider.ollama.options.baseURL`` from an operator-written config."""
    if not isinstance(config, Mapping):
        return None
    providers = config.get("provider")
    if not isinstance(providers, Mapping):
        return None
    entry = providers.get(OLLAMA_PROVIDER_ID)
    if not isinstance(entry, Mapping):
        return None
    options = entry.get("options")
    if not isinstance(options, Mapping):
        return None
    declared = options.get("baseURL")
    return declared.strip() if isinstance(declared, str) and declared.strip() else None


def require_ollama_base_url(
    model: Optional[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, object]] = None,
    route_path: str = PROC_NET_ROUTE,
) -> None:
    """Raise if this turn pins ``ollama/…`` and no base URL exists anywhere.

    Called at the ``-m`` boundary so the turn dies BEFORE the subprocess: past
    that point the only diagnosis an operator gets is OpenCode's own
    `err_411e3b55` for a provider it cannot resolve (Abilityai/lilu#272).
    A no-op for every other provider, and silent when a URL is available from
    any of the three sources (env, operator-declared config, derived gateway)
    — it decides nothing, it only refuses the unrunnable.
    """
    source = os.environ if env is None else env
    if model_provider(model=model, env=source) != OLLAMA_PROVIDER_ID:
        return
    # normalize_base_url deliberately raises on a malformed value: a typo'd
    # URL must fail named here too, not resolve into the gateway default.
    if configured_ollama_base_url(source):
        return
    if _declared_base_url(config):
        return
    # derive_* rather than resolve_*: resolve_base_url logs the DERIVED line,
    # and _prepare_turn_config is about to call it for real one line later.
    if derive_gateway_base_url(route_path):
        return
    raise OpenCodeProviderConfigError(_unresolvable_base_url_reason(route_path))


def require_provider_address(
    model: Optional[str], *, env: Mapping[str, str], refused: Iterable[str]
) -> None:
    """Raise if this turn's provider has an address only in the agent's `.env`.

    ``refused`` holds the names `.env` sets that no run takes
    (``execution_env.refused_env_set``). An address line was enough to declare
    a provider, so an agent may have that line and nothing else; with it ignored
    (trinity-enterprise#1385) no declaration is left, and without this check the
    turn would start with no provider block. A no-op for a provider that has an
    address in ``env``, for ``ollama`` (:func:`require_ollama_base_url`) and for
    a provider in :data:`BUILTIN_PROVIDER_IDS`, which has its own address.
    """
    provider_id = model_provider(model=model, env=env)
    if not provider_id or provider_id == OLLAMA_PROVIDER_ID or provider_id in BUILTIN_PROVIDER_IDS:
        return
    ignored = provider_env(dict.fromkeys(refused, "set")).get(provider_id, {})
    if "BASE_URL" not in ignored or "BASE_URL" in provider_env(env).get(provider_id, {}):
        return
    raise OpenCodeProviderConfigError(
        f"OpenCode provider {provider_id!r} has no address: "
        f"{provider_env_name(provider_id, 'BASE_URL')} in the agent's .env is ignored. "
        f"{ADDRESS_NOT_FROM_ENV} {owner_provider_step(provider_id)}"
    )


def _unresolvable_base_url_reason(route_path: str) -> str:
    """One reason text for every "no base URL" exit, naming the env var.

    Named rather than opaque: OpenCode's own answer for a provider it cannot
    resolve is `err_411e3b55` in 1.6s (Abilityai/lilu#272), which tells an
    operator nothing about what to set.
    """
    return (
        f"OpenCode provider 'ollama' has no base URL: "
        f"{provider_env_name(OLLAMA_PROVIDER_ID, 'BASE_URL')}, {ENV_BASE_URL} "
        f"and {ENV_PLATFORM_BASE_URL} are unset and no default gateway could "
        f"be read from {route_path}. {ADDRESS_NOT_FROM_ENV} "
        f"{owner_provider_step(OLLAMA_PROVIDER_ID)} Or an admin sets the platform's "
        "Ollama address (e.g. 'http://10.0.0.5:11434') under Settings -> "
        "Integrations -> OpenCode provider; the agent gets it when it is restarted."
    )


def _checked_npm(value: str, *, source: str) -> str:
    """Refuse a driver the image does not ship, naming where it came from."""
    if value not in SEEDED_NPM_DRIVERS:
        raise OpenCodeProviderConfigError(
            f"{source}={value!r} is not a pre-seeded OpenCode driver. Only "
            f"{', '.join(sorted(SEEDED_NPM_DRIVERS))} is installed in the image; "
            "any other package would be fetched from the npm registry during a "
            "turn, which Trinity refuses. Drop the setting to use the default."
        )
    return value


def _merge_entry(existing: Optional[Mapping[str, object]], generated: Dict[str, object]) -> Dict[str, object]:
    """Operator declaration wins on ``npm`` and on each option key; models are
    unioned so a pinned model is never absent from a customised config."""
    if not isinstance(existing, Mapping):
        return generated
    entry = dict(existing)
    if "npm" in generated:
        entry.setdefault("npm", generated["npm"])
    options = entry.get("options")
    options = dict(options) if isinstance(options, Mapping) else {}
    for key, value in (generated.get("options") or {}).items():
        if not options.get(key):
            options[key] = value
    if options:
        entry["options"] = options
    declared = entry.get("models")
    declared = dict(declared) if isinstance(declared, Mapping) else {}
    for name, spec in (generated.get("models") or {}).items():
        declared.setdefault(name, spec)
    entry["models"] = declared
    return entry


def _build_env_provider(
    provider_id: str,
    fields: Mapping[str, str],
    *,
    model: Optional[str],
    env: Mapping[str, str],
) -> Dict[str, object]:
    """``provider.<id>`` from its ``OPENCODE_PROVIDER_<ID>_*`` declaration."""
    entry: Dict[str, object] = {}
    options: Dict[str, object] = {}
    base_url = fields.get("BASE_URL")
    if base_url:
        options["baseURL"] = validate_endpoint_url(
            base_url, env_var=provider_env_name(provider_id, "BASE_URL")
        )
        entry["npm"] = _checked_npm(
            fields.get("NPM") or OPENAI_COMPATIBLE_NPM,
            source=provider_env_name(provider_id, "NPM"),
        )
    elif provider_id not in BUILTIN_PROVIDER_IDS:
        raise OpenCodeProviderConfigError(
            f"OpenCode provider {provider_id!r} is declared "
            f"({', '.join(provider_env_name(provider_id, f) for f in sorted(fields))}) "
            f"but {provider_env_name(provider_id, 'BASE_URL')} is unset. A "
            "custom provider needs the URL of its OpenAI-compatible endpoint. "
            f"{ADDRESS_NOT_FROM_ENV} {owner_provider_step(provider_id)}"
        )
    elif fields.get("NPM"):
        _checked_npm(fields["NPM"], source=provider_env_name(provider_id, "NPM"))
        entry["npm"] = fields["NPM"]
    if fields.get("API_KEY"):
        options["apiKey"] = fields["API_KEY"]
    if options:
        entry["options"] = options
    entry["models"] = {
        name: {}
        for name in _provider_models(
            provider_id, model=model, env=env, extra=(fields.get("MODELS"),)
        )
    }
    return entry


def _apply_image_modalities(
    provider_id: str, generated: Dict[str, object], env: Mapping[str, str]
) -> None:
    """Declare image input on every generated model when
    ``OPENCODE_PROVIDER_<ID>_IMAGES=true`` (Abilityai/lilu#660). An operator's
    own model entry in opencode.json still wins (``_merge_entry``)."""
    if opencode_images_override(provider_id, env) is not True:
        return
    models = generated.get("models")
    if isinstance(models, dict):
        for name in models:
            models[name] = {"modalities": {k: list(v) for k, v in IMAGE_MODALITIES.items()}}


def apply_provider_config(
    config: Dict[str, object],
    *,
    model: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    route_path: str = PROC_NET_ROUTE,
) -> Dict[str, object]:
    """Merge the env-declared provider blocks into ``config``; returns ``config``.

    Mutates and returns the same dict so a caller can chain it onto the loaded
    shared config. A no-op when the turn is not on ``ollama/…``, no provider is
    declared in the env **and** the operator declared nothing — the common
    Anthropic/OpenRouter case pays nothing and sees no ``provider`` key it did
    not ask for. An ``ollama/…`` turn always gets a base URL (env, platform,
    else the derived gateway) or a NAMED failure; it never silently emits
    nothing. Every provider in the result is checked for an unseeded driver.
    """
    source = os.environ if env is None else env
    declared_env = provider_env(source)
    had_provider_key = isinstance(config.get("provider"), Mapping)
    providers = config.get("provider")
    providers = dict(providers) if isinstance(providers, Mapping) else {}

    # -- ollama: the one provider with a derived fallback --------------------
    base_url = resolve_base_url(model=model, env=source, route_path=route_path)
    existing = providers.get(OLLAMA_PROVIDER_ID)
    existing = dict(existing) if isinstance(existing, Mapping) else None

    if base_url is None and existing is None:
        # Either this turn wants nothing from Ollama, or it wants Ollama and
        # nothing could supply a host — a named failure, not a silent skip
        # that degrades into OpenCode's own `err_*` ref (Abilityai/lilu#272).
        if model_provider(model=model, env=source) == OLLAMA_PROVIDER_ID:
            raise OpenCodeProviderConfigError(_unresolvable_base_url_reason(route_path))
    else:
        ollama_npm = declared_env.get(OLLAMA_PROVIDER_ID, {}).get("NPM")
        generated = build_ollama_provider(base_url or "", resolve_models(model=model, env=source))
        if ollama_npm:
            generated["npm"] = _checked_npm(
                ollama_npm, source=provider_env_name(OLLAMA_PROVIDER_ID, "NPM")
            )
        ollama_key = declared_env.get(OLLAMA_PROVIDER_ID, {}).get("API_KEY")
        if ollama_key:
            generated["options"]["apiKey"] = ollama_key
        if not base_url:
            generated["options"].pop("baseURL", None)
        _apply_image_modalities(OLLAMA_PROVIDER_ID, generated, source)
        entry = _merge_entry(existing, generated)
        if not (entry.get("options") or {}).get("baseURL"):
            raise OpenCodeProviderConfigError(_unresolvable_base_url_reason(route_path))
        providers[OLLAMA_PROVIDER_ID] = entry
        logger.info(
            "[OpenCode] provider 'ollama' -> %s models=%s",
            entry["options"]["baseURL"], sorted(entry.get("models", {})),
        )

    # -- every other env-declared provider -----------------------------------
    for provider_id, fields in sorted(declared_env.items()):
        if provider_id == OLLAMA_PROVIDER_ID:
            continue
        generated = _build_env_provider(provider_id, fields, model=model, env=source)
        _apply_image_modalities(provider_id, generated, source)
        entry = _merge_entry(providers.get(provider_id), generated)
        providers[provider_id] = entry
        logger.info(
            "[OpenCode] provider %r -> %s models=%s", provider_id,
            (entry.get("options") or {}).get("baseURL") or "(built-in endpoint)",
            sorted(entry.get("models", {})),
        )

    # -- the turn's built-in provider: its own key, for every driver ---------
    # Written as text, like every key above, not as an `{env:NAME}` reference:
    # OpenCode fills those in before it parses the config.
    turn_provider = model_provider(model=model, env=source)
    key = _provider_key(turn_provider, source)
    if turn_provider and key:
        entry = dict(providers.get(turn_provider) or {})
        options = entry.get("options")
        entry["options"] = {**(options if isinstance(options, dict) else {}), "apiKey": key}
        providers[turn_provider] = entry

    # -- no provider may pull a driver from the registry mid-turn ------------
    for provider_id, entry in providers.items():
        if isinstance(entry, Mapping) and entry.get("npm"):
            _checked_npm(str(entry["npm"]), source=f"opencode.json provider.{provider_id}.npm")

    if providers or had_provider_key:
        config["provider"] = providers
    return config


def require_openrouter_key(
    model: Optional[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, object]] = None,
    auth_path: Optional[str] = None,
) -> None:
    """Raise if this turn is on ``openrouter/…`` and no key exists anywhere.

    Sources, any one of which suffices: ``OPENROUTER_API_KEY`` in the spawn env
    (agent ``.env`` / the platform ``openrouter_api_key``
    setting injected at create), ``OPENCODE_PROVIDER_OPENROUTER_API_KEY``, an
    operator-declared ``provider.openrouter.options.apiKey``, or an
    ``openrouter`` entry in OpenCode's ``auth.json``. Refused BEFORE the
    subprocess, named — a keyless OpenRouter turn must never be answered by
    some other provider's credentials or by OpenCode's opaque ``err_*`` ref.
    """
    source = os.environ if env is None else env
    if model_provider(model=model, env=source) != OPENROUTER_PROVIDER_ID:
        return
    for env_var in (ENV_OPENROUTER_API_KEY,
                    provider_env_name(OPENROUTER_PROVIDER_ID, "API_KEY")):
        if (source.get(env_var) or "").strip():
            return
    if isinstance(config, Mapping):
        entry = (config.get("provider") or {}) if isinstance(config.get("provider"), Mapping) else {}
        entry = entry.get(OPENROUTER_PROVIDER_ID)
        options = entry.get("options") if isinstance(entry, Mapping) else None
        if isinstance(options, Mapping) and str(options.get("apiKey") or "").strip():
            return
    if auth_path:
        try:
            with open(auth_path, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
            if isinstance(stored, Mapping) and stored.get(OPENROUTER_PROVIDER_ID):
                return
        except (OSError, ValueError):
            pass
    raise OpenCodeProviderCredentialError(
        f"OpenCode model {model or source.get(ENV_RUNTIME_MODEL)!r} is on provider "
        f"'openrouter' but no key is configured: {ENV_OPENROUTER_API_KEY} is "
        "unset in the agent's .env, and the "
        "platform setting 'openrouter_api_key' is empty. Set one of them; the "
        "turn is refused rather than run on another provider's credentials."
    )


# ---------------------------------------------------------------------------
# A managed model source (trinity-enterprise#1350)
# ---------------------------------------------------------------------------
#
# The platform writes the source into the container baseline as generic facts.
# This is the only reader, and it is given the baseline, never the spawn env or
# `.env`: the general grammar above keeps refusing every other driver.

#: The one provider a managed turn has.
MANAGED_PROVIDER_ID = "managed"
#: Its driver, bundled in the pinned binary and seeded in the image.
MANAGED_NPM = "@ai-sdk/anthropic"

ENV_SOURCE_BASE_URL = "TRINITY_MODEL_SOURCE_BASE_URL"
ENV_SOURCE_API_KEY = "TRINITY_MODEL_SOURCE_API_KEY"
ENV_SOURCE_MODELS = "TRINITY_MODEL_SOURCE_MODELS"
ENV_SOURCE_MODEL = "TRINITY_MODEL_SOURCE_MODEL"
ENV_SOURCE_SMALL_MODEL = "TRINITY_MODEL_SOURCE_SMALL_MODEL"
ENV_SOURCE_HEADERS = "TRINITY_MODEL_SOURCE_HEADERS"

#: OpenCode asks for at most this many output tokens itself (1.18.32).
_SOURCE_OUTPUT_LIMIT = 32_000
_LEVEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_HEADER_RE = re.compile(r"([A-Za-z0-9-]+)\s*:\s*(\S.*)")


class ManagedSource(NamedTuple):
    """What the baseline says about the source. Holds no key: the key stays in
    the env and is referenced by name."""

    base_url: str
    models: Tuple[str, ...]
    model: str
    small_model: str
    headers: Dict[str, str]


def managed_source(baseline: Mapping[str, str]) -> ManagedSource:
    """Read the source from the container baseline, or raise naming the value
    that is missing or unusable. Never a guess: a turn that cannot be sent to
    the source is refused, not sent somewhere else."""

    def refuse(name: str) -> None:
        raise OpenCodeProviderConfigError(
            "This agent runs on a managed model source, but its container does not hold a "
            f"usable {name}, which the platform sets. Restart the agent."
        )

    def level(name: str) -> str:
        value = (baseline.get(name) or "").strip()
        if value not in models:
            refuse(name)
        return value

    base_url = (baseline.get(ENV_SOURCE_BASE_URL) or "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        refuse(ENV_SOURCE_BASE_URL)
    # The driver appends `/messages`, so the address ends in exactly one `/v1`
    # whichever way the platform wrote it. Decided here only.
    while base_url.endswith("/v1"):
        base_url = base_url[:-len("/v1")].rstrip("/")
    base_url += "/v1"
    if not (baseline.get(ENV_SOURCE_API_KEY) or "").strip():
        refuse(ENV_SOURCE_API_KEY)
    models = tuple(dict.fromkeys(
        part.strip() for part in (baseline.get(ENV_SOURCE_MODELS) or "").split(",") if part.strip()))
    if not models or not all(_LEVEL_RE.fullmatch(name) for name in models):
        refuse(ENV_SOURCE_MODELS)
    headers: Dict[str, str] = {}
    for line in (baseline.get(ENV_SOURCE_HEADERS) or "").splitlines():
        if not line.strip():
            continue
        match = _HEADER_RE.fullmatch(line.strip())
        if not match:
            refuse(ENV_SOURCE_HEADERS)
        headers[match.group(1)] = match.group(2)
    return ManagedSource(base_url, models, level(ENV_SOURCE_MODEL),
                         level(ENV_SOURCE_SMALL_MODEL), headers)


def build_managed_provider(
    source: ManagedSource, key_reference: str, turn_level: Optional[str] = None,
) -> Dict[str, object]:
    """The literal ``provider.managed`` value. The model catalogue is off, so
    each level declares what OpenCode would otherwise look up; without a window
    a long session is never compacted.

    Only the agent's own level, its small one and the one this turn was asked
    for are listed: OpenCode runs no other, so a workspace agent or command
    that names a dearer level cannot use it."""
    listed = {source.model, source.small_model, turn_level}
    options: Dict[str, object] = {"baseURL": source.base_url, "apiKey": key_reference}
    if source.headers:
        options["headers"] = dict(source.headers)
    return {
        "npm": MANAGED_NPM,
        "options": options,
        "models": {
            name: {
                "name": name,
                "limit": {"context": resolve_context_window(name), "output": _SOURCE_OUTPUT_LIMIT},
                "tool_call": True,
                "reasoning": True,
                "attachment": True,
                "modalities": {k: list(v) for k, v in IMAGE_MODALITIES.items()},
            }
            for name in source.models if name in listed
        },
    }


def configured_models(config: Optional[Mapping[str, object]]) -> List[str]:
    """``provider/model`` ids declared in a (generated) config, sorted."""
    providers = config.get("provider") if isinstance(config, Mapping) else None
    if not isinstance(providers, Mapping):
        return []
    found: List[str] = []
    for provider_id, entry in providers.items():
        models = entry.get("models") if isinstance(entry, Mapping) else None
        if isinstance(models, Mapping):
            found.extend(f"{provider_id}/{name}" for name in models)
    return sorted(set(found))
