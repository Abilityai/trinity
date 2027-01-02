# mcp: none — avatar generation, owner upload + image serving for the UI (AVATAR-001, AVATAR-004)
"""
Avatar generation and serving router (AVATAR-001, AVATAR-002).

REST endpoints for AI-generated agent avatars and emotion variants, and the
owner-uploaded avatar (AVATAR-004).
"""

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from database import db
from dependencies import (
    OwnedAgentByName,
    assert_admin,
    assert_agent_access,
    get_current_user,
    require_person,
)
from models import AvatarGenerateRequest, User
from services.agent_auth import agent_httpx_client
from services.image_generation_prompts import AVATAR_EMOTIONS, AVATAR_EMOTION_PROMPTS
from services.image_generation_service import get_image_generation_service
from utils import avatar_paths
from utils.image_optimize import (
    AVATAR_UPLOAD_MAX_BYTES,
    AvatarImageRejected,
    optimize_avatar,
    validate_uploaded_avatar,
)

router = APIRouter(prefix="/api/agents", tags=["avatars"])
logger = logging.getLogger(__name__)

# Every path under the avatar store is built by `utils.avatar_paths` (one
# directory, one barrier). The leaf answers `None` for a name it refuses; the
# HTTP answer to that is this router's (Invariant #1).


def _avatar_path(agent_name: str, suffix: str, *, detail: str = "Agent not found") -> Path:
    """The checked path for `<agent_name><suffix>`, or a 404 carrying `detail`.

    The default text keeps the #186 uniform-404 contract of the owner routes; a
    read route passes its own not-found text, so a refused name answers exactly
    like a missing file and the refusal is not an oracle.
    """
    path = avatar_paths.avatar_path_or_none(agent_name, suffix)
    if path is None:
        raise HTTPException(status_code=404, detail=detail)
    return path


def _avatar_exists(agent_name: str, suffix: str) -> bool:
    path = avatar_paths.avatar_path_or_none(agent_name, suffix)
    return path is not None and path.exists()


# #957: Map image-generation error_kind → (HTTP status, user-facing detail).
# Keeps the Gemini-internal error strings out of the dialog; gives the
# operator/owner an actionable message per failure mode.
_AVATAR_ERROR_HTTP = {
    "not_configured": (
        501,
        "Avatar generation isn't configured on this server. Ask an admin "
        "to add a Gemini key in Settings → Integrations.",
    ),
    "invalid_input": (400, "Avatar request was rejected by the image service."),
    "safety_filter": (
        422,
        "The prompt was blocked by the image service's safety filters. "
        "Try rephrasing and avoid descriptions of real people, sensitive "
        "content, or trademarked characters.",
    ),
    "rate_limited": (
        429,
        "Image generation is rate-limited right now. Wait a minute and retry.",
    ),
    "upstream_error": (
        502,
        "Image generation service returned an error. This is usually transient — please retry.",
    ),
    "timeout": (
        504,
        "Image generation timed out. The model can be slow under load — please retry.",
    ),
    "unknown": (
        422,
        "Avatar generation failed. Check server logs for details.",
    ),
}


def _avatar_http_for_result(result) -> tuple[int, str]:
    """Pick the HTTP status + detail for an unsuccessful ImageGenerationResult."""
    kind = getattr(result, "error_kind", None) or "unknown"
    return _AVATAR_ERROR_HTTP.get(kind, _AVATAR_ERROR_HTTP["unknown"])

