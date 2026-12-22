"""The runtimes a new agent can be created on, and what each one needs.

One place answers three questions for every create path (UI, API, MCP, a
system manifest): which runtime a create with none chosen gets, what a runtime
needs before it can run a turn, and whether this instance has it.

Precedence for a new agent's runtime: the template's own `runtime:` block, then
the runtime the request names, then the instance default, then Claude Code.

Only OpenCode is refused at create, and only when the platform is the one
expected to supply the credential (the request or the instance default chose
it). A template that declares its own runtime carries its own credentials, so
its create is left as it was.
"""
import asyncio
import logging
from typing import Callable, Dict, List, Optional

from fastapi import HTTPException

from database import db
from models import AgentConfig
from services import model_source_provider
from services.settings_service import (
    get_anthropic_api_key,
    get_gemini_api_key,
    settings_service,
)

logger = logging.getLogger(__name__)

DEFAULT_AGENT_RUNTIME_KEY = "default_agent_runtime"

#: An instance-default answer a registered module derives at read time
#: (trinity-enterprise#1350), asked only when no admin row is stored. Never
#: written anywhere; None registered (the open-source default) changes nothing.
_default_runtime_provider: Optional[Callable[[], Optional[str]]] = None

#: What a create with no runtime named gets when no admin has chosen one.
FALLBACK_RUNTIME = "claude-code"

#: The model an OpenCode agent runs when nothing names one. Mirrors
#: `agent_server/services/opencode_runtime.py::DEFAULT_OPENCODE_MODEL`; the
#: backend cannot import the base image, so the two are a parity pair.
OPENCODE_IMAGE_DEFAULT_MODEL = "anthropic/claude-sonnet-5"

#: Other spellings a template or a request may use for the same runtime.
_ALIASES = {"claude": "claude-code", "gemini": "gemini-cli"}

_SETTINGS_KEYS = "Settings › Integrations › API Keys"
_SETTINGS_OPENCODE = "Settings › Integrations › OpenCode provider"

#: id, the name a person reads, and what the runtime needs to run a turn.
RUNTIMES = (
    ("claude-code", "Claude Code",
     "A Claude subscription or an Anthropic API key."),
    ("opencode", "OpenCode",
     "A model provider: an OpenRouter key, an Anthropic API key, or a local Ollama address."),
    ("codex", "Codex",
     "The agent's own OpenAI sign-in or key, added to its credentials after it is created."),
    ("gemini-cli", "Gemini CLI",
     "A Gemini API key."),
)
RUNTIME_IDS = tuple(r[0] for r in RUNTIMES)


def canonical(runtime: Optional[str]) -> Optional[str]:
    """The id this module lists a runtime under, or None for an unknown one."""
    value = (runtime or "").strip().lower()
    value = _ALIASES.get(value, value)
    return value if value in RUNTIME_IDS else None


def register_default_runtime_provider(provider: Callable[[], Optional[str]]) -> None:
    """Register a derived instance default (trinity-enterprise#1350). Last wins."""
    global _default_runtime_provider
    _default_runtime_provider = provider


def clear_default_runtime_provider() -> None:
    """Drop it. Used by tests to restore the open-source default."""
    global _default_runtime_provider
    _default_runtime_provider = None


def _derived_default() -> Optional[str]:
    """The registered provider's runtime, or None: no provider, no answer, an
    unknown runtime, or a failure (logged) all leave the public default."""
    if _default_runtime_provider is None:
        return None
    try:
        return canonical(_default_runtime_provider())
    except Exception as e:  # noqa: BLE001 — an unreadable answer is no answer, never a 500
        logger.warning("[runtime_catalog] default runtime provider failed: %s", type(e).__name__)
        return None


async def warm_derived_default() -> None:
    """Ask the registered provider off the event loop, so a create's own
    synchronous reads find an answer it may have had to fetch
    (trinity-enterprise#1350). Nothing is asked with no provider."""
    if _default_runtime_provider is not None:
        await asyncio.to_thread(_derived_default)


def get_default_runtime(*, derived: bool = True) -> str:
    """The instance default for new agents: the admin's stored row, then a
    registered provider's derived answer, then Claude Code. A stored value
    this build does not know (written past the route, or left by a newer
    build) reads as no row, so a bad row can never choose a runtime.
    ``derived=False`` skips the provider's answer (a ghost agent's create,
    ent#1350: it gets what it got before the hook existed)."""
    return (canonical(db.get_setting_value(DEFAULT_AGENT_RUNTIME_KEY, None))
            or (_derived_default() if derived else None) or FALLBACK_RUNTIME)


def set_default_runtime(runtime: str) -> str:
    """Store the instance default. Raises ValueError for an unknown runtime."""
    value = canonical(runtime)
    if value is None:
        raise ValueError(f"Unknown runtime {runtime!r}. Supported runtimes: {list(RUNTIME_IDS)}.")
    db.set_setting(DEFAULT_AGENT_RUNTIME_KEY, value)
    return value


def opencode_model(requested: Optional[str] = None) -> str:
    """The model an OpenCode agent created now would run: the one asked for,
    else the instance's OpenCode default, else the image's own."""
    return (
        (requested or "").strip()
        or settings_service.get_platform_default_model("opencode")
        or OPENCODE_IMAGE_DEFAULT_MODEL
    )


