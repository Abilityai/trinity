"""Add-on surface (ADDON-001): the manifest registry and the allowlisted proxy.

An add-on is a companion service an operator runs beside Trinity. It is
installed by dropping a JSON manifest into `TRINITY_ADDONS_DIR` (default
`/etc/trinity/addons.d`, a read-only bind mount); there is no API that
registers one, so the trust root is whoever can write that host directory.

The add-on supplies DATA and Trinity draws it: panels are canvas blocks, the
settings form is rendered from a declared JSON-Schema subset, and actions are
named POSTs. The browser only ever talks to `/api/addons/...`; this module is
the one place the backend calls an add-on, and it builds every URL from the
manifest alone:

* the host is a single-label Docker service name (validated at load in
  `models.AddonManifest`), resolved here, and every answer must be a private,
  non-loopback, non-link-local address — then the request goes to that address
  with the `Host` header set, so the DNS answer cannot change between the
  check and the call;
* the path is the declared path of the panel / settings / action the route
  names — nothing from the request is joined into the URL;
* no redirects, no environment proxies, a 5 s timeout, JSON only, 1 MiB cap.

Requirement: docs/memory/requirements/infrastructure.md §8.14.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pydantic import ValidationError

from models import (
    AddonActionResult,
    AddonActionSummary,
    AddonManifest,
    AddonManifestError,
    AddonPanelResponse,
    AddonPanelSummary,
    AddonSettingsResponse,
    AddonSettingsSchema,
    AddonSummary,
)

logger = logging.getLogger(__name__)

ADDONS_DIR_ENV = "TRINITY_ADDONS_DIR"
DEFAULT_ADDONS_DIR = "/etc/trinity/addons.d"
MAX_MANIFESTS = 20
MAX_MANIFEST_BYTES = 64 * 1024
MAX_TOKEN_BYTES = 4096
MAX_RESPONSE_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 5.0
_ERROR_TEXT_MAX = 300


class AddonError(Exception):
    """A refusal the router turns into an HTTP status with a readable detail."""

    def __init__(self, status_code: int, detail: str, upstream_status: Optional[int] = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail[:_ERROR_TEXT_MAX]
        # ADDON-002: the add-on's own HTTP status when it answered >= 400 (None for
        # a network fault or timeout), so event delivery can tell retryable apart.
        self.upstream_status = upstream_status


@dataclass(frozen=True)
class LoadedAddon:
    manifest: AddonManifest
    file: str
    directory: str


@dataclass
class Registry:
    addons: Dict[str, LoadedAddon] = field(default_factory=dict)
    errors: List[AddonManifestError] = field(default_factory=list)


# --- registry ----------------------------------------------------------------

_cache: Tuple[Optional[tuple], Optional[Registry]] = (None, None)


def addons_dir() -> Path:
    return Path(os.getenv(ADDONS_DIR_ENV) or DEFAULT_ADDONS_DIR)


def _signature(directory: Path) -> Optional[tuple]:
    """What the registry depends on: manifest names, sizes and mtimes."""
    try:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        logger.warning("add-ons directory %s is unreadable: %s", directory, exc)
        return None
    sig = []
    for e in entries:
        if not e.name.endswith(".json"):
            continue
        try:
            st = e.stat()
        except OSError:
            continue
        sig.append((e.name, st.st_size, st.st_mtime_ns))
    return (str(directory), tuple(sig))


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(p) for p in err.get("loc", ()) if p != "__root__")
        msg = err.get("msg", "invalid").removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    more = len(exc.errors()) - len(parts)
    return "; ".join(parts) + (f" (+{more} more)" if more > 0 else "")


def load_registry() -> Registry:
    """The installed add-ons and the refused manifests, re-read when files change."""
    global _cache
    directory = addons_dir()
    sig = _signature(directory)
    if sig is None:
        return Registry()
    if _cache[0] == sig and _cache[1] is not None:
        return _cache[1]

    reg = Registry()
    names = [name for name, _, _ in sig[1]]
    for index, name in enumerate(names):
        if index >= MAX_MANIFESTS:
            reg.errors.append(AddonManifestError(
                file=name, error=f"not read: the limit is {MAX_MANIFESTS} manifests"))
            continue
        path = directory / name
        try:
            with open(path, "rb") as fh:
                raw = fh.read(MAX_MANIFEST_BYTES + 1)
        except OSError as exc:
            reg.errors.append(AddonManifestError(file=name, error=f"unreadable: {exc.strerror or exc}"))
            continue
        if len(raw) > MAX_MANIFEST_BYTES:
            reg.errors.append(AddonManifestError(
                file=name, error=f"too large: the limit is {MAX_MANIFEST_BYTES // 1024} KiB"))
            continue
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            reg.errors.append(AddonManifestError(file=name, error=f"not valid JSON: {exc}"[:_ERROR_TEXT_MAX]))
            continue
        try:
            manifest = AddonManifest.model_validate(data)
        except ValidationError as exc:
            reg.errors.append(AddonManifestError(file=name, error=_format_validation_error(exc)[:_ERROR_TEXT_MAX]))
            continue
        if manifest.id in reg.addons:
            reg.errors.append(AddonManifestError(
                file=name, error=f"id {manifest.id!r} is already used by {reg.addons[manifest.id].file}"))
            continue
        reg.addons[manifest.id] = LoadedAddon(manifest=manifest, file=name, directory=str(directory))

    for err in reg.errors:
        logger.warning("add-on manifest %s refused: %s", err.file, err.error)
    _cache = (sig, reg)
    return reg


def get_addon(addon_id: str) -> LoadedAddon:
    loaded = load_registry().addons.get(addon_id)
    if loaded is None:
        raise AddonError(404, f"add-on {addon_id!r} is not installed")
    return loaded


def summarize(loaded: LoadedAddon) -> AddonSummary:
    m = loaded.manifest
    return AddonSummary(
        id=m.id,
        name=m.name,
        version=m.version,
        description=m.description,
        icon=m.icon,
        nav=m.nav,
        panels=[AddonPanelSummary(id=p.id, title=p.title, refresh_seconds=p.refresh_seconds) for p in m.panels],
        has_settings=m.settings is not None,
        actions=[
            AddonActionSummary(id=a.id, label=a.label, description=a.description,
                               danger=a.danger, confirm_text=a.confirm_text)
            for a in m.actions
        ],
    )


# --- settings validation -----------------------------------------------------

def validate_settings_values(schema: AddonSettingsSchema, values: Dict[str, Any]) -> Dict[str, Any]:
    """Check a write against the declared schema; 422 naming the first bad field."""
    if not isinstance(values, dict):
        raise AddonError(422, "values must be an object")
    out: Dict[str, Any] = {}
    for key, value in values.items():
        prop = schema.properties.get(key)
        if prop is None:
            raise AddonError(422, f"{key}: not a setting this add-on declares")
        if prop.readOnly:
            raise AddonError(422, f"{key}: read-only")
        if prop.type == "boolean":
            if not isinstance(value, bool):
                raise AddonError(422, f"{key}: must be true or false")
        elif prop.type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise AddonError(422, f"{key}: must be a whole number")
        elif prop.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise AddonError(422, f"{key}: must be a number")
        elif prop.type == "string":
            if not isinstance(value, str):
                raise AddonError(422, f"{key}: must be text")
            if prop.maxLength is not None and len(value) > prop.maxLength:
                raise AddonError(422, f"{key}: at most {prop.maxLength} characters")
            if prop.enum is not None and value not in prop.enum:
                raise AddonError(422, f"{key}: must be one of {', '.join(prop.enum)}")
        if prop.type in ("integer", "number"):
            if prop.minimum is not None and value < prop.minimum:
                raise AddonError(422, f"{key}: at least {prop.minimum:g}")
            if prop.maximum is not None and value > prop.maximum:
                raise AddonError(422, f"{key}: at most {prop.maximum:g}")
        out[key] = value
    return out


def _declared_values(schema: AddonSettingsSchema, values: Any) -> Dict[str, Any]:
    """An add-on's answer, narrowed to the keys it declared."""
    if not isinstance(values, dict):
        return {}
    return {k: v for k, v in values.items() if k in schema.properties and isinstance(v, (str, int, float, bool))}


