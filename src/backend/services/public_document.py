"""Read a small public document at an address somebody else chose
(abilityai/trinity-enterprise#1752).

For callers that act on a stranger's word, so the rules leave no choice: HTTPS
on port 443, every address the name resolves to is public, the connection goes
to an address that was checked, a redirect is a refusal, and the bytes and the
whole time are limited. The administrator's list of trusted internal networks
(``a2a_trusted_networks``) is for endpoints an administrator registered; it is
never asked here. The wire rules are ``a2a_client``'s, in one copy.
"""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import httpx

from services import a2a_client
from utils.url_validation import PublicUrlRefusal, ValidatedPublicUrl, _validate_public_https_url

logger = logging.getLogger(__name__)

_MAX_ADDRESSES = 3
#: A name lookup blocks its thread for as long as the name server keeps it
#: waiting, whatever our time limit says. So these lookups have their own few
#: threads and can fill no others: the shared ones also sign people in.
_LOOKUPS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="public-document")


class DocumentRefused(Exception):
    """The document was not read. ``reason`` is a fixed word for the log; a page
    shown to the person who sent the address says nothing about it."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _checked(url: str) -> ValidatedPublicUrl:
    try:
        checked = _validate_public_https_url(
            url, label="Document address", host_label="Document host",
            credential_advice="The address must not contain a credential",
            internal_advice="The address must be public")
    except PublicUrlRefusal as refusal:
        raise DocumentRefused(refusal.kind) from None
    if checked.port != 443 or urlsplit(checked.url).fragment:
        raise DocumentRefused("invalid")
    return checked


async def fetch(url: str, *, max_bytes: int, seconds: float) -> bytes:
    """The document's bytes, or ``DocumentRefused``. ``seconds`` covers the name
    lookup, the connection and the body together."""
    try:
        async with asyncio.timeout(seconds):
            checked = await asyncio.get_running_loop().run_in_executor(_LOOKUPS, _checked, url)
            return await _read(checked, max_bytes, seconds)
    except TimeoutError:
        raise DocumentRefused("timeout") from None


async def _read(checked: ValidatedPublicUrl, max_bytes: int, seconds: float) -> bytes:
    refused = "unreachable"
    async with a2a_client._http_client(httpx.Timeout(seconds)) as client:
        for address in checked.addresses[:_MAX_ADDRESSES]:
            try:
                return await a2a_client._read_capped(
                    client, "GET", a2a_client._pinned_url(checked.url, address),
                    sni=checked.hostname, host_header=checked.hostname, max_bytes=max_bytes,
                    headers={"Accept": "application/json", "User-Agent": "Trinity/1"},
                    error_prefix="document")
            except a2a_client.A2ACallError as error:
                refused = error.reason
                if refused != "document_unreachable":
                    break
    logger.info("[public_document] %s was not read: %s", checked.hostname, refused)
    raise DocumentRefused(refused)
