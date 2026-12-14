# mcp: none — unauthenticated read of the instance branding for the SPA and sign-in page (BRANDING-001); no agent use
"""Public branding reads (BRANDING-001).

`GET /api/branding` — the resolved name, texts, accent scale and asset URLs.
`GET /api/branding/assets/{slot}` — the bytes of one asset.

Unauthenticated on purpose: the sign-in page renders them before anyone has a
session, the same reason avatars are public assets. Nothing here is a secret:
it is what every visitor sees on screen. Writes live in
`routers/settings/branding.py` (admin-only).
"""
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from services import branding_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/branding", tags=["branding"])

# An SVG opened directly (not through <img>) is a document; this keeps it inert.
_ASSET_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"


@router.get("")
async def get_branding():
    """The instance branding in force. A fault answers the stock branding."""
    try:
        body = branding_service.public_branding()
    except Exception:
        logger.exception("[branding] could not resolve the public branding; answering stock")
        body = branding_service.stock_public_branding()
    return JSONResponse(body, headers={"Cache-Control": "no-cache"})


@router.get("/assets/{slot}")
async def get_branding_asset(slot: str, request: Request):
    """One branding image. 404 for an unset or unknown slot."""
    got = branding_service.read_asset(slot) if slot in branding_service.ASSET_SLOTS else None
    if got is None:
        raise HTTPException(status_code=404, detail="No such branding asset")
    data, content_type, sha = got
    etag = f'"{sha[:32]}"'
    headers = {
        "ETag": etag,
        "Cache-Control": "public, max-age=300",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": _ASSET_CSP,
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)
