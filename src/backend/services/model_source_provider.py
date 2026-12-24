"""A managed model source for agents (trinity-enterprise#1597).

An agent's model use is paid either by its own credential, a Claude
subscription, the platform API key, or — when a provider is registered — a
managed model source. This module is the seam for that fourth choice. With no
provider registered it is inert, and every caller behaves exactly as before.

Which runtimes may use the source is the provider's rule, not this module's:
``prepare_create`` asks the provider for any runtime, so its refusal reaches a
create on any runtime. The container env is built and checked here for the
runtimes this module has an env path for: Claude Code and OpenCode
(trinity-enterprise#1350). The provider still decides which of them it offers;
an env path here only means the seam can carry the runtime.

Protocol (all sync and DB-only: no provider hook may touch the network,
because ``agent_env`` runs on the agent start path). This module itself reads
Docker in one place only, :func:`check_turn`: one read of a running
container's env per turn, for an agent on the source, off the event loop's
thread (abilityai/trinity-enterprise#1893):

    provider.agent_env(agent_name, runtime) -> Optional[dict[str, str]]
        The container env that points this agent's runtime at the source,
        or None when the agent is not on it. The other payers' names
        (``_BLANKED`` / ``_DROPPED``) are owned by the seam, not the provider.

    provider.is_managed(agent_name) -> bool

    provider.resolve_model(agent_name, requested, *, stored, owner_tier) -> Optional[str]
        The model a turn of a managed agent runs on, or None when the agent is
        not on the source. ``stored`` is True for a value read from a saved pin
        (a schedule, loop, reminder or the agent's default) and False for a
        value named on an interactive request. ``owner_tier`` says whether the
        person naming it is the agent's owner or an admin: a value dearer than
        the agent's own is theirs alone to name for one turn. Raises
        ``model_catalog.InvalidModelError`` with a sentence for a person when
        the source refuses the value.

    provider.on_other_choice(agent_name) -> None
        The agent was given another way to pay (a subscription, the platform
        key setting). The provider takes it off the source.

    Optional:

    provider.describe_refusal(agent_name, refusal) -> Optional[str]
        A person's sentence for a refusal ``{source_status, source_code,
        message}``; the source's own sentence when absent or failing.

    provider.secret_prefixes() -> list[str]
        Key prefixes the backend sanitizer redacts (the agent's baseline
        carries the same list).

    async provider.prepare_create(agent_name, runtime, request) -> bool
        Called by the create path before it builds the container env: True
        when the new agent starts on the source (the provider has written what
        ``agent_env`` reads), False when the create goes on as today. May raise
        an exception carrying ``status_code``, ``code`` and ``message`` to
        refuse the create before any container exists.

    provider.would_manage(agent_name, runtime, request) -> bool
        Sync and DB-only: would a create of this agent start it on the
        source? The same predicate as ``prepare_create``; asked before the
        create checks a runtime's own provider, which the source replaces.

    provider.abandon_create(agent_name) -> None
        A create the provider prepared failed: undo it (DB only).

    provider.denied_tools(agent_name) -> list[str]
        Tools the source denies while the agent is on it. Never stored on the
        agent: :func:`container_guardrails` adds them to the owner's own deny
        list each time a container's guardrails are built, and the drift checks
        compare against the same derived list. Denies only — a provider can add
        a tool to the list, never take one off.

Order of precedence for a Claude Code agent: a subscription, then the managed
source, then the platform key, then nothing. A held key row decides for any
runtime (ruling 5, 2026-12-17): every turn asks the provider and its refusal is
never swallowed. The system agent never consults the provider.
"""
from __future__ import annotations

import asyncio
import contextvars
import importlib.util
import logging
import re
from typing import Callable, Dict, Optional, Protocol

logger = logging.getLogger(__name__)

# Generic marker the agent server reads from its container baseline.
MARKER_ENV = "TRINITY_MODEL_SOURCE"
MARKER_VALUE = "managed"
# The names the seam wrote for the source, so a container that leaves it can be
# cleaned without asking a provider (which may no longer be registered).
NAMES_ENV = "TRINITY_MODEL_SOURCE_ENV"