def _opencode_gap(model: str) -> Optional[Dict[str, str]]:
    """What the platform is missing for `model`'s provider, or None.

    `ollama/…` always has an address to try (the agent falls back to its
    container gateway), and any other provider is configured in the agent's
    own credentials, so neither is the platform's to refuse.
    """
    provider = model.split("/", 1)[0].lower()
    if provider == "openrouter" and not settings_service.get_openrouter_api_key():
        return {
            "reason": f"OpenCode would run '{model}', and this instance has no OpenRouter key.",
            "fix": f"An admin adds the OpenRouter key under {_SETTINGS_OPENCODE}.",
        }
    if provider == "anthropic" and not get_anthropic_api_key():
        return {
            "reason": f"OpenCode would run '{model}', and this instance has no Anthropic API key.",
            "fix": (
                f"An admin adds an Anthropic API key under {_SETTINGS_KEYS}, or sets an OpenCode "
                f"default model on another provider under {_SETTINGS_OPENCODE}."
            ),
        }
    return None


def claude_ready() -> bool:
    """A Claude subscription or a platform Anthropic key is there."""
    return bool(get_anthropic_api_key()) or db.has_any_subscription()


def model_source() -> Optional[str]:
    """What new agents on this instance can think with: "claude",
    "openrouter", "local", "included", or None (trinity-enterprise#1388).

    A source other than Claude counts only once new agents default to the
    runtime that runs on it. A key saved while the default is still Claude Code
    leaves the next agent idle, so it does not finish setup. An address the
    agent would have to guess (`ollama/…` with none saved) does not count.

    "included" (trinity-enterprise#1350): the managed model source would pay
    for a plain create on the default runtime, asked through the predicate the
    create itself asks.
    """
    if claude_ready():
        return "claude"
    if get_default_runtime() != "opencode":
        return None
    if _included():
        return "included"
    provider = opencode_model().split("/", 1)[0].lower()
    if provider == "openrouter" and settings_service.get_openrouter_api_key():
        return "openrouter"
    if provider == "ollama" and settings_service.get_opencode_default_provider_base_url():
        return "local"
    return None


def _gap(runtime: str, model: Optional[str] = None) -> Optional[Dict[str, str]]:
    if runtime == "opencode":
        return _opencode_gap(opencode_model(model))
    if runtime == "claude-code":
        if not claude_ready():
            return {
                "reason": "This instance has no Claude subscription and no Anthropic API key.",
                "fix": f"An admin adds one under {_SETTINGS_KEYS} or Settings › Integrations › Subscriptions.",
            }
    if runtime == "gemini-cli" and not get_gemini_api_key():
        return {
            "reason": "This instance has no Gemini API key.",
            "fix": f"An admin adds the Gemini key under {_SETTINGS_KEYS}.",
        }
    return None


#: What an OpenCode agent needs where the managed model source pays for it.
_INCLUDED = "Nothing to add. It runs on the models included with this instance."


def _included() -> bool:
    """Would a plain OpenCode create run on the managed model source
    (trinity-enterprise#1350)? The question the create asks, with the request a
    create naming only the runtime carries. False with no provider."""
    return model_source_provider.would_manage(
        "new-agent", "opencode", AgentConfig(name="new-agent", runtime="opencode"))


def list_runtimes() -> List[Dict]:
    """Every runtime with what it needs and whether this instance has it.
    Carries no key, masked or otherwise."""
    default = get_default_runtime()
    included = _included()
    rows = []
    for runtime_id, label, needs in RUNTIMES:
        paid = included and runtime_id == "opencode"
        gap = None if paid else _gap(runtime_id)
        row = {
            "id": runtime_id,
            "label": label,
            "needs": _INCLUDED if paid else needs,
            "available": gap is None,
            "reason": gap["reason"] if gap else None,
            "fix": gap["fix"] if gap else None,
            "is_default": runtime_id == default,
            # A create is refused only for OpenCode; the others are created and
            # say what is missing on their first turn, as before.
            "refused_when_unavailable": runtime_id == "opencode",
        }
        if runtime_id == "opencode":
            # No one model to name there: the source picks it.
            row["model"] = None if paid else opencode_model()
        rows.append(row)
    return rows


def require_ready(runtime: Optional[str], model: Optional[str] = None, *, managed: bool = False) -> None:
    """Refuse (400) an OpenCode create the platform cannot supply a provider
    for. Never changes the runtime: an agent asked to run on OpenCode is not
    quietly created on Claude Code. ``managed``: the create will run on the
    managed model source (trinity-enterprise#1350), which is its provider, so
    there is no gap to refuse."""
    if canonical(runtime) != "opencode" or managed:
        return
    gap = _opencode_gap(opencode_model(model))
    if gap is None:
        return
    message = f"{gap['reason']} {gap['fix']} Nothing was created."
    raise HTTPException(
        status_code=400,
        detail={
            "code": "runtime_not_configured",
            "runtime": "opencode",
            "message": message,
            # The create dialog shows a structured refusal's `error` text.
            "error": message,
            "fix": gap["fix"],
        },
    )