# --- the proxy ---------------------------------------------------------------

def _transport() -> Optional[httpx.AsyncBaseTransport]:
    """Seam for tests; production uses httpx's default transport."""
    return None


async def _resolve(host: str) -> List[str]:
    infos = await asyncio.to_thread(socket.getaddrinfo, host, None, 0, socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _usable(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_unspecified
        and not ip.is_reserved
    )


def read_token(loaded: LoadedAddon) -> Optional[str]:
    name = loaded.manifest.token_file
    if not name:
        return None
    base = os.path.realpath(loaded.directory)
    path = os.path.realpath(os.path.join(base, name))
    if os.path.dirname(path) != base:
        raise AddonError(502, "the add-on's token_file must be a file in the add-ons directory")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_TOKEN_BYTES + 1)
    except OSError:
        raise AddonError(502, "the add-on's token_file is unreadable")
    token = raw.decode("utf-8", "replace").strip()
    if not token or len(raw) > MAX_TOKEN_BYTES or any(c.isspace() for c in token):
        raise AddonError(502, "the add-on's token_file does not hold a single token")
    return token


async def _call(loaded: LoadedAddon, method: str, path: str, actor: str,
                body: Optional[dict] = None, *, timeout: Optional[float] = None,
                extra_headers: Optional[Dict[str, str]] = None,
                content: Optional[bytes] = None) -> Tuple[int, Any]:
    """One request to the add-on. Returns (status, parsed JSON).

    ADDON-002 callers (health, events, hooks, tools) pass a shorter `timeout`
    and their own headers; `content` sends exact bytes (a signed event body)
    instead of `body`. The URL is still built from the manifest only.
    """
    timeout = REQUEST_TIMEOUT_SECONDS if timeout is None else min(timeout, REQUEST_TIMEOUT_SECONDS)
    m = loaded.manifest
    url = httpx.URL(m.base_url)
    host, port = url.host, url.port or 80
    try:
        addresses = await _resolve(host)
    except (OSError, UnicodeError):
        raise AddonError(502, f"cannot reach the add-on: {host} does not resolve")
    if not addresses or not all(_usable(a) for a in addresses):
        raise AddonError(502, f"refused: {host} must resolve to private container addresses only")
    address = addresses[0]
    ip_host = f"[{address}]" if ":" in address else address

    headers = {
        "Host": f"{host}:{port}" if url.port else host,
        "Accept": "application/json",
        "User-Agent": "trinity-addon-proxy",
        "X-Trinity-Addon": m.id,
        "X-Trinity-Actor": actor[:120],
    }
    token = read_token(loaded)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for name, value in (extra_headers or {}).items():
        if name.lower() in ("host", "authorization", "x-trinity-addon"):
            continue  # never overridable by a caller
        headers[name] = value
    if content is not None:
        headers["Content-Type"] = "application/json"

    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=_transport(),
        ) as client:
            kwargs = {"content": content} if content is not None else {"json": body}
            async with client.stream(method, f"http://{ip_host}:{port}{path}", headers=headers, **kwargs) as resp:
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise AddonError(502, f"the add-on's answer is too large (over {MAX_RESPONSE_BYTES // 1024} KiB)")
                    chunks.append(chunk)
                status = resp.status_code
                ctype = resp.headers.get("content-type", "")
    except AddonError:
        raise
    except httpx.TimeoutException:
        raise AddonError(502, f"the add-on did not answer within {timeout:g} s")
    except httpx.HTTPError as exc:
        raise AddonError(502, f"cannot reach the add-on ({type(exc).__name__})")

    if 300 <= status < 400:
        raise AddonError(502, f"the add-on answered with a redirect ({status}); redirects are not followed")
    data: Any = None
    raw = b"".join(chunks)
    if raw:
        if not ctype.split(";", 1)[0].strip().lower().endswith("json"):
            raise AddonError(502, f"the add-on answered {status} without JSON")
        try:
            data = json.loads(raw)
        except ValueError:
            raise AddonError(502, "the add-on answered invalid JSON")
    if status >= 400:
        reason = data.get("error") if isinstance(data, dict) else None
        reason = reason if isinstance(reason, str) and reason else f"status {status}"
        if status in (400, 422):
            raise AddonError(422, f"the add-on refused it: {reason}", upstream_status=status)
        if status == 409:
            raise AddonError(409, f"the add-on refused it: {reason}", upstream_status=status)
        # #4284: an upstream 5xx body is never relayed; the reason goes to the log.
        logger.warning("add-on %s answered %s: %s", loaded.manifest.id, status, reason[:300])
        raise AddonError(502, f"the add-on failed (status {status}) — details in backend logs", upstream_status=status)
    return status, data