# Owned by the seam, per runtime (trinity-enterprise#1350): on the source the
# other payers' keys are written empty (``_BLANKED``) and the other payers'
# names that are not keys are removed (``_DROPPED``). One payer, fail closed.
_BLANKED = {
    "claude-code": ("ANTHROPIC_API_KEY",),
    "opencode": ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"),
}
# Removed for any runtime: no runtime writes another's name, so a pop is a no-op there.
_DROPPED = ("CLAUDE_CODE_OAUTH_TOKEN", "OPENCODE_DEFAULT_PROVIDER_BASE_URL")
_SEAM_OWNED = frozenset(
    {MARKER_ENV, NAMES_ENV, *_DROPPED, *(n for names in _BLANKED.values() for n in names)})

# Kept equal to `agent_service.helpers.CLAUDE_RUNTIME_NAMES` by a parity test;
# not imported, so this module stays a leaf.
_CLAUDE_RUNTIMES = frozenset({"claude-code", "claude"})
# The runtimes this module builds a source env for (an env path, not an offer).
_ENV_RUNTIMES = _CLAUDE_RUNTIMES | {"opencode"}
_SYSTEM_AGENT = "trinity-system"


class ModelSourceUnavailable(RuntimeError):
    """The provider could not say how this agent is paid, or refused. The
    caller stops rather than letting the agent start under a different payer.
    ``code`` is the provider's code for a named refusal, else
    ``model_source_unavailable``; the message is a sentence for a person."""

    def __init__(self, message: str, *, code: str = "model_source_unavailable"):
        self.code = code
        super().__init__(message)


class ModelSourceCreateRefused(Exception):
    """The provider refused a create: ``status_code``, ``code`` and a sentence
    for a person. Never carries key material."""

    def __init__(self, status_code: int, code: str, message: str):
        self.status_code, self.code, self.message = status_code, code, message
        super().__init__(message)


class ModelSourceProvider(Protocol):
    def agent_env(self, agent_name: str, runtime: str) -> Optional[Dict[str, str]]: ...

    def is_managed(self, agent_name: str) -> bool: ...

    def resolve_model(
        self, agent_name: str, requested: Optional[str], *, stored: bool, owner_tier: bool
    ) -> Optional[str]: ...

    def on_other_choice(self, agent_name: str) -> None: ...


_provider: Optional[ModelSourceProvider] = None


def register_provider(provider: ModelSourceProvider) -> None:
    """Register the provider. Idempotent (last wins)."""
    global _provider
    _provider = provider
    # E11 (backend half): a key shape only the provider knows is redacted here
    # too. The provider puts the same prefixes in the agent's baseline.
    prefixes = getattr(provider, "secret_prefixes", None)
    if prefixes is not None:
        try:
            from utils.credential_sanitizer import register_extra_secret_prefix
            for prefix in prefixes() or ():
                register_extra_secret_prefix(prefix)
        except Exception as e:  # noqa: BLE001
            logger.warning("[model_source_provider] secret prefixes not registered: %s",
                           type(e).__name__)
    logger.info("[model_source_provider] provider registered: %s", type(provider).__name__)


def clear_provider() -> None:
    """Drop the provider. Used by tests to restore the inert path."""
    global _provider
    _provider = None


def is_registered() -> bool:
    return _provider is not None


def _family(runtime: Optional[str]) -> str:
    value = (runtime or "claude-code").strip().lower() or "claude-code"
    return "claude-code" if value in _CLAUDE_RUNTIMES else value


def _eligible(agent_name: str, runtime: Optional[str]) -> bool:
    return (
        _provider is not None
        and _family(runtime) in _ENV_RUNTIMES
        and agent_name != _SYSTEM_AGENT
    )


