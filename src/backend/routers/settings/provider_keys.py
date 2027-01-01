"""Provider API keys beyond Anthropic/GitHub — Resend (email) and Gemini (#2715).

Carved out of `credentials.py` after the trinity-enterprise#580/#581/#582 port
pushed it past the 800-line critical threshold (#1028). Included on the package
router right after `credentials` and, like every sibling, BEFORE `generic` —
`/api-keys/resend` and `/api-keys/gemini` are specific paths the `/{key}`
catch-all would otherwise swallow (Invariant #4).
"""
import asyncio
import logging
import os
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from models import ApiKeyTest, ApiKeyUpdate, ModelSourceConnect, OpenCodeDefaultModelUpdate, ResendKeyRequest, User
from database import db
from dependencies import get_current_user, assert_admin
from services.platform_audit_service import platform_audit_service, AuditEventType
from services import model_source_service, platform_keys_service, runtime_catalog
from services.agent_service.helpers import validate_runtime_model
from services.settings_service import (
    OPENCODE_BASE_URL_SETTING,
    PLATFORM_DEFAULT_MODEL_OPENCODE_KEY,
    clear_secret_setting,
    get_gemini_api_key,
    set_secret_setting,
    settings_service,
)

from . import credentials

logger = logging.getLogger(__name__)

router = APIRouter()


async def _audit_key_change(request: Request, current_user: User, setting: str, action: str, **extra) -> None:
    # Key value never logged — only which setting changed and how.
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="settings_change",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"setting": setting, "action": action, **extra},
    )


def _validated_resend_body(body: ResendKeyRequest) -> tuple:
    """(key, from_address to check/keep, from_address to store or None); 400 on a bad field."""
    key = body.api_key.strip()
    new_from = (body.from_address or '').strip() or None  # blank = keep the one in force
    error = platform_keys_service.resend_key_error(key)
    if not error and new_from:
        error = platform_keys_service.from_address_error(new_from)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return key, new_from or settings_service.get_email_from_address(), new_from


