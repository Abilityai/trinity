"""Check and save the instance's model source when it is not Claude
(abilityai/trinity-enterprise#1388).

First-run setup can be finished with any one working model source. Claude has
its own routes; this is the other two, both run by OpenCode agents: an
OpenRouter key, and a local or other OpenAI-compatible endpoint. The source is
asked first and saved only when it answered and has the model, so setup never
ends on a source that does not work.

Every refusal is operator copy, shown as-is by the setup step: it names the
problem and the fix, and never carries a key or anything the endpoint returned.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from typing import Optional
from urllib.parse import urlsplit

import httpx

from database import db
from services import docker_service, platform_keys_service, runtime_catalog
from services.settings_service import (
    OPENCODE_BASE_URL_SETTING,
    PLATFORM_DEFAULT_MODEL_OPENCODE_KEY,
    set_secret_setting,
)

# For each whole step (the name lookup, one model list), not per read. A check is
# two steps at most, so its answer arrives before the browser gives up at 30 s.
CHECK_TIMEOUT_SECONDS = 10.0
MAX_BODY_BYTES = 8 * 1024 * 1024

_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_MODEL_RE = re.compile(r"[^\s/][^\s]*")


class ModelSourceRefused(ValueError):
    """The source was not saved. `field` is the input the reason belongs to."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


class _BadBody(Exception):
    pass


def _bare_model(raw: str, prefix: str, example: str) -> str:
    """The id the provider knows the model by, without OpenCode's own prefix."""
    model = (raw or "").strip()
    if model.startswith(f"{prefix}/"):
        model = model[len(prefix) + 1:]
    if not _MODEL_RE.fullmatch(model):
        raise ModelSourceRefused("model", f"Name the model agents should run, for example '{example}'.")
    return model


async def _model_ids(url: str) -> tuple[int, set]:
    """`(status, ids)` of an OpenAI-style model list. Redirects are not followed.
    Raises TimeoutError when the whole answer takes longer than the limit."""
    async with asyncio.timeout(CHECK_TIMEOUT_SECONDS), httpx.AsyncClient(timeout=CHECK_TIMEOUT_SECONDS, follow_redirects=False) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                return resp.status_code, set()
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    raise _BadBody()
    try:
        rows = json.loads(bytes(body))["data"]
        return 200, {row["id"] for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)}
    except (ValueError, KeyError, TypeError) as exc:
        raise _BadBody() from exc


# --- OpenRouter --------------------------------------------------------------

async def _check_openrouter(key: str, model: str) -> None:
    result = await platform_keys_service.check_openrouter_key(key)
    if not result.get("valid"):
        raise ModelSourceRefused("api_key", result.get("error") or "OpenRouter did not accept this key.")
    try:
        status, ids = await _model_ids(_OPENROUTER_MODELS_URL)
    except (httpx.HTTPError, TimeoutError, _BadBody):
        status, ids = 0, set()
    if status != 200 or not ids:
        raise ModelSourceRefused(
            "model", "The key works, but OpenRouter's model list couldn't be read. Try again in a moment.")
    # `:free`, `:nitro` and the like are routing variants of a listed model.
    if model not in ids and model.split(":", 1)[0] not in ids:
        raise ModelSourceRefused(
            "model", f"OpenRouter has no model '{model}'. Copy the model's id from openrouter.ai/models.")


# --- a local or other OpenAI-compatible endpoint ------------------------------

def endpoint_root(raw: str, example: str = "http://192.168.1.20:11434") -> str:
    """The address as it is saved: scheme, host and path, nothing else. Also the
    check for an OpenCode agent owner's own provider address
    (`agent_opencode_provider_service`, trinity-enterprise#1385). ``example``
    is the address a refusal shows."""
    value = (raw or "").strip().rstrip("/")
    try:
        parts = urlsplit(value)
        host, _ = parts.hostname, parts.port
    except ValueError:
        host, parts = None, None
    if not host or parts.scheme not in ("http", "https") or re.search(r"\s", value):
        raise ModelSourceRefused("base_url", f"Write the full address with http:// or https://, for example {example}.")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ModelSourceRefused(
            "base_url", f"Write only the address, with no sign-in details or parameters in it, for example {example}.")
    return value