def agent_env(agent_name: str, runtime: Optional[str]) -> Optional[Dict[str, str]]:
    """The full env a managed agent's container carries, or None.

    The provider's names plus the seam's own: an empty ``ANTHROPIC_API_KEY``,
    the marker, and the list of names written. Raises
    :class:`ModelSourceUnavailable` when the provider fails.
    """
    if not _eligible(agent_name, runtime):
        # Another runtime: the seam builds no env for it, so a held row is
        # asked and either refuses (its sentence) or fails closed (ruling 5).
        if not is_managed(agent_name, runtime):
            return None
    try:
        env = _provider.agent_env(agent_name, runtime or "claude-code")
    except Exception as e:  # noqa: BLE001
        named = _named(e)
        # Type and code only: an unnamed failure's message can carry key material.
        logger.error("[model_source_provider] agent_env failed for %s: %s%s",
                     agent_name, type(e).__name__, f" ({named[1]})" if named else "")
        if named:
            # The provider's named refusal: its sentence, which carries no key material.
            raise ModelSourceUnavailable(named[2], code=named[1]) from None
        raise ModelSourceUnavailable(
            f"The model source could not be read for agent {agent_name}") from None
    if env is None:
        return None
    if not _eligible(agent_name, runtime):
        raise ModelSourceUnavailable(
            f"The model source cannot start agent {agent_name} on its runtime")
    own = {str(k): str(v) for k, v in env.items() if k not in _SEAM_OWNED}
    for name in _BLANKED[_family(runtime)]:
        own[name] = ""
    own[MARKER_ENV] = MARKER_VALUE
    own[NAMES_ENV] = ",".join(sorted(k for k in own if k not in _SEAM_OWNED))
    return own


def is_managed(agent_name: str, runtime: Optional[str] = None) -> bool:
    """Is this agent paid through the managed source? False with no provider.
    Asked for any runtime: a held key row decides (ruling 5, 2026-12-17)."""
    if _provider is None or agent_name == _SYSTEM_AGENT:
        return False
    return bool(_provider.is_managed(agent_name))


def denied_tools(agent_name: str, runtime: Optional[str]) -> list:
    """The tools the source denies this agent, or [] (no provider, a provider
    without the hook, an agent not on the source, a runtime with no env path or the
    system agent). Raises :class:`ModelSourceUnavailable` when the provider fails."""
    if not _eligible(agent_name, runtime):
        return []
    hook = getattr(_provider, "denied_tools", None)
    if hook is None:
        return []
    try:
        tools = hook(agent_name) or []
    except Exception as e:  # noqa: BLE001
        logger.error("[model_source_provider] denied_tools failed for %s: %s",
                     agent_name, type(e).__name__)
        raise ModelSourceUnavailable(
            f"The model source could not be read for agent {agent_name}") from None
    return list(dict.fromkeys(t for t in tools if isinstance(t, str) and t))


def container_guardrails(agent_name: str, runtime: Optional[str], stored):
    """The guardrails a container is built with: the owner's stored config with
    the source's denied tools added to its ``disallowed_tools`` (owner's first).
    Returns ``stored`` itself when the source denies nothing, so with no
    provider every caller builds exactly what it built before."""
    extra = denied_tools(agent_name, runtime)
    if not extra:
        return stored
    cfg = dict(stored) if isinstance(stored, dict) else {}
    raw = cfg.get("disallowed_tools")
    own = [t for t in raw if isinstance(t, str)] if isinstance(raw, list) else []
    cfg["disallowed_tools"] = own + [t for t in extra if t not in own]
    return cfg


NOT_LOADED_CODE = "model_source_not_loaded"
# True whichever program asked: a script run beside the backend, or the
# backend itself when its startup failed to load the edition.
NOT_LOADED_SENTENCE = (
    "This agent was not rebuilt. The program that tried to rebuild it has not "
    "loaded the agent's model source, and rebuilding without it would cut the "
    "agent off from its models. Restart the agent from Trinity. If Trinity "
    "itself shows this message, restart Trinity's backend first.")


def _edition_present() -> bool:
    """Is the private edition package importable in this process? Its
    registration registers a provider, so present-and-unregistered means the
    process never ran the app's startup (a standalone script)."""
    try:
        return importlib.util.find_spec("enterprise.backend") is not None
    except (ImportError, ValueError):
        return False


