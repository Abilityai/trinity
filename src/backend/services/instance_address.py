"""The address this instance answers at, for the links it sends (trinity-enterprise#1537).

Mails carry links back to the instance: a schedule's result, an agent invitation,
a user invitation. They are built from ``FRONTEND_URL``, the address provisioning
gave the instance. An instance can stop answering there while it still answers
somewhere else (a self-serve instance made private answers only on its owner's
tailnet), so the base comes from here, not from the environment directly.

OSS owns the seam and the default (``FRONTEND_URL``). A module that knows the
instance answers elsewhere registers a resolver: an async callable answering the
base URL to use, or None/"" for "nothing to say" (the default stands). Its
answer is bounded in time and never raises into a mail: a resolver that fails or
is slow leaves the default.

``known_address()`` is the same answer for a synchronous reader (the hardening
status on the feature-flag surface): what the resolver last knew, without asking
anything. Registered with the resolver; None when nothing is known.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

RESOLVE_TIMEOUT_SECONDS = 5.0

_resolver: Optional[Callable[[], Awaitable[Optional[str]]]] = None
_known: Optional[Callable[[], Optional[str]]] = None


def register_address_resolver(resolve: Callable[[], Awaitable[Optional[str]]],
                              known: Optional[Callable[[], Optional[str]]] = None) -> None:
    """Register the one resolver (a later registration replaces the earlier)."""
    global _resolver, _known
    _resolver, _known = resolve, known


def configured_base_url() -> str:
    """``FRONTEND_URL`` without a trailing slash, or ""."""
    return (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")


def _clean(value) -> str:
    return value.strip().rstrip("/") if isinstance(value, str) else ""


async def link_base_url() -> str:
    """The base URL a link in a mail must start with: the resolver's answer when
    it has one, else ``FRONTEND_URL``. "" when neither is known. Never raises."""
    resolve = _resolver
    if resolve is not None:
        try:
            answer = _clean(await asyncio.wait_for(resolve(), RESOLVE_TIMEOUT_SECONDS))
        except Exception:  # noqa: BLE001 - a link to the configured address beats no mail
            logger.warning("instance address: resolver failed; links use FRONTEND_URL", exc_info=True)
            answer = ""
        if answer:
            return answer
    return configured_base_url()


def known_address() -> Optional[str]:
    """What the resolver last knew, without asking: a base URL, or None. Never raises."""
    known = _known
    if known is None:
        return None
    try:
        return _clean(known()) or None
    except Exception:  # noqa: BLE001 - feeds the flag surface, where a raise zeroes every flag
        return None