async def fetch_panel(loaded: LoadedAddon, panel_id: str, actor: str) -> AddonPanelResponse:
    panel = next((p for p in loaded.manifest.panels if p.id == panel_id), None)
    if panel is None:
        raise AddonError(404, f"panel {panel_id!r} is not declared by this add-on")
    _, data = await _call(loaded, "GET", panel.path, actor)
    try:
        return AddonPanelResponse.model_validate(data if isinstance(data, dict) else {"blocks": data})
    except ValidationError as exc:
        raise AddonError(502, "the add-on returned an invalid panel: " + _format_validation_error(exc))


def _settings_decl(loaded: LoadedAddon):
    decl = loaded.manifest.settings
    if decl is None:
        raise AddonError(404, "this add-on declares no settings")
    return decl


def _settings_response(decl, data: Any) -> AddonSettingsResponse:
    values = data.get("values") if isinstance(data, dict) else None
    note = data.get("note") if isinstance(data, dict) else None
    return AddonSettingsResponse(
        schema=decl.schema_,
        values=_declared_values(decl.schema_, values),
        note=note[:300] if isinstance(note, str) else None,
    )


async def fetch_settings(loaded: LoadedAddon, actor: str) -> AddonSettingsResponse:
    decl = _settings_decl(loaded)
    _, data = await _call(loaded, "GET", decl.path, actor)
    return _settings_response(decl, data)