def require_provider(agent_name: str, runtime: Optional[str], env_vars: Dict[str, str], *,
                     rebuilding: bool = False) -> None:
    """Refuse to build a container env that would drop the source only
    because no provider is registered (abilityai/trinity-enterprise#1893).

    "No provider" reads as "left the source" when the edition is absent. When
    the edition IS present, no provider means this process never ran the
    app's startup, so the answer is unknown, not "left". Raises
    :class:`ModelSourceUnavailable` before anything is stopped when the env
    still carries the source (a recreate), or, for a rebuild from nothing with
    no old env to read, on a runtime other than Claude Code that the seam
    carries. A no-op with a provider registered, without the edition, and for
    the system agent."""
    if _provider is not None or agent_name == _SYSTEM_AGENT or not _edition_present():
        return
    family = _family(runtime)
    if has_leftover(env_vars) or (
            rebuilding and family in _ENV_RUNTIMES and family not in _CLAUDE_RUNTIMES):
        logger.error("[model_source_provider] refused a container env for %s: "
                     "no provider registered in this process", agent_name)
        raise ModelSourceUnavailable(
            NOT_LOADED_SENTENCE,
            code=NOT_LOADED_CODE)


def has_leftover(env: Dict[str, str]) -> bool:
    """Does a container env still carry what the seam wrote for the source?"""
    return MARKER_ENV in env or NAMES_ENV in env


def clear_env(env_vars: Dict[str, str]) -> None:
    """Remove what the seam wrote for the source. A no-op when it wrote nothing.
    The empty payer keys it wrote go too (trinity-enterprise#1350); a payer key
    with a value is never removed here."""
    leftover = has_leftover(env_vars)
    names = env_vars.pop(NAMES_ENV, None)
    env_vars.pop(MARKER_ENV, None)
    for name in (names or "").split(","):
        if name and name not in _SEAM_OWNED:
            env_vars.pop(name, None)
    if leftover:
        for name in {n for names in _BLANKED.values() for n in names}:
            if env_vars.get(name) == "":
                env_vars.pop(name)


def apply_env(env_vars: Dict[str, str], managed: Dict[str, str]) -> None:
    """Point a container env at the source: drop what an earlier application
    left, drop the OAuth token, then write ``managed`` (from :func:`agent_env`)."""
    clear_env(env_vars)
    for name in _DROPPED:
        env_vars.pop(name, None)
    env_vars.update(managed)


def env_matches(env: Dict[str, str], managed: Dict[str, str]) -> bool:
    """Does a running container's env already carry exactly ``managed``?"""
    if any(env.get(name) for name in _DROPPED):
        return False
    # ``managed`` carries NAMES_ENV, so a name an earlier application wrote and
    # this one no longer writes is drift too.
    return all(env.get(k) == v for k, v in managed.items())


def would_manage(agent_name: str, runtime: Optional[str], request) -> bool:
    """Would a create of this agent start it on the source (trinity-enterprise#1350)?
    Sync and DB-only; the provider's own predicate, the one its
    ``prepare_create`` decides by. False with no provider, a provider without
    the hook, the system agent, a runtime the seam has no env path for, or a
    provider that fails (the create then goes on as today, and its own
    ``prepare_create`` call states any refusal)."""
    if not _eligible(agent_name, runtime):
        return False
    hook = getattr(_provider, "would_manage", None)
    if hook is None:
        return False
    try:
        return bool(hook(agent_name, runtime or "claude-code", request))
    except Exception as e:  # noqa: BLE001
        logger.warning("[model_source_provider] would_manage failed for %s: %s",
                       agent_name, type(e).__name__)
        return False


async def prepare_create(agent_name: str, runtime: Optional[str], request) -> bool:
    """Decide, before a create builds the container env, whether the new agent
    starts on the source. False (and the provider is not asked) with no
    provider, a provider without the hook or the system agent; any runtime
    is asked, since the provider decides which runtimes are offered. Passes on
    the provider's own :class:`ModelSourceCreateRefused` (or a subclass) for a
    named refusal and raises :class:`ModelSourceUnavailable` for any other failure."""
    # Any runtime reaches the provider, which holds the runtime rule: a create
    # naming the source on a runtime it is not offered to is refused there.
    if _provider is None or agent_name == _SYSTEM_AGENT:
        return False
    hook = getattr(_provider, "prepare_create", None)
    if hook is None:
        return False
    try:
        prepared = bool(await hook(agent_name, runtime or "claude-code", request))
    except ModelSourceCreateRefused:
        # The provider's named refusal, built by the provider in its own
        # words: passed on as raised, never rebuilt from an exception here.
        raise
    except Exception as e:  # noqa: BLE001
        # Type only: the message can carry key material.
        logger.error("[model_source_provider] prepare_create failed for %s: %s",
                     agent_name, type(e).__name__)
        raise ModelSourceUnavailable(
            f"The model source could not be prepared for agent {agent_name}") from None
    if prepared and not _eligible(agent_name, runtime):
        # No env is built here for this runtime: undo and stop, never start it
        # under a different payer.
        abandon_create(agent_name)
        raise ModelSourceUnavailable(
            f"The model source could not be prepared for agent {agent_name}")
    return prepared