# Diverse visual styles for default avatars — deterministically assigned from
# agent name hash so each agent gets a unique look.
_DEFAULT_AVATAR_STYLES = [
    "A sleek humanoid robot with a polished chrome and dark navy metallic face, glowing indigo eyes, minimal geometric features, clean modern design like a luxury android executive",
    "A stylized android with a matte black face panel covered in faintly glowing teal circuit traces, bright cyan eyes, angular geometric features like a futuristic coding machine",
    "A refined robot with a brushed silver metallic face, warm amber glowing eyes behind thin geometric spectacle frames, scholarly and dignified mechanical appearance",
    "A vibrant android with an iridescent holographic face surface that shifts between purple and pink, bright magenta eyes, expressive geometric features with artistic flair",
    "A precise robot with a dark gunmetal face featuring subtle grid lines, sharp green glowing eyes, clean angular features like a high-precision analytical instrument",
    "A weathered bronze steampunk automaton with intricate clockwork gears visible through a translucent faceplate, glowing amber eyes, Victorian-era mechanical elegance",
    "A crystalline android with a faceted translucent face like cut gemstone, refracting soft rainbow light, prismatic violet eyes, ethereal and otherworldly presence",
    "A military-spec robot with matte olive drab armor plating, glowing red tactical visor, angular aggressive features, rugged battlefield command unit aesthetic",
    "A sleek white porcelain android with delicate gold filigree tracery, calm pearl-white eyes with soft glow, serene and graceful ceramic-doll mechanical beauty",
    "A neon-edged cyberpunk android with jet black face and electric blue wireframe contour lines, piercing white eyes, sharp angular features from a dystopian future",
    "A nature-inspired bio-mechanical android with a face textured like dark polished wood with bioluminescent green veins, warm emerald eyes, organic and living machine fusion",
    "A retro-futuristic robot with a rounded brushed copper face, large circular glowing turquoise eyes, friendly bulbous features like a 1960s space-age vision of the future",
]


def _get_style_for_agent(agent_name: str) -> str:
    """Deterministically pick a visual style from the agent name."""
    h = hash(agent_name)
    return _DEFAULT_AVATAR_STYLES[h % len(_DEFAULT_AVATAR_STYLES)]


async def _get_prompt_from_template(agent_name: str) -> Optional[str]:
    """Fetch avatar_prompt or build from description via agent's template.yaml.

    Returns a meaningful identity prompt from the running agent's template,
    or None if the agent is unreachable or has no useful template data.
    """
    try:
        async with agent_httpx_client(agent_name, timeout=5.0) as client:
            resp = await client.get(f"http://agent-{agent_name}:8000/api/template/info")
            if resp.status_code == 200:
                data = resp.json()
                # Priority 1: explicit avatar_prompt from template
                if data.get("avatar_prompt"):
                    return data["avatar_prompt"]
                # Priority 2: build from description + display_name
                desc = data.get("description", "")
                display = data.get("display_name", "")
                if desc:
                    return f"{display or agent_name}: {desc}"
    except Exception:
        pass
    return None


# ---- AVATAR-003: Generate defaults (must come BEFORE /{agent_name} routes) ----

