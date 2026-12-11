"""GCHAT-001 — the Google service-account JWT bearer grant (no network).

Covers `services/google_chat_auth.py`:

- a service-account key is parsed and validated (type, email, PEM, token URI);
- the RS256 assertion carries the claims Google's token endpoint requires and
  verifies against the key's own public half;
- the token exchange posts a JWT bearer grant and the token is cached until
  shortly before it expires;
- the private key never reaches a repr, an exception message or a log line.

A throwaway RSA key is generated per module; nothing here talks to Google.
"""

import base64
import json
import logging

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from services import google_chat_auth as auth

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def sa_json(rsa_key):
    pem = rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "project_id": "example-project",
        "private_key_id": "kid-0001",
        "private_key": pem,
        "client_email": "trinity-chat@example-project.iam.gserviceaccount.com",
        "client_id": "1234567890",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def _b64d(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


class TestParseServiceAccountKey:
    def test_accepts_a_json_string_and_a_dict(self, sa_json):
        a = auth.parse_service_account_key(json.dumps(sa_json))
        b = auth.parse_service_account_key(sa_json)
        assert a.client_email == b.client_email == sa_json["client_email"]
        assert a.private_key_id == "kid-0001"
        assert a.project_id == "example-project"
        assert a.token_uri == auth.GOOGLE_TOKEN_URI

    @pytest.mark.parametrize(
        "mutate, needle",
        [
            (lambda d: d.update(type="authorized_user"), "service_account"),
            (lambda d: d.pop("client_email"), "client_email"),
            (lambda d: d.update(private_key="not a key"), "private_key"),
            (lambda d: d.update(token_uri="https://attacker.example.com/token"), "token_uri"),
        ],
    )
    def test_refuses_a_key_that_is_not_a_usable_service_account(self, sa_json, mutate, needle):
        bad = dict(sa_json)
        mutate(bad)
        with pytest.raises(auth.GoogleServiceAccountError) as e:
            auth.parse_service_account_key(bad)
        assert needle in str(e.value)

    def test_refuses_text_that_is_not_json(self):
        with pytest.raises(auth.GoogleServiceAccountError):
            auth.parse_service_account_key("{not json")

    def test_the_private_key_is_never_in_repr_or_errors(self, sa_json):
        key = auth.parse_service_account_key(sa_json)
        body = sa_json["private_key"].splitlines()[1]
        assert body not in repr(key)
        assert body not in str(key)
        bad = dict(sa_json, token_uri="https://attacker.example.com/token")
        with pytest.raises(auth.GoogleServiceAccountError) as e:
            auth.parse_service_account_key(bad)
        assert body not in str(e.value)


class TestJwtAssertion:
    def test_claims_and_header(self, sa_json):
        key = auth.parse_service_account_key(sa_json)
        jwt = auth.build_jwt_assertion(key, auth.DEFAULT_SCOPES, now=1_700_000_000)
        header_s, claims_s, _sig = jwt.split(".")
        header = json.loads(_b64d(header_s))
        claims = json.loads(_b64d(claims_s))
        assert header == {"alg": "RS256", "typ": "JWT", "kid": "kid-0001"}
        assert claims == {
            "iss": sa_json["client_email"],
            "scope": "https://www.googleapis.com/auth/chat.bot https://www.googleapis.com/auth/pubsub",
            "aud": "https://oauth2.googleapis.com/token",
            "iat": 1_700_000_000,
            "exp": 1_700_000_000 + 3600,
        }

    def test_signature_verifies_with_the_public_key(self, sa_json, rsa_key):
        key = auth.parse_service_account_key(sa_json)
        jwt = auth.build_jwt_assertion(key, auth.DEFAULT_SCOPES, now=1_700_000_000)
        header_s, claims_s, sig_s = jwt.split(".")
        rsa_key.public_key().verify(
            _b64d(sig_s),
            f"{header_s}.{claims_s}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )  # raises InvalidSignature on mismatch

    def test_segments_are_unpadded_base64url(self, sa_json):
        key = auth.parse_service_account_key(sa_json)
        jwt = auth.build_jwt_assertion(key, ["s"], now=1)
        assert "=" not in jwt and "+" not in jwt and "/" not in jwt


@pytest.mark.asyncio
class TestTokenExchange:
    async def test_posts_a_jwt_bearer_grant_and_caches(self, sa_json):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"access_token": "ya29.test-token", "expires_in": 3599, "token_type": "Bearer"})

        clock = [1_700_000_000.0]
        cache = auth.AccessTokenCache(clock=lambda: clock[0])
        key = auth.parse_service_account_key(sa_json)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            t1 = await cache.get_token(key, client=client)
            t2 = await cache.get_token(key, client=client)
            assert t1 == t2 == "ya29.test-token"
            assert len(calls) == 1
            form = dict(x.split("=", 1) for x in calls[0].content.decode().split("&"))
            assert form["grant_type"] == "urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"
            assert form["assertion"].count(".") == 2
            assert str(calls[0].url) == auth.GOOGLE_TOKEN_URI

            # Near expiry the cache refreshes rather than handing out a dying token.
            clock[0] += 3599 - 30
            await cache.get_token(key, client=client)
            assert len(calls) == 2

    async def test_a_refused_grant_raises_without_the_key(self, sa_json, caplog):
        def handler(request):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid JWT Signature."})

        cache = auth.AccessTokenCache()
        key = auth.parse_service_account_key(sa_json)
        body = sa_json["private_key"].splitlines()[1]
        caplog.set_level(logging.DEBUG)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(auth.GoogleAuthError) as e:
                await cache.get_token(key, client=client)
        assert "invalid_grant" in str(e.value)
        assert body not in str(e.value)
        assert body not in caplog.text
