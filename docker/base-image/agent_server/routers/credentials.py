"""
Credential management endpoints.
"""
import os
import base64
import binascii
import logging
from pathlib import Path
from typing import List

from fastapi import APIRouter, HTTPException, Query

from ..models import (
    CredentialReadRequest,
    CredentialReadResponse,
    CredentialInjectRequest,
    CredentialInjectResponse,
    CredentialListItem,
    CredentialListResponse,
    TokenReloadRequest,
    TokenReloadResponse,
)
from ..state import agent_state
from ..services.execution_env import (
    SUBSCRIPTION_SHADOW_KEYS,
    env_drift_report,
    parse_env_file,
    refused_names_truncated,
    set_runtime_override,
    sync_process_env,
)
from ..services.trinity_mcp import inject_trinity_mcp_if_configured
from ..utils.credential_sanitizer import refresh_credential_values
from ..utils.helpers import iso_z_from_mtime
# Second-layer credential-path policy (Invariant #5) — byte-identical vendored
# copy of src/backend/services/credential_paths.py (#11).
from ..credential_paths import is_allowed_credential_path
from .files import write_bytes_nofollow

_HOME = Path("/home/developer")


def _safe_credential_target(rel_path: str) -> Path:
    """Validate ``rel_path`` against the curated policy AND confirm it resolves
    inside the agent home (defense-in-depth traversal guard the original write
    loop lacked). Returns the absolute target path or raises HTTP 400."""
    if not is_allowed_credential_path(rel_path):
        logger.warning(f"Credential injection blocked: disallowed path '{rel_path}'")
        raise HTTPException(status_code=400, detail=f"Disallowed credential file path: '{rel_path}'")
    target = (_HOME / rel_path).resolve()
    if target != _HOME and _HOME not in target.parents:
        logger.warning(f"Credential injection blocked: path escapes home '{rel_path}'")
        raise HTTPException(status_code=400, detail=f"Path escapes workspace: '{rel_path}'")
    return target


def _write_credential_file(rel_path: str, *, text: str = None, b64: str = None) -> str:
    """Policy-checked, traversal-guarded write with parent-dir creation and
    0o600 perms. Exactly one of ``text``/``b64`` is provided."""
    # #11 review (defense in depth): `.mcp.json` is content-validated on the
    # backend text path only — never accept it as binary, which would bypass
    # that guard (#590 RCE-by-config).
    if b64 is not None and rel_path.rsplit("/", 1)[-1] == ".mcp.json":
        raise HTTPException(status_code=400, detail=".mcp.json may not be injected as binary")
    _safe_credential_target(rel_path)
    if b64 is not None:
        try:
            data = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail=f"Invalid base64 for '{rel_path}'")
    else:
        data = (text or "").encode("utf-8")
    # ent#822: written without following a link — the resolved-containment
    # check above alone let a link inside the home (a parent directory, or the
    # file itself) redirect the credential onto another file there.
    write_bytes_nofollow(rel_path, data, mode=0o600, base=_HOME)
    logger.info(f"Wrote credential file: {rel_path}")
    return rel_path

logger = logging.getLogger(__name__)
router = APIRouter()


def _contained_read_target(rel_path: str):
    """``(lexical, resolved)`` absolute paths for ``rel_path`` when both stay
    strictly inside the agent home, else None (ent#1066).

    Refused: an absolute path, any ``..`` component, and anything whose
    lexical OR link-resolved location is not under the home — compared with a
    trailing separator, so a sibling whose name extends the home's
    (``/home/developer2``) is outside too. ``lexical`` is what ``lstat`` proves
    absent; ``resolved`` is what is read, so a link is only followed to a
    target that is itself inside.
    """
    if not rel_path or os.path.isabs(rel_path) or ".." in rel_path.split("/"):
        return None
    home_lexical = os.path.abspath(_HOME)
    home_real = os.path.realpath(_HOME)
    lexical = os.path.normpath(os.path.join(home_lexical, rel_path))
    if not lexical.startswith(home_lexical + os.sep):
        return None
    resolved = os.path.realpath(lexical)
    if not resolved.startswith(home_real + os.sep):
        return None
    return lexical, resolved


# Writable-layer override path (#1089). Deliberately NOT under /home/developer —
# that path is the persistent agent-{name}-workspace volume which
# `recreate_container_with_updated_config` preserves, so a token written there
# would survive a recreate and shadow the freshly-baked Config.Env (DB token).
# The writable layer instead survives a plain stop+start (same container) but is
# wiped on recreate (new container, fresh layer) — self-reconciling by Docker
# semantics, no marker logic needed. The directory is created + chowned to UID
# 1000 in the base-image Dockerfile (before the USER switch).
_TOKEN_OVERRIDE = Path("/var/lib/trinity/oauth-token")