@router.put("/api-keys/resend")
async def update_resend_key(
    body: ResendKeyRequest,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Set the Resend key (+ optional sender address) that email-code sign-in sends through.

    Admin-only. Key stored AES-256-GCM encrypted (`resend_api_key_encrypted`);
    the sender is the plain `email_from_address` setting. A key saved here
    selects Resend as the provider, overriding `EMAIL_PROVIDER` (a fresh
    install's `.env` says `console`). Takes effect on the next send.
    """
    assert_admin(current_user)
    key, _from_in_force, new_from = _validated_resend_body(body)
    set_secret_setting('resend_api_key', key)
    if new_from:
        settings_service.set_email_from_address(new_from)
    await _audit_key_change(request, current_user, "resend_api_key", "update",
                            from_address_changed=bool(new_from))
    return {
        "success": True,
        "masked": credentials.mask_api_key(key),
        "from_address": settings_service.get_email_from_address(),
    }


@router.delete("/api-keys/resend")
async def delete_resend_key(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Remove the Resend key AND the stored sender — email reverts to the `.env` config."""
    assert_admin(current_user)
    deleted = clear_secret_setting('resend_api_key')
    from_deleted = settings_service.clear_email_from_address()
    if deleted or from_deleted:
        await _audit_key_change(request, current_user, "resend_api_key", "delete")
    return {
        "success": True,
        "deleted": deleted,
        "fallback_configured": bool(os.getenv('RESEND_API_KEY', '')),
    }


@router.post("/api-keys/resend/test")
async def test_resend_key(
    body: ResendKeyRequest,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Check a Resend key AND that Resend will send from the sender address.

    Admin-only. Reads the account's domains; sends nothing. Format errors come
    back as `{valid: false, error}` like the other key tests, not a 400.
    """
    assert_admin(current_user)
    try:
        key, from_address, _new = _validated_resend_body(body)
    except HTTPException as e:
        return {"valid": False, "error": e.detail}
    return await platform_keys_service.check_resend_key(key, from_address)


@router.put("/api-keys/gemini")
async def update_gemini_key(
    body: ApiKeyUpdate,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Set the platform Gemini key (voice features, generated agent avatars).

    Admin-only. Stored through the ent#435 `google_api_key` secret
    (`google_api_key_encrypted`) — the platform already treats a Google API
    key as its Gemini key. Resolved per call, so no restart.
    """
    assert_admin(current_user)
    key = body.api_key.strip()
    error = platform_keys_service.gemini_key_error(key)
    if error:
        raise HTTPException(status_code=400, detail=error)
    set_secret_setting('google_api_key', key)
    await _audit_key_change(request, current_user, "google_api_key", "update")
    return {"success": True, "masked": credentials.mask_api_key(key)}


@router.delete("/api-keys/gemini")
async def delete_gemini_key(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Remove the stored Gemini key — falls back to `GEMINI_API_KEY`/`GOOGLE_API_KEY` env."""
    assert_admin(current_user)
    deleted = clear_secret_setting('google_api_key')
    if deleted:
        await _audit_key_change(request, current_user, "google_api_key", "delete")
    return {
        "success": True,
        "deleted": deleted,
        "fallback_configured": bool(get_gemini_api_key()),
    }


@router.post("/api-keys/gemini/test")
async def test_gemini_key(
    body: ApiKeyTest,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Check a Gemini key with a model-list call (no generation). Admin-only."""
    assert_admin(current_user)
    key = body.api_key.strip()
    error = platform_keys_service.gemini_key_error(key)
    if error:
        return {"valid": False, "error": error}
    return await platform_keys_service.check_gemini_key(key)


# ---------------------------------------------------------------------------
# OpenCode provider tier (Abilityai/lilu#653)
# ---------------------------------------------------------------------------
#
# Platform defaults injected into `runtime == opencode` agents at
# create/recreate (`settings_service.apply_opencode_provider_env`). A per-agent
# value in the agent's `.env` or `template.yaml runtime.env` always wins.
# Takes effect on the agent's next recreate, like the platform Anthropic key.


@router.get("/opencode-provider")
async def get_opencode_provider_settings(current_user: User = Depends(get_current_user)):
    """Status of the platform OpenCode provider tier. Admin-only; key masked."""
    assert_admin(current_user)

    def _read() -> dict:   # settings reads, off the event loop (#4674)
        key = settings_service.get_openrouter_api_key()
        opencode = next(r for r in runtime_catalog.list_runtimes() if r["id"] == "opencode")
        return {
            "openrouter": {
                "configured": bool(key),
                "masked": credentials.mask_api_key(key) if key else None,
                "source": ("settings" if settings_service.has_secret_setting('openrouter_api_key')
                           else ("env" if key else None)),
            },
            "default_provider_base_url": settings_service.get_opencode_default_provider_base_url() or None,
            # trinity-enterprise#1383: the model an OpenCode agent runs when nothing
            # names one (None where the managed model source would pay, ent#1350),
            # and whether a new OpenCode agent could run it today.
            "default_model": settings_service.get_platform_default_model("opencode"),
            "effective_model": opencode["model"],
            "ready": opencode["available"],
            "reason": opencode["reason"],
            "fix": opencode["fix"],
        }

    return await asyncio.to_thread(_read)


@router.put("/api-keys/openrouter")
async def update_openrouter_key(
    body: ApiKeyUpdate,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Set the platform OpenRouter key for OpenCode agents.

    Admin-only. Stored AES-256-GCM encrypted (`openrouter_api_key_encrypted`).
    Injected as `OPENROUTER_API_KEY` into `runtime == opencode` agents only —
    never into a Claude, Gemini or Codex agent's env.
    """
    assert_admin(current_user)
    key = body.api_key.strip()
    if not key or any(ch.isspace() for ch in key):
        raise HTTPException(
            status_code=400,
            detail="openrouter_api_key must be a non-empty key with no whitespace.",
        )
    set_secret_setting('openrouter_api_key', key)
    await _audit_key_change(request, current_user, "openrouter_api_key", "update")
    return {"success": True, "masked": credentials.mask_api_key(key)}


@router.delete("/api-keys/openrouter")
async def delete_openrouter_key(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Remove the stored OpenRouter key — falls back to `OPENROUTER_API_KEY` env."""
    assert_admin(current_user)
    deleted = clear_secret_setting('openrouter_api_key')
    if deleted:
        await _audit_key_change(request, current_user, "openrouter_api_key", "delete")
    return {
        "success": True,
        "deleted": deleted,
        "fallback_configured": bool(os.getenv('OPENROUTER_API_KEY', '')),
    }


@router.post("/api-keys/openrouter/test")
async def test_openrouter_key(
    body: ApiKeyTest,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Check an OpenRouter key against OpenRouter (no generation). Admin-only.

    An empty `api_key` checks the key already stored, so "is it working" can
    be answered without the key ever being shown back.
    """
    assert_admin(current_user)
    key = body.api_key.strip() or await asyncio.to_thread(settings_service.get_openrouter_api_key)
    if not key:
        return {"valid": False, "error": "No OpenRouter key is stored. Paste one to check it."}
    if any(ch.isspace() for ch in key):
        return {"valid": False, "error": "An OpenRouter key has no spaces in it. Copy it again from openrouter.ai/keys."}
    return await platform_keys_service.check_openrouter_key(key)


@router.put("/opencode-provider/default-model")
async def update_opencode_default_model(
    body: OpenCodeDefaultModelUpdate,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Set the model an OpenCode agent runs when nothing names one.

    Admin-only. A `provider/model` id; an empty value clears it and the
    image's own default applies. Read at the next turn, no restart.
    """
    assert_admin(current_user)
    value = (body.model or '').strip()
    if not value:
        deleted = await asyncio.to_thread(db.delete_setting, PLATFORM_DEFAULT_MODEL_OPENCODE_KEY)
        await _audit_key_change(request, current_user, PLATFORM_DEFAULT_MODEL_OPENCODE_KEY, "delete")
        return {"success": True, "deleted": bool(deleted), "default_model": None}
    validate_runtime_model("opencode", value)
    await asyncio.to_thread(db.set_setting, PLATFORM_DEFAULT_MODEL_OPENCODE_KEY, value)
    await _audit_key_change(request, current_user, PLATFORM_DEFAULT_MODEL_OPENCODE_KEY, "update")
    return {"success": True, "default_model": value}


@router.put("/opencode-provider/base-url")
async def update_opencode_default_base_url(
    request: Request,
    base_url: str = Body(..., embed=True),
    current_user: User = Depends(get_current_user)
):
    """Set the platform default Ollama base URL for OpenCode agents.

    Admin-only. Injected as `OPENCODE_DEFAULT_PROVIDER_BASE_URL`; the agent
    side uses it for `ollama/…` turns when its container environment carries
    no `OPENCODE_PROVIDER_OLLAMA_BASE_URL` / `OPENCODE_OLLAMA_BASE_URL` (those
    names are not taken from the agent's `.env`, trinity-enterprise#1385), and
    before the derived container gateway. An empty value clears it.
    """
    assert_admin(current_user)
    value = (base_url or '').strip()
    if not value:
        deleted = db.delete_setting(OPENCODE_BASE_URL_SETTING)
        await _audit_key_change(request, current_user, OPENCODE_BASE_URL_SETTING, "delete")
        return {"success": True, "deleted": bool(deleted), "default_provider_base_url": None}
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail=f"{OPENCODE_BASE_URL_SETTING} must be an absolute http(s) URL, "
                   "e.g. 'http://10.0.0.5:11434'.",
        )
    db.set_setting(OPENCODE_BASE_URL_SETTING, value)
    await _audit_key_change(request, current_user, OPENCODE_BASE_URL_SETTING, "update")
    return {"success": True, "default_provider_base_url": value}


@router.put("/model-source")
async def connect_model_source(
    body: ModelSourceConnect,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Finish setup on a model source other than Claude (trinity-enterprise#1388).

    Admin-only. `openrouter` takes a key and a model, `local` an
    OpenAI-compatible address and a model. The source is asked first and saved
    only if it answered and has the model; otherwise 400 `model_source_refused`
    names the field and the reason, and nothing is stored. On an instance with
    no Claude credential, new agents then default to OpenCode, which is what
    runs on either source. Agents that already run on OpenCode take the saved
    model as their default and get the key or address when they are stopped
    and started: `opencode_agents` is how many (null when Docker could not say).
    """
    assert_admin(current_user)
    try:
        if body.source == "openrouter":
            saved = await model_source_service.connect_openrouter(body.api_key, body.model)
        else:
            saved = await model_source_service.connect_local(body.base_url, body.model)
    except model_source_service.ModelSourceRefused as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "model_source_refused", "field": exc.field, "message": exc.message, "error": exc.message},
        )
    await _audit_key_change(
        request, current_user, "model_source", "update", source=body.source, model=saved["model"],
        default_runtime_changed=saved["default_runtime_changed"],
    )
    return {"success": True, **saved}