@router.post("/avatars/generate-defaults")
async def generate_default_avatars(
    current_user: User = Depends(get_current_user),
):
    """Generate default avatars for all agents that don't have a custom one.

    Admin-only. Uses the same Gemini pipeline as custom avatars with an
    auto-generated prompt derived from each agent's name.
    No emotion variants or reference images for defaults.
    """
    assert_admin(current_user, detail="Only admins can generate default avatars")

    service = get_image_generation_service()
    if not service.available:
        raise HTTPException(
            status_code=501,
            detail="Image generation not available: GEMINI_API_KEY not configured",
        )

    # Get agents needing default avatars from DB
    agents_needing = db.get_agents_without_custom_avatar()
    agent_names_needing = {a["agent_name"] for a in agents_needing}

    if not agent_names_needing:
        return {
            "generated": 0,
            "failed": 0,
            "skipped": 0,
            "agents": [],
            "errors": [],
            "message": "All agents already have custom avatars",
        }

    # Existence check against Docker — only generate for agents that exist
    from services.docker_service import list_all_agents_fast

    all_agents = list_all_agents_fast()
    agent_names = {a.name for a in all_agents}

    generated = []
    errors = []
    skipped = 0

    avatar_paths.ensure_avatar_store()

    for agent_name in sorted(agent_names_needing):
        # Skip agents that don't exist in Docker
        if agent_name not in agent_names:
            skipped += 1
            continue

        # AVATAR-003: Smart prompt priority chain
        # 1. Check if DB already has a seeded prompt (from template on creation)
        existing = db.get_avatar_identity(agent_name)
        if existing and existing.get("identity_prompt"):
            identity_prompt = existing["identity_prompt"]
        else:
            # 2. Try to fetch from running agent's template.yaml
            template_prompt = await _get_prompt_from_template(agent_name)
            if template_prompt:
                identity_prompt = template_prompt
            else:
                # 3. Fallback — pick a unique style from the agent name
                style_desc = _get_style_for_agent(agent_name)
                identity_prompt = f"{style_desc} named {agent_name}"

        try:
            result = await service.generate_image(
                prompt=identity_prompt,
                use_case="avatar",
                aspect_ratio="1:1",
                refine_prompt=True,
                agent_name=agent_name,
            )

            if not result.success:
                errors.append({"agent": agent_name, "error": result.error})
                logger.warning(f"[AVATAR-003] Default avatar failed for {agent_name}: {result.error}")
                continue

            # Save optimized WebP (no reference image, no emotion variants for defaults)
            avatar_path = _avatar_path(agent_name, ".webp")
            avatar_path.write_bytes(optimize_avatar(result.image_data))

            now = datetime.now(timezone.utc).isoformat()
            db.set_default_avatar(agent_name, identity_prompt, now)

            generated.append(agent_name)
            logger.info(
                f"[AVATAR-003] Generated default avatar for {agent_name}: "
                f"{len(result.image_data)} bytes"
            )

        except Exception as e:
            # py/stack-trace-exposure (#28, the #1917 pattern): this arm sees
            # post-processing failures (PIL, the file write, the DB), whose text
            # names server paths and internals. The log keeps it; the caller gets
            # the class name.
            errors.append({
                "agent": agent_name,
                "error": f"{e.__class__.__name__} — details in backend logs",
            })
            logger.warning(
                f"[AVATAR-003] Default avatar error for {agent_name}: {e}", exc_info=True
            )

    return {
        "generated": len(generated),
        "failed": len(errors),
        "skipped": skipped,
        "agents": generated,
        "errors": errors,
        "message": f"Generated {len(generated)} default avatars"
        + (f", {len(errors)} failed" if errors else "")
        + (f", {skipped} skipped (not in Docker)" if skipped else ""),
    }