@router.post("/api/credentials/reload-token", response_model=TokenReloadResponse)
async def reload_subscription_token(request: TokenReloadRequest):
    """Hot-reload CLAUDE_CODE_OAUTH_TOKEN for the NEXT claude subprocess (#1089).

    Mutates the agent-server process env so the next `subprocess.Popen` for
    `claude` inherits the rotated token; in-flight subprocesses keep their
    already-inherited old token and finish. Also persists the token to the
    writable-layer override so it survives a plain stop+start (fleet restart
    bypasses `start_agent_internal`, which would otherwise revert to the old
    Config.Env token — F2).

    Deliberately does NOT rewrite .env / .mcp.json or re-inject Trinity MCP: the
    subscription token is not a .env credential, and the `/update` / `/inject`
    endpoints destructively rewrite whole files.
    """
    if not request.token:
        raise HTTPException(status_code=400, detail="token is required")

    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = request.token
    if request.remove_api_key:
        # #2114: ANTHROPIC_AUTH_TOKEN rides along — Claude Code honors it with
        # the same key-over-OAuth precedence, so it is the same shadow class.
        for shadow_key in SUBSCRIPTION_SHADOW_KEYS:
            os.environ.pop(shadow_key, None)

    # #1999: spawned processes build their env from INITIAL_ENV + .env +
    # overrides, and this token is deliberately NOT a .env credential — so
    # mutating os.environ alone would no longer reach the next subprocess.
    # Recording it as a runtime override is what keeps #1089 working; `None`
    # is a force-unset the file layer cannot express.
    set_runtime_override("CLAUDE_CODE_OAUTH_TOKEN", request.token)
    env_shadow: List[str] = []
    if request.remove_api_key:
        # #2114: report (names only) which force-unset keys the current .env
        # would otherwise deliver to spawns — the backend logs this at switch
        # time, so the shadow is diagnosed where operators actually look.
        # Same parser as the spawn path; never a second ad-hoc parse.
        file_env = parse_env_file()
        for shadow_key in SUBSCRIPTION_SHADOW_KEYS:
            set_runtime_override(shadow_key, None)
            if shadow_key in file_env:
                env_shadow.append(shadow_key)

    # Persist to the writable-layer override. Parent dir is created + chowned in
    # the Dockerfile, so the agent (UID 1000) can write here. Create the file
    # atomically with 0600 via os.open() rather than write_text()+chmod(): the
    # latter creates the file under the process umask (typically 0644) and leaves
    # it world-readable until the follow-up chmod, a brief but avoidable window.
    # The mode arg only applies on *creation*, so also fchmod the fd — a
    # pre-existing override (older write path / tampering) keeps its own perms
    # through O_CREAT|O_TRUNC, and we must still force it back to 0600.
    fd = os.open(_TOKEN_OVERRIDE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(request.token)

    # Add the new token to the log-redaction set (drops the old exact-match
    # value; OAuth tokens stay caught by the sk-ant value regex regardless).
    refresh_credential_values()

    logger.info("Hot-reloaded CLAUDE_CODE_OAUTH_TOKEN (next subprocess; in-flight turns unaffected)")
    return TokenReloadResponse(status="success", reloaded=True, env_shadow=env_shadow)


@router.get("/api/credentials/status")
async def get_credentials_status():
    """
    Get current credential status - which files exist and when they were last modified.
    """
    home_dir = Path("/home/developer")
    files_status = {}

    credential_files = [
        ".env",
        ".mcp.json",
        ".mcp.json.template",
        ".credentials.enc",  # Encrypted credentials file
    ]

    for filename in credential_files:
        filepath = home_dir / filename
        if filepath.exists():
            stat = filepath.stat()
            files_status[filename] = {
                "exists": True,
                "size": stat.st_size,
                "modified": iso_z_from_mtime(stat.st_mtime)
            }
        else:
            files_status[filename] = {"exists": False}

    # Count credentials in .env if it exists
    env_file = home_dir / ".env"
    credential_count = 0
    if env_file.exists():
        content = env_file.read_text()
        for line in content.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                credential_count += 1

    payload = {
        "agent_name": agent_state.agent_name,
        "files": files_status,
        "credential_count": credential_count,
        # #1999: per-key drift between .env and this process's env — NAMES
        # ONLY, never values. The ghost class was expensive to diagnose
        # precisely because /proc/<pid>/environ and `docker exec` both agree
        # with the file and disagree with what executions receive; this is the
        # one route that shows the divergence.
        "env_drift": env_drift_report(env_file),
    }
    # trinity-enterprise#1385, OpenCode only: the drift rows also carry the
    # names a run environment left out; this says whether that list stopped at
    # its cap. Absent on other runtimes.
    truncated = refused_names_truncated()
    if truncated is not None:
        payload["refused_names_truncated"] = truncated
    return payload


# ============================================================================
# New Credential Endpoints (CRED-002: Simplified Credential System)
# ============================================================================

@router.get("/api/credentials/read")
async def read_credential_files(paths: str = Query(..., description="Comma-separated list of file paths")):
    """
    Read credential files from workspace.

    Used by the backend to read existing credential files before encrypting.

    Args:
        paths: Comma-separated list of file paths relative to /home/developer
               e.g., ".env,.mcp.json"
    """
    home_dir = _HOME
    files = {}
    files_b64 = {}
    # ent#1066: a path is listed here ONLY when the agent proved it does not
    # exist. A path left out of all three maps was NOT read (a read error, a
    # link out of the home, not a regular file) — a caller that rewrites the
    # whole file must refuse it, never treat it as empty.
    missing = []

    path_list = [p.strip() for p in paths.split(",") if p.strip()]

    for rel_path in path_list:
        target = _contained_read_target(rel_path)
        if target is None:
            logger.warning(f"Credential read blocked: path escapes home '{rel_path}'")
            continue
        lexical, resolved = target

        try:
            os.lstat(lexical)
        except FileNotFoundError:
            missing.append(rel_path)
            continue
        except OSError as e:
            logger.warning(f"Failed to stat {rel_path}: {e}")
            continue

        try:
            if os.path.isfile(resolved):
                with open(resolved, "rb") as fh:
                    raw = fh.read()
                try:
                    # Text files round-trip as-is; non-UTF-8 (binary) creds
                    # come back base64 so cert/key bytes survive (#11).
                    files[rel_path] = raw.decode("utf-8")
                except UnicodeDecodeError:
                    files_b64[rel_path] = base64.b64encode(raw).decode("ascii")
                logger.debug(f"Read credential file: {rel_path} ({len(raw)} bytes)")
        except Exception as e:
            logger.warning(f"Failed to read {rel_path}: {e}")

    return CredentialReadResponse(files=files, files_b64=files_b64, missing=missing)


@router.get("/api/credentials/list", response_model=CredentialListResponse)
async def list_credential_files():
    """Walk the workspace and return every present file that satisfies the
    curated credential-path policy (#11). Drives "export captures the full
    injected credential set" — the backend reads these and encrypts them all.
    Returns paths only (+ size + binary flag), never contents."""
    items: List[CredentialListItem] = []
    home = _HOME.resolve()
    for abs_path in home.rglob("*"):
        if not abs_path.is_file():
            continue
        try:
            rel = str(abs_path.relative_to(home))
        except ValueError:
            continue
        if not is_allowed_credential_path(rel):
            continue
        try:
            raw = abs_path.read_bytes()
            try:
                raw.decode("utf-8")
                binary = False
            except UnicodeDecodeError:
                binary = True
            items.append(CredentialListItem(path=rel, size=len(raw), binary=binary))
        except Exception as e:
            logger.warning(f"Failed to stat credential file {rel}: {e}")
    return CredentialListResponse(files=items)


@router.post("/api/credentials/inject")
async def inject_credential_files(request: CredentialInjectRequest):
    """
    Inject credential files directly into workspace.

    Second-layer enforcement of the curated credential-path policy (Invariant
    #5; the backend validates first). Text files arrive in ``files``, binary
    files (e.g. .p12/.pfx/DER) base64-encoded in ``files_b64`` (#11). Every path
    is policy-checked + traversal-guarded; parents are created; perms are 0o600.
    """
    home_dir = _HOME
    files_written = []

    for rel_path, content in request.files.items():
        files_written.append(_write_credential_file(rel_path, text=content))
    for rel_path, b64 in (request.files_b64 or {}).items():
        files_written.append(_write_credential_file(rel_path, b64=b64))

    # Re-inject Trinity MCP if .mcp.json was updated
    if ".mcp.json" in files_written:
        if inject_trinity_mcp_if_configured():
            logger.info("Re-injected Trinity MCP after credential injection")

    # Export updated credentials to environment for this process
    # (helps new subprocesses, though existing ones won't see changes)
    if ".env" in files_written:
        # #1999: same delete-aware sync as /update. The loop this replaces had
        # no delete phase and a quote-stripping parser, so a re-injected .env
        # with a key REMOVED left the old value applied to every subsequently
        # spawned execution — invisible to /proc and docker exec.
        sync_process_env(home_dir / ".env")

        # SECURITY: Refresh credential sanitizer cache after updating credentials
        refresh_credential_values()

    return CredentialInjectResponse(
        status="success",
        files_written=files_written
    )