async def _refuse_unusable_host(root: str) -> None:
    """Loopback names the container itself, never the person's machine, and
    link-local is where cloud hosts serve their credentials. A private address
    is allowed: that is where a local model lives."""
    parts = urlsplit(root)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            infos = await asyncio.get_running_loop().getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except TimeoutError:  # before OSError, its parent
        raise ModelSourceRefused(
            "base_url", f"The name '{parts.hostname}' couldn't be looked up in time. Try again in a moment, "
                        "or use the machine's IP address.")
    except (OSError, UnicodeError):
        raise ModelSourceRefused(
            "base_url", f"The name '{parts.hostname}' couldn't be found from the Trinity server. "
                        "Check it, or use the machine's IP address.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_loopback or ip.is_unspecified:
            raise ModelSourceRefused(
                "base_url", "Agents run in containers, where localhost is the container itself. Use the "
                            "address of the machine the model runs on, for example http://192.168.1.20:11434.")
        if ip.is_link_local or ip.is_multicast:
            raise ModelSourceRefused("base_url", "That address can't be used for a model. Use the machine's own IP address.")


async def _check_local(root: str, model: str) -> None:
    await _refuse_unusable_host(root)
    # The agent side appends /v1 the same way (opencode_provider.normalize_base_url).
    api = root if root.endswith("/v1") else f"{root}/v1"
    try:
        status, ids = await _model_ids(f"{api}/models")
    except (httpx.TimeoutException, TimeoutError):
        raise ModelSourceRefused(
            "base_url", "Nothing answered at that address in time. Check that the model server is running "
                        "and that a firewall doesn't block it.")
    except httpx.HTTPError:
        raise ModelSourceRefused(
            "base_url", "Couldn't connect to that address from the Trinity server. Check the address and port, and "
                        "that the model server accepts connections from other machines (for Ollama, OLLAMA_HOST=0.0.0.0).")
    except _BadBody:
        status, ids = -1, set()
    if status in (401, 403):
        raise ModelSourceRefused(
            "base_url", "That endpoint asks for a key, and setup can only use one that doesn't. Use an OpenRouter key instead, "
                        "or finish setup another way.")
    if status != 200:
        raise ModelSourceRefused(
            "base_url", "Something answered at that address, but not an OpenAI-compatible model server. "
                        "Use the server's base address, for example http://192.168.1.20:11434.")
    # Ollama lists an untagged pull as `name:latest`.
    if model not in ids and f"{model}:latest" not in ids:
        raise ModelSourceRefused(
            "model", f"That server has no model '{model}'. Check the name, or load it there first "
                     f"(for Ollama, 'ollama pull {model}').")


# --- check, then save --------------------------------------------------------

def _save(model: str, *, api_key: Optional[str] = None, base_url: Optional[str] = None) -> dict:
    if api_key is not None:
        set_secret_setting("openrouter_api_key", api_key)
    if base_url is not None:
        db.set_setting(OPENCODE_BASE_URL_SETTING, base_url)
    db.set_setting(PLATFORM_DEFAULT_MODEL_OPENCODE_KEY, model)
    # Last, so a save that stopped half-way never reads as a working source.
    # Where Claude already works the default stays the admin's own choice.
    changed = False
    if not runtime_catalog.claude_ready() and runtime_catalog.get_default_runtime() != "opencode":
        runtime_catalog.set_default_runtime("opencode")
        changed = True
    return {
        "model": model,
        "default_runtime": runtime_catalog.get_default_runtime(),
        "default_runtime_changed": changed,
        "model_source": runtime_catalog.model_source(),
        "opencode_agents": _existing_opencode_agents(),
    }


def _existing_opencode_agents() -> Optional[int]:
    """How many agents already run on OpenCode, or None when Docker cannot say.

    The default model saved above is read on every turn that names no model
    of its own, so these agents move to it. The key or address reaches a
    container only when it is created or recreated, and a stop and start
    recreates one whose values differ (`check_opencode_provider_env_matches`).
    Until then they ask for the new model with the old settings. The answer
    carries the count so the person who saved is told. Stopped agents count.
    """
    try:
        runtimes = docker_service.agent_container_runtimes()
    except Exception:  # noqa: BLE001 — a count for a notice; the save already happened
        return None
    if runtimes is None:
        return None
    return sum(1 for runtime in runtimes.values() if runtime == "opencode")


async def connect_openrouter(api_key: str, model: str) -> dict:
    key = (api_key or "").strip()
    if not key or re.search(r"\s", key):
        raise ModelSourceRefused("api_key", "Paste the whole OpenRouter key, with no spaces in it. Copy it from openrouter.ai/keys.")
    bare = _bare_model(model, "openrouter", "anthropic/claude-sonnet-5")
    await _check_openrouter(key, bare)
    return await asyncio.to_thread(_save, f"openrouter/{bare}", api_key=key)


async def connect_local(base_url: str, model: str) -> dict:
    root = endpoint_root(base_url)
    bare = _bare_model(model, "ollama", "qwen3.6:27b")
    await _check_local(root, bare)
    return await asyncio.to_thread(_save, f"ollama/{bare}", base_url=root)