async def write_settings(loaded: LoadedAddon, values: Dict[str, Any], actor: str) -> AddonSettingsResponse:
    decl = _settings_decl(loaded)
    clean = validate_settings_values(decl.schema_, values)
    if not clean:
        raise AddonError(422, "no settings to write")
    _, data = await _call(loaded, "PUT", decl.path, actor, body={"values": clean})
    return _settings_response(decl, data)


async def run_action(loaded: LoadedAddon, action_id: str, confirm: Optional[str], actor: str) -> AddonActionResult:
    action = next((a for a in loaded.manifest.actions if a.id == action_id), None)
    if action is None:
        raise AddonError(404, f"action {action_id!r} is not declared by this add-on")
    if action.danger and confirm != action.confirm_text:
        raise AddonError(422, f"type {action.confirm_text!r} to confirm this action")
    _, data = await _call(loaded, "POST", action.path, actor, body={})
    ok = data.get("ok", True) if isinstance(data, dict) else True
    message = data.get("message") if isinstance(data, dict) else None
    return AddonActionResult(ok=bool(ok), message=message[:500] if isinstance(message, str) else None)


# --- ADDON-002 contributions ------------------------------------------------------

AGENT_NAME_HEADER = "X-Trinity-Agent"
TOOL_RESULT_MAX_BYTES = 256 * 1024
TOOL_TIMEOUT_SECONDS = 5.0


async def fetch_agent_panel(loaded: LoadedAddon, panel_id: str, agent_name: str, actor: str) -> AddonPanelResponse:
    """A per-agent panel (§c). The agent name travels as a header, never in the URL."""
    panel = next((p for p in loaded.manifest.agent_panels if p.id == panel_id), None)
    if panel is None:
        raise AddonError(404, f"agent panel {panel_id!r} is not declared by this add-on")
    _, data = await _call(loaded, "GET", panel.path, actor, extra_headers={AGENT_NAME_HEADER: agent_name})
    try:
        return AddonPanelResponse.model_validate(data if isinstance(data, dict) else {"blocks": data})
    except ValidationError as exc:
        raise AddonError(502, "the add-on returned an invalid panel: " + _format_validation_error(exc))


async def call_tool(loaded: LoadedAddon, tool_name: str, arguments: Dict[str, Any], agent_name: str):
    """An agent's call to an add-on tool (§f). Arguments are validated first."""
    from models import AddonToolResult
    tool = next((t for t in loaded.manifest.agent_tools if t.name == tool_name), None)
    if tool is None:
        raise AddonError(404, f"tool {tool_name!r} is not declared by add-on {loaded.manifest.id!r}")
    clean = _validate_tool_arguments(tool.input_schema, arguments)
    body = {"version": 1, "tool": tool.name, "arguments": clean, "agent": agent_name}
    _, data = await _call(loaded, "POST", tool.path, f"agent:{agent_name}", body=body,
                          timeout=TOOL_TIMEOUT_SECONDS, extra_headers={AGENT_NAME_HEADER: agent_name})
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        raise AddonError(502, "the add-on's tool answer must be an object with a boolean 'ok'")
    result = data.get("result")
    if len(json.dumps(result, default=str).encode("utf-8")) > TOOL_RESULT_MAX_BYTES:
        raise AddonError(502, f"the add-on's tool result is too large (over {TOOL_RESULT_MAX_BYTES // 1024} KiB)")
    error = data.get("error")
    return AddonToolResult(ok=data["ok"], result=result, error=error[:500] if isinstance(error, str) else None)


def _validate_tool_arguments(schema: AddonSettingsSchema, arguments: Dict[str, Any]) -> Dict[str, Any]:
    clean = validate_settings_values(schema, arguments)
    missing = [k for k in schema.required if k not in clean]
    if missing:
        raise AddonError(422, f"{missing[0]}: required")
    return clean