def _named(e: Exception):
    """A provider's named refusal as (status_code, code, message), else None."""
    status, code, message = (getattr(e, "status_code", None), getattr(e, "code", None),
                             getattr(e, "message", None))
    if isinstance(status, int) and isinstance(code, str) and isinstance(message, str):
        return status, code, message
    return None


def abandon_create(agent_name: str) -> None:
    """A create the provider prepared failed. Logged, never raised: the
    rollback that calls this must go on."""
    hook = getattr(_provider, "abandon_create", None) if _provider is not None else None
    if hook is None:
        return
    try:
        hook(agent_name)
    except Exception as e:  # noqa: BLE001
        logger.error("[model_source_provider] abandon_create failed for %s: %s",
                     agent_name, type(e).__name__)


# --------------------------------------------------------------------------- #
# Which model a turn runs on (checkpoint 2)
# --------------------------------------------------------------------------- #
def _shown(value: str) -> str:
    """Bounded before it reaches the provider or an error body (#2796's cut)."""
    return value if len(value) <= 64 else value[:64] + "…"


# abilityai/trinity-enterprise#1893: an agent on the source whose running
# container lost the source's names. Said to the owner; names no model and no
# provider prefix.
SOURCE_NOT_IN_CONTAINER = (
    "This agent lost its connection to the included models after an update. "
    "Restart the agent to fix it.")


def _read_container_env(agent_name: str) -> Optional[Dict[str, str]]:
    """The running container's env, or None when it cannot be read (no
    container, Docker unreadable). Never raises."""
    try:
        from services.docker_service import get_agent_container

        container = get_agent_container(agent_name)
        if container is None:
            return None
        pairs = (container.attrs.get("Config") or {}).get("Env") or []
        return dict(p.split("=", 1) for p in pairs if "=" in p)
    except Exception as e:  # noqa: BLE001
        logger.warning("[model_source_provider] container env unreadable for %s: %s",
                       agent_name, type(e).__name__)
        return None


# Injected so tests (and the module's leaf status) never need Docker.
container_env_reader: Callable[[str], Optional[Dict[str, str]]] = _read_container_env


def _source_not_in_container_error():
    from services.model_catalog import InvalidModelError

    class _Refusal(InvalidModelError):
        """``str()`` is the owner's sentence (a chat route's 422 detail);
        ``row_text`` is the tagged text a refused run stores, so the provider's
        words for an unknown code never replace it."""
        code = "source_not_in_container"
        row_text = f"{REFUSED_TAG} {SOURCE_NOT_IN_CONTAINER}"

    return _Refusal(SOURCE_NOT_IN_CONTAINER)


def _restart_carries_source(agent_name: str, runtime: Optional[str]) -> bool:
    """Would a restart build this agent a container on the source? Only then
    can "Restart the agent" fix a container that lacks it. A runtime the seam
    has no env path for never carries it; a Claude Code agent with a
    subscription is built on the subscription (it comes first). Fails closed
    (False: the turn goes on as before this check existed)."""
    family = _family(runtime)
    if family not in _ENV_RUNTIMES:
        return False
    if family not in _CLAUDE_RUNTIMES:
        return True
    try:
        from database import db

        return db.get_agent_subscription_id(agent_name) is None
    except Exception as e:  # noqa: BLE001
        logger.warning("[model_source_provider] subscription unreadable for %s: %s",
                       agent_name, type(e).__name__)
        return False


# Injected so tests decide it without a database.
restart_carries_source: Callable[[str, Optional[str]], bool] = _restart_carries_source

