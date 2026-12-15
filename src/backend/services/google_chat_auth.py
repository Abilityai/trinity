"""Google service-account authentication for the Google Chat channel (GCHAT-001).

Mints OAuth2 access tokens for a Google service account with the JWT bearer
grant (RFC 7523): an RS256-signed assertion, built and signed here with the
`cryptography` package already in the backend image, is exchanged at Google's
token endpoint for a short-lived bearer token. No Google client library is
needed.

Security properties:

- The private key lives only inside a `ServiceAccountKey` whose `repr`/`str`
  never shows it, and no error message or log line here includes it.
- The token endpoint is pinned to `https://oauth2.googleapis.com/token`. A key
  file names its own `token_uri`; trusting it would let a crafted key send the
  signed assertion anywhere, so any other value is refused.
- Tokens are cached in-process per service account until shortly before they
  expire. Each uvicorn worker keeps its own cache, which costs at most one
  extra token mint per worker per hour.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Optional, Tuple, Union

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

logger = logging.getLogger(__name__)

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
CHAT_SCOPE = "https://www.googleapis.com/auth/chat.bot"
PUBSUB_SCOPE = "https://www.googleapis.com/auth/pubsub"
DEFAULT_SCOPES: Tuple[str, ...] = (CHAT_SCOPE, PUBSUB_SCOPE)

ASSERTION_LIFETIME_SECONDS = 3600
# Refresh this long before Google's stated expiry so a token never dies mid-call.
REFRESH_MARGIN_SECONDS = 120
TOKEN_HTTP_TIMEOUT_SECONDS = 15


class GoogleServiceAccountError(ValueError):
    """The supplied service-account key is not usable. Never carries the key."""


class GoogleAuthError(RuntimeError):
    """Google refused or failed the token exchange. Never carries the key."""


@dataclass(frozen=True)
class ServiceAccountKey:
    """A parsed service-account key. The private key is hidden from repr."""

    client_email: str
    private_key_id: str
    project_id: Optional[str]
    token_uri: str
    private_key_pem: str = field(repr=False)

    def __str__(self) -> str:
        return f"ServiceAccountKey({self.client_email})"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def parse_service_account_key(raw: Union[str, bytes, dict]) -> ServiceAccountKey:
    """Parse and validate a service-account key JSON (string or dict).

    Raises `GoogleServiceAccountError` naming the problem, never the value.
    """
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise GoogleServiceAccountError(
                "The service-account key is not valid JSON. Paste the whole key file "
                "downloaded from Google Cloud (IAM > Service accounts > Keys)."
            ) from None
    else:
        data = raw
    if not isinstance(data, dict):
        raise GoogleServiceAccountError("The service-account key must be a JSON object.")
    if data.get("type") != "service_account":
        raise GoogleServiceAccountError(
            'The key\'s "type" must be "service_account"; this looks like a different '
            "kind of Google credential."
        )
    client_email = data.get("client_email")
    if not isinstance(client_email, str) or "@" not in client_email:
        raise GoogleServiceAccountError('The key is missing "client_email".')
    private_key_id = data.get("private_key_id")
    if not isinstance(private_key_id, str) or not private_key_id:
        raise GoogleServiceAccountError('The key is missing "private_key_id".')
    token_uri = data.get("token_uri") or GOOGLE_TOKEN_URI
    if token_uri != GOOGLE_TOKEN_URI:
        raise GoogleServiceAccountError(
            f'The key\'s "token_uri" must be {GOOGLE_TOKEN_URI}; other token endpoints are refused.'
        )
    pem = data.get("private_key")
    if not isinstance(pem, str) or not pem.strip():
        raise GoogleServiceAccountError('The key is missing "private_key".')
    try:
        loaded = serialization.load_pem_private_key(pem.encode(), password=None)
    except Exception:
        raise GoogleServiceAccountError(
            'The key\'s "private_key" is not a readable PEM private key.'
        ) from None
    if not isinstance(loaded, rsa.RSAPrivateKey):
        raise GoogleServiceAccountError('The key\'s "private_key" must be an RSA key.')
    project_id = data.get("project_id")
    return ServiceAccountKey(
        client_email=client_email,
        private_key_id=private_key_id,
        project_id=project_id if isinstance(project_id, str) else None,
        token_uri=token_uri,
        private_key_pem=pem,
    )


def build_jwt_assertion(key: ServiceAccountKey, scopes: Iterable[str], now: Optional[int] = None) -> str:
    """Build the RS256-signed JWT for the bearer grant."""
    issued = int(time.time() if now is None else now)
    header = {"alg": "RS256", "typ": "JWT", "kid": key.private_key_id}
    claims = {
        "iss": key.client_email,
        "scope": " ".join(scopes),
        "aud": key.token_uri,
        "iat": issued,
        "exp": issued + ASSERTION_LIFETIME_SECONDS,
    }
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    private_key = serialization.load_pem_private_key(key.private_key_pem.encode(), password=None)
    signature = private_key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return signing_input + "." + _b64url(signature)


class AccessTokenCache:
    """Per-process access-token cache keyed by (service account, key id, scopes)."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._tokens: Dict[Tuple[str, str, Tuple[str, ...]], Tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    def invalidate(self, client_email: Optional[str] = None) -> None:
        if client_email is None:
            self._tokens.clear()
            return
        for k in [k for k in self._tokens if k[0] == client_email]:
            self._tokens.pop(k, None)

    async def get_token(
        self,
        key: ServiceAccountKey,
        scopes: Iterable[str] = DEFAULT_SCOPES,
        client: Optional[httpx.AsyncClient] = None,
    ) -> str:
        scope_t = tuple(scopes)
        cache_key = (key.client_email, key.private_key_id, scope_t)
        cached = self._tokens.get(cache_key)
        if cached and cached[1] - REFRESH_MARGIN_SECONDS > self._clock():
            return cached[0]
        async with self._lock:
            cached = self._tokens.get(cache_key)
            if cached and cached[1] - REFRESH_MARGIN_SECONDS > self._clock():
                return cached[0]
            token, expires_in = await self._exchange(key, scope_t, client)
            self._tokens[cache_key] = (token, self._clock() + expires_in)
            return token

    async def _exchange(self, key, scopes, client) -> Tuple[str, float]:
        assertion = build_jwt_assertion(key, scopes, now=int(self._clock()))
        form = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}
        owns = client is None
        http = client or httpx.AsyncClient(timeout=TOKEN_HTTP_TIMEOUT_SECONDS)
        try:
            resp = await http.post(GOOGLE_TOKEN_URI, data=form)
        except httpx.HTTPError as e:
            raise GoogleAuthError(
                f"Could not reach Google's token endpoint ({e.__class__.__name__})."
            ) from None
        finally:
            if owns:
                await http.aclose()
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or not body.get("access_token"):
            err = body.get("error") or f"HTTP {resp.status_code}"
            desc = body.get("error_description") or ""
            logger.warning("[google-chat] token exchange refused for %s: %s", key.client_email, err)
            raise GoogleAuthError(f"Google refused the service-account token: {err} {desc}".strip())
        try:
            expires_in = float(body.get("expires_in", 3600))
        except (TypeError, ValueError):
            expires_in = 3600.0
        return body["access_token"], expires_in


token_cache = AccessTokenCache()