@router.get("/{agent_name}/avatar")
async def get_avatar(agent_name: str):
    """Serve cached avatar for an agent. No auth required — avatars are public assets."""
    webp_path = _avatar_path(agent_name, ".webp", detail="No avatar found")
    png_path = _avatar_path(agent_name, ".png", detail="No avatar found")

    if webp_path.exists():
        return FileResponse(
            webp_path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    if png_path.exists():
        return FileResponse(
            png_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    raise HTTPException(status_code=404, detail="No avatar found")


@router.get("/{agent_name}/avatar/reference")
async def get_avatar_reference(agent_name: str):
    """Serve reference avatar PNG for an agent. No auth required — avatars are public assets."""
    ref_path = _avatar_path(
        agent_name, "_ref.png", detail="No reference image found"
    )
    if not ref_path.exists():
        raise HTTPException(status_code=404, detail="No reference image found")

    return FileResponse(
        ref_path,
        media_type="image/png",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/{agent_name}/avatar/identity")
async def get_avatar_identity(
    agent_name: str,
    current_user: User = Depends(get_current_user),
):
    """Return avatar identity prompt and metadata."""
    assert_agent_access(current_user, agent_name)

    identity = db.get_avatar_identity(agent_name)
    has_avatar = _avatar_exists(agent_name, ".webp") or _avatar_exists(agent_name, ".png")
    has_reference = _avatar_exists(agent_name, "_ref.png")

    return {
        "agent_name": agent_name,
        "identity_prompt": identity["identity_prompt"] if identity else None,
        "updated_at": identity["updated_at"] if identity else None,
        "has_avatar": has_avatar,
        "has_reference": has_reference,
    }


async def _generate_emotions_background(
    agent_name: str,
    reference_bytes: bytes,
    identity_prompt: str,
):
    """Generate 8 emotion variants in the background (fire-and-forget).

    Iterates sequentially to avoid API rate limits. Each failure is logged
    but does not stop the loop. If the reference file changes or disappears
    mid-loop the task aborts.
    """
    service = get_image_generation_service()
    ref_path = _avatar_path(agent_name, "_ref.png")

    logger.info(f"[AVATAR-002] Starting background emotion generation for {agent_name}")

    for emotion in AVATAR_EMOTIONS:
        # Guard: abort if reference was deleted or replaced
        if not ref_path.exists() or ref_path.read_bytes() != reference_bytes:
            logger.info(
                f"[AVATAR-002] Reference changed for {agent_name}, aborting emotion generation"
            )
            return

        expression = AVATAR_EMOTION_PROMPTS[emotion]
        emotion_prompt = (
            f"Generate a portrait of this exact same subject with the following "
            f"facial expression: {expression}. Keep the same identity, features, "
            f"clothing, and style. Only change the expression/emotion. "
            f"Original character: {identity_prompt}"
        )

        try:
            result = await service.generate_emotion_variation(
                emotion_prompt=emotion_prompt,
                reference_image=reference_bytes,
                aspect_ratio="1:1",
                agent_name=agent_name,
            )
            if result.success and result.image_data:
                emotion_path = _avatar_path(agent_name, f"_emotion_{emotion}.webp")
                emotion_path.write_bytes(optimize_avatar(result.image_data))
                logger.info(
                    f"[AVATAR-002] Saved emotion '{emotion}' for {agent_name}: "
                    f"{len(result.image_data)} bytes"
                )
            else:
                logger.warning(
                    f"[AVATAR-002] Emotion '{emotion}' failed for {agent_name}: "
                    f"{result.error}"
                )
        except Exception as e:
            logger.warning(
                f"[AVATAR-002] Emotion '{emotion}' error for {agent_name}: {e}"
            )

    logger.info(f"[AVATAR-002] Finished emotion generation for {agent_name}")


@router.get("/{agent_name}/avatar/emotions")
async def get_avatar_emotions(agent_name: str):
    """Which emotion variant images exist for an agent, and their version.

    #2374: the `version` is the cache key the client MUST build emotion URLs
    with. Variants are served from a stable URL under
    `Cache-Control: public, max-age=86400`, so without a version tied to the
    actual files a regenerated avatar keeps showing the OLD face for up to 24
    hours. The client used to parse `?v=` out of `avatar_url` and fall back to
    the constant `'1'` — which pins every emotion URL to one cache entry
    forever, so regeneration was invisible until the entry expired.

    The stamp is the newest mtime among the files being returned, not
    `avatar_updated_at`. It tracks the VARIANTS rather than the base avatar,
    which is what these URLs actually serve: regeneration replaces them one at a
    time in the background, and each replacement moves the stamp, so a client
    polling this endpoint re-keys its URLs as the new set lands instead of
    holding whatever it cached on the first poll.

    `0` means no variants exist — there is nothing to cache-bust.
    """
    available = []
    newest = 0.0
    for emotion in AVATAR_EMOTIONS:
        for path in (avatar_paths.avatar_path_or_none(agent_name, f"_emotion_{emotion}.webp"),
                     avatar_paths.avatar_path_or_none(agent_name, f"_emotion_{emotion}.png")):
            # A refused name lists no variants, the same answer as an agent
            # that has none.
            if path is None or not path.exists():
                continue
            available.append(emotion)
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                # A file that vanished between exists() and stat() is mid-
                # regeneration. Skipping its mtime only understates the version,
                # and the next poll picks it up — never fail the listing over it.
                pass
            break
    return {
        "agent_name": agent_name,
        "emotions": available,
        "version": str(int(newest)),
    }


@router.get("/{agent_name}/avatar/emotion/{emotion}")
async def get_avatar_emotion(agent_name: str, emotion: str):
    """Serve an emotion variant PNG. No auth required."""
    if emotion not in AVATAR_EMOTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid emotion. Must be one of: {AVATAR_EMOTIONS}",
        )

    webp_path = _avatar_path(
        agent_name, f"_emotion_{emotion}.webp", detail="Emotion variant not found"
    )
    png_path = _avatar_path(
        agent_name, f"_emotion_{emotion}.png", detail="Emotion variant not found"
    )

    if webp_path.exists():
        return FileResponse(
            webp_path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    if png_path.exists():
        return FileResponse(
            png_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    raise HTTPException(status_code=404, detail="Emotion variant not found")


@router.post("/{agent_name}/avatar/generate")
async def generate_avatar(
    agent_name: OwnedAgentByName,
    request: AvatarGenerateRequest,
):
    """Generate an avatar from an identity prompt using the image generation service.

    Owner/admin only via the OwnedAgentByName dependency — a uniform 404 for both
    non-existent and unowned agents (no existence oracle, #186).
    """
    identity_prompt = request.identity_prompt.strip()
    if not identity_prompt:
        raise HTTPException(status_code=400, detail="identity_prompt cannot be empty")

    if len(identity_prompt) > 500:
        raise HTTPException(status_code=400, detail="identity_prompt must be 500 characters or less")

    service = get_image_generation_service()
    if not service.available:
        status, detail = _AVATAR_ERROR_HTTP["not_configured"]
        raise HTTPException(status_code=status, detail=detail)

    result = await service.generate_image(
        prompt=identity_prompt,
        use_case="avatar",
        aspect_ratio="1:1",
        refine_prompt=True,
        agent_name=agent_name,
    )

    if not result.success:
        status, detail = _avatar_http_for_result(result)
        raise HTTPException(status_code=status, detail=detail)

    # Save optimized display avatar (.webp) and full-quality reference (.png)
    avatar_paths.ensure_avatar_store()
    avatar_path = _avatar_path(agent_name, ".webp")
    ref_path = _avatar_path(agent_name, "_ref.png")
    avatar_path.write_bytes(optimize_avatar(result.image_data))
    ref_path.write_bytes(result.image_data)  # Full quality PNG for Gemini input

    # Remove legacy .png display avatar if present
    legacy_avatar = _avatar_path(agent_name, ".png")
    if legacy_avatar.exists():
        legacy_avatar.unlink()

    # Delete any existing emotion files (AVATAR-002) — new reference invalidates them
    for emotion in AVATAR_EMOTIONS:
        for ext in (".webp", ".png"):
            ep = _avatar_path(agent_name, f"_emotion_{emotion}{ext}")
            if ep.exists():
                ep.unlink()

    # Kick off background emotion generation (AVATAR-002)
    asyncio.create_task(
        _generate_emotions_background(agent_name, result.image_data, identity_prompt)
    )

    # Update DB
    now = datetime.now(timezone.utc).isoformat()
    db.set_avatar_identity(agent_name, identity_prompt, now)

    logger.info(f"Generated avatar + reference for agent {agent_name}: {len(result.image_data)} bytes")

    return {
        "agent_name": agent_name,
        "identity_prompt": identity_prompt,
        "refined_prompt": result.refined_prompt,
        "updated_at": now,
    }


@router.put("/{agent_name}/avatar", dependencies=[Depends(require_person)])
async def upload_avatar(
    agent_name: OwnedAgentByName,
    file: UploadFile = File(...),
):
    """Set the agent's avatar from an uploaded image (AVATAR-004).

    Owner/admin only via OwnedAgentByName (uniform 404, #186), and a PERSON only
    (`require_person`): an agent- or system-scoped key cannot publish an image
    on the agent's public avatar route. PNG, JPEG or WebP, at most 2 MB and
    4096x4096 — the bundled-template caps. Always re-encoded through
    `optimize_avatar`, never stored as sent.

    Stamped as a KEPT avatar (`set_avatar_identity`, is_default_avatar=0), so
    Generate Default Avatars leaves it alone. The identity prompt is kept, or
    seeded when there is none (`get_avatar_identity` drops a row with an empty
    prompt, #4570). The Gemini reference and emotion variants described the face
    being replaced, so they go with it.
    """
    # Every path first: a refused name is the uniform 404 before any read.
    avatar_path = _avatar_path(agent_name, ".webp")
    stale = [_avatar_path(agent_name, ".png"), _avatar_path(agent_name, "_ref.png")]
    for emotion in AVATAR_EMOTIONS:
        for ext in (".webp", ".png"):
            stale.append(_avatar_path(agent_name, f"_emotion_{emotion}{ext}"))

    # One byte past the cap is enough to know it is over; never read the rest.
    data = await file.read(AVATAR_UPLOAD_MAX_BYTES + 1)
    try:
        validate_uploaded_avatar(data)
    except AvatarImageRejected as e:
        raise HTTPException(status_code=413 if e.too_large else 400, detail=str(e))
    try:
        # Re-encode before touching the store: a failure must leave the
        # previous avatar in place, never a 0-byte file.
        encoded = await asyncio.to_thread(optimize_avatar, data)
    except Exception as e:
        logger.info(f"[AVATAR-004] Upload for {agent_name} could not be decoded: {e.__class__.__name__}")
        raise HTTPException(status_code=400, detail="The image could not be decoded")

    avatar_paths.ensure_avatar_store()
    avatar_path.write_bytes(encoded)
    for p in stale:
        if p.exists():
            p.unlink()

    # Hop to a thread: a blocking db call here would stall the worker (#4674).
    existing = await asyncio.to_thread(db.get_avatar_identity, agent_name)
    identity_prompt = (existing or {}).get("identity_prompt") or f"an AI agent named {agent_name}"
    now = datetime.now(timezone.utc).isoformat()
    await asyncio.to_thread(db.set_avatar_identity, agent_name, identity_prompt, now)

    logger.info(f"[AVATAR-004] Uploaded avatar for agent {agent_name}: {len(data)} bytes in, {len(encoded)} stored")

    return {
        "agent_name": agent_name,
        "identity_prompt": identity_prompt,
        "updated_at": now,
    }


@router.post("/{agent_name}/avatar/regenerate")
async def regenerate_avatar(
    agent_name: OwnedAgentByName,
):
    """Regenerate avatar as a variation of the reference image.

    Owner/admin only via OwnedAgentByName — uniform 404, no existence oracle (#186).
    """
    # Need a reference image and stored prompt
    ref_path = _avatar_path(agent_name, "_ref.png")
    if not ref_path.exists():
        raise HTTPException(status_code=404, detail="No reference image found. Generate an avatar first.")

    identity = db.get_avatar_identity(agent_name)
    if not identity or not identity.get("identity_prompt"):
        raise HTTPException(status_code=404, detail="No identity prompt found. Generate an avatar first.")

    service = get_image_generation_service()
    if not service.available:
        status, detail = _AVATAR_ERROR_HTTP["not_configured"]
        raise HTTPException(status_code=status, detail=detail)

    reference_bytes = ref_path.read_bytes()
    result = await service.generate_variation(
        prompt=identity["identity_prompt"],
        reference_image=reference_bytes,
        aspect_ratio="1:1",
        agent_name=agent_name,
    )

    if not result.success:
        status, detail = _avatar_http_for_result(result)
        raise HTTPException(status_code=status, detail=detail)

    # Save as optimized display avatar only (reference stays the same)
    avatar_path = _avatar_path(agent_name, ".webp")
    avatar_path.write_bytes(optimize_avatar(result.image_data))

    now = datetime.now(timezone.utc).isoformat()
    db.set_avatar_identity(agent_name, identity["identity_prompt"], now)

    logger.info(f"Regenerated avatar from reference for agent {agent_name}: {len(result.image_data)} bytes")

    return {
        "agent_name": agent_name,
        "identity_prompt": identity["identity_prompt"],
        "updated_at": now,
    }


@router.delete("/{agent_name}/avatar")
async def delete_avatar(
    agent_name: OwnedAgentByName,
):
    """Remove avatar file and clear DB fields.

    Owner/admin only via OwnedAgentByName — uniform 404, no existence oracle (#186).
    """
    # Delete files (display + reference + emotion variants, both formats)
    for ext in (".webp", ".png"):
        p = _avatar_path(agent_name, ext)
        if p.exists():
            p.unlink()
    ref_path = _avatar_path(agent_name, "_ref.png")
    if ref_path.exists():
        ref_path.unlink()
    for emotion in AVATAR_EMOTIONS:
        for ext in (".webp", ".png"):
            ep = _avatar_path(agent_name, f"_emotion_{emotion}{ext}")
            if ep.exists():
                ep.unlink()

    # Clear DB
    db.clear_avatar_identity(agent_name)

    logger.info(f"Deleted avatar for agent {agent_name}")

    return {"message": f"Avatar removed for {agent_name}"}