# Agents a route already checked in this request's context, so the run it
# dispatches (same context) does not read the container again. Consumed by the
# run's check: a long-lived loop that dispatches many runs never inherits one.
_turn_checked: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "model_source_turn_checked", default=frozenset())


async def check_turn(agent_name: str, runtime: Optional[str], *, dispatching: bool = False) -> None:
    """Refuse a turn of an agent on the source whose running container does
    not carry the source: its runtime would get a bare level as its model
    (abilityai/trinity-enterprise#1893).

    No read for an agent off the source or one a restart would not put back on
    it. At most one read per turn: a route's check (``dispatching=False``)
    marks the agent in its context, and the run it dispatches
    (``dispatching=True``) takes the mark instead of reading again. The read
    runs in a worker thread, never on the event loop. A container that cannot
    be read lets the turn go on (today's error).
    """
    if not is_managed(agent_name, runtime):
        return
    checked = _turn_checked.get()
    if agent_name in checked:
        if dispatching:
            _turn_checked.set(checked - {agent_name})
        return
    if not restart_carries_source(agent_name, runtime):
        return
    env = await asyncio.to_thread(container_env_reader, agent_name)
    if env is not None and env.get(MARKER_ENV) != MARKER_VALUE:
        logger.warning("[model_source_provider] %s is on the source but its container "
                       "does not carry it", agent_name)
        _tell_provider_source_lost(agent_name)
        raise _source_not_in_container_error()
    if not dispatching:
        _turn_checked.set(checked | {agent_name})


def _tell_provider_source_lost(agent_name: str) -> None:
    """Tell the provider a turn was refused because the container lost the
    source, so it can put it back (optional hook). Never raises: the refusal
    stands whatever the provider does."""
    hook = getattr(_provider, "source_not_in_container", None) if _provider is not None else None
    if hook is None:
        return
    try:
        hook(agent_name)
    except Exception as e:  # noqa: BLE001
        logger.error("[model_source_provider] source_not_in_container failed for %s: %s",
                     agent_name, type(e).__name__)


def _resolve(agent_name: str, requested: Optional[str], *, stored: bool,
             owner_tier: bool = False) -> Optional[str]:
    """The provider's answer for an agent on the source. ``InvalidModelError``
    passes through; any other failure is logged and refused in a sentence: a
    held key row decides (ruling 5, 2026-12-17), never today's path. Reads no
    container: a turn's container check is :func:`check_turn`, so a settings
    read of the agent's model never touches Docker."""
    from services.model_catalog import InvalidModelError

    try:
        model = _provider.resolve_model(agent_name, requested, stored=stored, owner_tier=owner_tier)
    except InvalidModelError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("[model_source_provider] resolve_model failed for %s: %s",
                       agent_name, type(e).__name__)
        raise InvalidModelError(
            "The model source could not be read for this agent. Try again later.") from None
    return model


def _is_owner_tier(owner_tier: Optional[Callable[[], bool]]) -> bool:
    """Fails closed: a caller not named, or a tier that cannot be read, is not
    the owner's."""
    try:
        return owner_tier is not None and owner_tier() is True
    except Exception as e:  # noqa: BLE001
        logger.warning("[model_source_provider] the caller's tier could not be read: %s",
                       type(e).__name__)
        return False


def validate_dispatch(agent_name: str, raw: Optional[str], runtime: Optional[str], *,
                      owner_tier: Optional[Callable[[], bool]] = None) -> Optional[str]:
    """The dispatch gate for a model named on an interactive request.

    With no provider, or for an agent not on the source, this is exactly
    ``model_catalog.validate_dispatch_model``. For an agent on the source the
    provider answers every value, blank included (ruling 5, 2026-12-17): a
    level, or ``InvalidModelError`` with its sentence — a failing provider
    refuses too.

    ``owner_tier`` answers whether the caller is the agent's owner or an admin
    as a person. The provider refuses anyone else a level dearer than the
    agent's own. Asked only for an agent on the source and a named value, so
    every other turn does no extra read.
    """
    from services.model_catalog import validate_dispatch_model

    if not is_managed(agent_name, runtime):
        return validate_dispatch_model(raw, runtime=runtime)
    model = (raw or "").strip() or None
    if not model:
        return _resolve(agent_name, None, stored=False)
    return _resolve(agent_name, _shown(model), stored=False, owner_tier=_is_owner_tier(owner_tier))


def stored_pin_model(agent_name: str, runtime: Optional[str], model: Optional[str]) -> Optional[str]:
    """A model read from a saved pin (schedule, loop, reminder) for one turn.

    Unchanged with no provider or off the source. On the source the provider
    answers for every turn, blank included: a level is kept, a model runs at
    the agent's level, a refusal raises (ruling 5, 2026-12-17: never swallowed).
    """
    if not is_managed(agent_name, runtime):
        return model
    return _resolve(agent_name, model, stored=True)


def managed_default_model(agent_name: str, runtime: Optional[str], stored: Optional[str]) -> Optional[str]:
    """The model a turn naming none runs on for an agent on the source, from the
    agent's stored default; None when the agent is not on it (or the provider
    gave no answer), so the resolver goes on as today."""
    if not is_managed(agent_name, runtime):
        return None
    return _resolve(agent_name, stored, stored=True)


def on_other_choice(agent_name: str) -> None:
    """The agent was given another way to pay. Tell the provider; a failure is
    logged, never raised: the other choice already wins by precedence."""
    if _provider is None:
        return
    try:
        _provider.on_other_choice(agent_name)
    except Exception as e:  # noqa: BLE001
        logger.error("[model_source_provider] on_other_choice failed for %s: %s",
                     agent_name, type(e).__name__)


# --------------------------------------------------------------------------- #
# A refusal of the source, on the backend (checkpoint 5)
# --------------------------------------------------------------------------- #
# The agent answers 400 typed `model_source_refused` with the message
# "Model source refused the call (<status>, <code>): <sentence>" (status and
# code are "-" when absent). The callback and pull paths carry only that text,
# so it is the one contract all four paths read. The row stores
# "[model_source_refused] <sentence>", where the sentence is the provider's,
# written at once for every code (ruling T-9), or the source's own sentence.
REFUSED_TAG = "[model_source_refused]"
_REFUSAL_RE = re.compile(
    r"^\s*(?:\[[a-z_]+\]\s*)?Model source refused the call"
    r"(?:\s*\((\d{3}|-),\s*([a-z0-9_]{1,64}|-)\))?:\s*(.*)\Z",
    re.IGNORECASE | re.DOTALL,
)
_SENTENCE_MAX = 500


def parse_refusal(text: Optional[str]) -> Optional[Dict[str, object]]:
    """``{source_status, source_code, message}`` from the agent's refusal text,
    or None when the text is not one. A stored (tagged) text is not re-parsed."""
    if not text:
        return None
    match = _REFUSAL_RE.match(text)
    if not match:
        return None
    status, code, message = match.group(1), match.group(2), match.group(3)
    return {
        "source_status": int(status) if status and status != "-" else None,
        "source_code": code if code and code != "-" else None,
        "message": message.strip()[:_SENTENCE_MAX],
    }


def refusal_row_text(agent_name: str, text: str) -> str:
    """The error text a refused run stores: the tag, then the provider's words
    (or the source's sentence). Idempotent on an already-tagged text."""
    stripped = (text or "").lstrip()
    if stripped.lower().startswith(REFUSED_TAG):
        return stripped
    refusal = parse_refusal(text) or {"source_status": None, "source_code": None,
                                       "message": stripped[:_SENTENCE_MAX]}
    sentence = None
    describe = getattr(_provider, "describe_refusal", None) if _provider is not None else None
    if describe is not None:
        try:
            sentence = describe(agent_name, dict(refusal))
        except Exception as e:  # noqa: BLE001 — words are never worth a failed terminal
            logger.warning("[model_source_provider] describe_refusal failed for %s: %s",
                           agent_name, type(e).__name__)
            sentence = None
    if not isinstance(sentence, str) or not sentence.strip():
        sentence = str(refusal.get("message") or "")
    return f"{REFUSED_TAG} {sentence.strip()[:_SENTENCE_MAX]}".strip()


def refusal_sentence(text: str) -> str:
    """A stored text without its tag, for an answer to a caller."""
    stripped = (text or "").lstrip()
    if stripped.lower().startswith(REFUSED_TAG):
        return stripped[len(REFUSED_TAG):].strip()
    return stripped
