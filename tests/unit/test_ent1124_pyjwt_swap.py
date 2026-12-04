"""python-jose → PyJWT (abilityai/trinity-enterprise#1124, the python-jose part).

The backend image pinned `python-jose[cryptography]==3.3.0` (7 OSV advisories);
the latest release still carries two with no fixed version, so a bump cannot
clear it. PyJWT (2.14.0) was already in the image; it is pinned at 2.15.1 here,
which has no open advisory (2.14.0 has two, fixed in 2.15.0). The OSS backend now signs and
verifies every platform token with PyJWT; python-jose stays installed only while
a private module still imports it.

What this file pins:

* **No `jose` import** anywhere under `src/backend/` (the private submodule is
  not this PR's) nor under `tests/`, by `import` or by name through
  `importlib`. A test that kept importing `jose` would go green on CI and red
  the day the pin is dropped. An installed environment under the walked tree
  (`tests/.venv`, which `tests/README.md` has a contributor create) is not read.
* **Every `jwt.decode` in the OSS backend names the algorithm** as the explicit
  list `[ALGORITHM]`, or disables signature verification explicitly — never
  `algorithms=None`, never the header's own `alg`. The library is imported
  plainly as `jwt`, because that name is how these guards find its calls, and
  the unverified reads are the two that are meant, counted per file.
* **Tokens issued before the swap stay valid.** The two libraries produce the
  same bytes for the same claims, so a token of every kind the platform mints
  (session, MFA challenge, Workspace session, event loopback), minted once with
  python-jose 3.3.0 — the image's exact pin — and stored here as a fixture,
  still decodes; otherwise the upgrade signs every person out. PyJWT also
  reproduces every one of those fixtures byte for byte, which is the rollback
  half: the old library is handed the bytes it would have written itself.
* **What refuses a token is its signature, its algorithm and its expiry.**
  Every door is first shown a token it accepts, signed by the code under test,
  and then the same claims signed with another key, signed with another HMAC
  algorithm, unsigned (`alg=none`), edited after signing, and expired.
* **PyJWT is pinned identically** in the image, in the test requirements and in
  the environment running this file — the version these assertions are about.
* **A bad token is a `None`/401, never a 500**, at every decode helper and both
  auth routes: expired, wrong key, malformed, empty, `None`, `alg=none`, a
  different HMAC algorithm, an MCP-key-shaped bearer. PyJWT's failures are all
  `PyJWTError` subclasses (`InvalidKeyError` is NOT an `InvalidTokenError`, so
  the catch must be the base class — pinned with a key PyJWT will not sign
  with).
* **The unverified reads stay unverified.** `PUT /api/users/me/password` copies
  the `mode` claim out of the caller's bearer without checking it (the bearer
  was already verified by the auth dependency), so an expired or foreign token
  must still yield its `mode`, and garbage must yield `None`, not an error.
* **The header is unchanged**: `{"alg": "HS256", "typ": "JWT"}`.
* **A token of another kind is not a session**
  (abilityai/trinity-enterprise#1459). The socket decoder and
  `GET /api/auth/validate` refuse a well-signed token that carries a `scope`
  claim, the three kinds the backend mints and one nobody mints, and the
  session of a deactivated account; a plain session and the SPA's session are
  still accepted at both.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import json
import os
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("SECRET_KEY", "x" * 32)
os.environ.setdefault("INTERNAL_API_SECRET", "y" * 32)
os.environ.setdefault(
    "TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1124.db")
)
os.environ.setdefault(
    "LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1124-logs")
)

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "src" / "backend"
TESTS = REPO / "tests"

if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytestmark = pytest.mark.unit


# =============================================================================
# Static guards
# =============================================================================

# An installed environment inside the walked tree is other people's code:
# `tests/README.md` has a contributor create `tests/.venv`, and a guard that
# reads it is red on their machine and green on CI.
INSTALLED = frozenset({".venv", "venv", "site-packages", "node_modules"})


def _python_files(root: Path, *, skip_parts: frozenset[str]) -> list[Path]:
    skip = skip_parts | INSTALLED
    out = []
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root).parts
        if any(part in skip for part in rel[:-1]):
            continue
        out.append(p)
    return out


def _rel(path: Path) -> str:
    try:
        return path.relative_to(REPO).as_posix()
    except ValueError:  # a synthetic file the guards are tested on
        return path.name


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _is_python_jose(module: object) -> bool:
    return isinstance(module, str) and (module == "jose" or module.startswith("jose."))


def _jose_imports(path: Path) -> list[str]:
    """`import jose`, `from jose import …`, `from jose.x import …`, and the same
    module loaded by name (`importlib.import_module("jose")`, `__import__`,
    `pytest.importorskip`) — the python-jose distribution. `from services.aauth
    import jose` is the project's own Ed25519 JWS module and does not count."""
    hits = []
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_python_jose(alias.name):
                    hits.append(f"{_rel(path)}:{node.lineno}")
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and _is_python_jose(node.module or ""):
                hits.append(f"{_rel(path)}:{node.lineno}")
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            first = node.args[0]
            if (name in ("import_module", "__import__", "importorskip")
                    and isinstance(first, ast.Constant) and _is_python_jose(first.value)):
                hits.append(f"{_rel(path)}:{node.lineno}")
    return hits


@pytest.mark.parametrize("source", [
    "import jose\n",
    "import jose.jwt as j\n",
    "from jose import jwt\n",
    "from jose.exceptions import JWTError\n",
    "import importlib\nlib = importlib.import_module('jose')\n",
    "lib = __import__('jose.jwt')\n",
    "import pytest\nlib = pytest.importorskip('jose')\n",
])
def test_the_jose_guard_sees_every_way_to_load_the_library(tmp_path, source):
    module = tmp_path / "m.py"
    module.write_text(source)
    assert _jose_imports(module) != []


def test_the_projects_own_jose_module_is_not_python_jose(tmp_path):
    module = tmp_path / "m.py"
    module.write_text(
        "from services.aauth import jose\n"
        "import importlib\nlib = importlib.import_module('services.aauth.jose')\n"
    )
    assert _jose_imports(module) == []


def test_the_guards_do_not_read_an_installed_environment(tmp_path):
    for installed in (".venv/lib/python3.13/site-packages/jose", "venv/jose", "node_modules/x"):
        (tmp_path / installed).mkdir(parents=True)
        (tmp_path / installed / "jwt.py").write_text("import jose\n")
    (tmp_path / "unit").mkdir()
    (tmp_path / "unit" / "test_mine.py").write_text("import jwt\n")
    assert [f.name for f in _python_files(tmp_path, skip_parts=frozenset())] == ["test_mine.py"]


def test_the_oss_backend_imports_no_python_jose():
    """`enterprise/` is the private submodule — its own repo moves it."""
    offenders = []
    for p in _python_files(BACKEND, skip_parts=frozenset({"enterprise"})):
        offenders += _jose_imports(p)
    assert offenders == [], (
        "python-jose is still imported by the OSS backend; swap to PyJWT "
        "(`import jwt`, `except jwt.PyJWTError`):\n  " + "\n  ".join(offenders)
    )


def test_no_test_imports_python_jose():
    """Pre-swap compatibility is proven with FIXTURES minted once by python-jose
    3.3.0 (below), so no test needs the old library: a live import would run the
    test floor's version against the image's, and would turn the proof into a
    silent skip or a red suite the day the pin is dropped."""
    offenders = []
    for p in _python_files(TESTS, skip_parts=frozenset()):
        offenders += _jose_imports(p)
    assert offenders == [], (
        "a test still imports python-jose; mint and read with PyJWT "
        "(`import jwt`; unverified read: `jwt.decode(t, options={'verify_signature': False})`):\n  "
        + "\n  ".join(offenders)
    )


def _names_algorithm(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "ALGORITHM") or (
        isinstance(node, ast.Attribute) and node.attr == "ALGORITHM"
    )


def _disables_signature_check(options: ast.AST) -> bool:
    if not isinstance(options, ast.Dict):
        return False
    for k, v in zip(options.keys, options.values):
        if (isinstance(k, ast.Constant) and k.value == "verify_signature"
                and isinstance(v, ast.Constant) and v.value is False):
            return True
    return False


def _jwt_calls(path: Path, attr: str):
    for node in ast.walk(_parse(path)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == attr
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "jwt"):
            yield node


def test_every_jwt_decode_in_the_oss_backend_names_the_algorithm_or_disables_verification_explicitly():
    """`algorithms=[ALGORITHM]` is the whole defence against `alg=none` and
    algorithm confusion; a decode that omits it, or passes `None`, would let the
    token's own header pick. The only other acceptable shape is the deliberate
    unverified read, spelled out as `options={"verify_signature": False}`."""
    bad = []
    for p in _python_files(BACKEND, skip_parts=frozenset({"enterprise", "aauth"})):
        for call in _jwt_calls(p, "decode"):
            kw = {k.arg: k.value for k in call.keywords}
            explicit_alg = (
                isinstance(kw.get("algorithms"), ast.List)
                and len(kw["algorithms"].elts) == 1
                and _names_algorithm(kw["algorithms"].elts[0])
            )
            unverified = _disables_signature_check(kw.get("options"))
            if len(call.args) > 2 or not (explicit_alg or unverified):
                bad.append(f"{_rel(p)}:{call.lineno}")
        for call in _jwt_calls(p, "encode"):
            kw = {k.arg: k.value for k in call.keywords}
            if len(call.args) > 2 or not _names_algorithm(kw.get("algorithm")):
                bad.append(f"{_rel(p)}:{call.lineno} (encode)")
    assert bad == [], "jwt call without an explicit `[ALGORITHM]`:\n  " + "\n  ".join(bad)


def _jwt_import_evasions(path: Path) -> list[str]:
    """The call guard above finds the library by the name `jwt`. An alias
    (`import jwt as j`), a submodule, or a bare function (`from jwt import
    decode`) would walk past it, so the OSS backend imports the module plainly
    and takes only exception and warning classes by name."""
    hits = []
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliased = alias.name == "jwt" and alias.asname not in (None, "jwt")
                if aliased or alias.name.startswith("jwt."):
                    hits.append(f"{_rel(path)}:{node.lineno}")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            mod = node.module or ""
            if mod == "jwt" or mod.startswith("jwt."):
                if any(not a.name.endswith(("Error", "Warning")) for a in node.names):
                    hits.append(f"{_rel(path)}:{node.lineno}")
    return hits


@pytest.mark.parametrize("source, evades", [
    ("import jwt\n", False),
    ("import jwt\nfrom jwt import PyJWTError, InsecureKeyLengthWarning\n", False),
    ("import jwt as tokens\n", True),
    ("import jwt.api_jwt\n", True),
    ("from jwt import decode\n", True),
    ("from jwt import PyJWTError, decode as read\n", True),
    ("from jwt.api_jwt import decode_complete\n", True),
])
def test_the_import_shape_guard_tells_a_plain_import_from_one_the_call_guard_cannot_see(tmp_path, source, evades):
    module = tmp_path / "m.py"
    module.write_text(source)
    assert bool(_jwt_import_evasions(module)) is evades


def test_the_oss_backend_imports_pyjwt_only_as_jwt():
    offenders = []
    for p in _python_files(BACKEND, skip_parts=frozenset({"enterprise", "aauth"})):
        offenders += _jwt_import_evasions(p)
    assert offenders == [], (
        "import the library as plain `import jwt` (exception classes may be named): the "
        "algorithm guard recognises a call by that name\n  " + "\n  ".join(offenders)
    )


# The two reads that are unverified on purpose. A third is a decision, so it is
# an edit to this table and not a shape the algorithm guard waves through.
UNVERIFIED_READS = {
    # copies `mode` out of a bearer the auth dependency has already verified
    "src/backend/routers/users.py": 1,
    # reads the `jti` of the token minted on the line above it
    "src/backend/services/password_service.py": 1,
}


def test_the_unverified_reads_are_the_two_that_are_meant():
    found = {}
    for p in _python_files(BACKEND, skip_parts=frozenset({"enterprise", "aauth"})):
        unverified = [
            call for call in _jwt_calls(p, "decode")
            if _disables_signature_check({k.arg: k.value for k in call.keywords}.get("options"))
        ]
        if unverified:
            found[_rel(p)] = len(unverified)
    assert found == UNVERIFIED_READS


# =============================================================================
# Behaviour
# =============================================================================

@pytest.fixture()
def deps(monkeypatch):
    """`dependencies` with a fake Redis, a one-user database and the default
    Workspace-session policy. Resolved through `sys.modules` (the unit conftest
    restores the module between tests; a bare import can hand back a different
    object than the one the routers hold — learnings 2026-09-23)."""
    import importlib
    importlib.import_module("dependencies")
    mod = sys.modules["dependencies"]

    import fakeredis
    fake = fakeredis.FakeRedis()
    monkeypatch.setattr(mod, "get_breaker_redis", lambda: fake)
    monkeypatch.setattr(mod, "_portal_session_policy", lambda: (7 * 86400, 30 * 86400))
    users = {
        "alice": {"id": 7, "username": "alice", "email": "alice@example.com",
                  "role": "admin", "suspended_at": None},
    }
    monkeypatch.setattr(mod, "db", SimpleNamespace(
        get_user_by_username=users.get,
        # a bearer the JWT path refuses is tried as an MCP key next; none exists
        validate_mcp_api_key=lambda token: None,
    ))
    return mod


def _b64u(obj: dict) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _bad_tokens() -> dict[str, object]:
    """Every shape a decode helper must answer with None, never an exception."""
    import jwt as pyjwt
    from config import ALGORITHM, SECRET_KEY
    now = int(time.time())
    return {
        "expired": pyjwt.encode({"sub": "alice", "exp": now - 1}, SECRET_KEY, algorithm=ALGORITHM),
        "wrong_key": pyjwt.encode({"sub": "alice", "exp": now + 300}, "k" * 32, algorithm=ALGORITHM),
        "malformed": "not.a.jwt",
        "two_segments": _b64u({"alg": "HS256", "typ": "JWT"}) + "." + _b64u({"sub": "alice"}),
        "empty": "",
        "none": None,
        "alg_none": _b64u({"alg": "none", "typ": "JWT"}) + "." + _b64u({"sub": "alice", "exp": now + 300}) + ".",
        "other_hmac": pyjwt.encode({"sub": "alice", "exp": now + 300}, SECRET_KEY, algorithm="HS512"),
        "mcp_key_shaped": "trinity_mcp_" + "a" * 43,
        # #4872: a string that does not encode as UTF-8 (a JSON message can
        # carry one); the library raises UnicodeEncodeError, not a PyJWTError.
        "lone_surrogate": "\ud800",
    }


BAD_KINDS = ("expired", "wrong_key", "malformed", "two_segments", "empty", "none",
             "alg_none", "other_hmac", "mcp_key_shaped", "lone_surrogate")


def test_the_bad_token_matrix_is_the_one_the_parametrize_reads():
    assert set(_bad_tokens()) == set(BAD_KINDS)


DECODE_HELPERS = (
    ("decode_token", None),
    ("decode_mfa_challenge", None),
    ("decode_portal_session", None),
    ("portal_session_minted_by", None),
    ("portal_session_is_interactive", False),
    ("portal_session_needs_rotation", False),
    ("renew_portal_session", None),
)


@pytest.mark.parametrize("kind", BAD_KINDS)
@pytest.mark.parametrize("helper,refusal", DECODE_HELPERS, ids=[h for h, _ in DECODE_HELPERS])
def test_a_bad_token_is_refused_quietly_at_every_decode_helper(deps, helper, refusal, kind):
    token = _bad_tokens()[kind]
    assert getattr(deps, helper)(token) is refusal


@pytest.mark.parametrize("kind", BAD_KINDS)
def test_the_validate_route_answers_401_to_a_bad_token(deps, kind):
    """`GET /api/auth/validate` answers whether a bearer is a live platform
    session (written for nginx `auth_request`; the MCP server validates its keys
    through `/api/mcp/validate`)."""
    from fastapi import HTTPException
    from routers import auth as auth_router
    token = _bad_tokens()[kind]
    request = SimpleNamespace(
        headers={"Authorization": f"Bearer {token}"} if token is not None else {},
        cookies={}, query_params={},
    )
    with pytest.raises(HTTPException) as e:
        asyncio.run(auth_router.validate_token(request))
    assert e.value.status_code == 401


@pytest.mark.parametrize("kind", BAD_KINDS)
def test_logout_with_a_bearer_that_is_not_a_session_token_is_a_quiet_no_op(deps, kind):
    """An MCP API key authenticates `get_current_user` too but carries no
    `jti`; `POST /api/auth/logout` must answer `logged_out`, not 500."""
    from routers import auth as auth_router
    principal = SimpleNamespace(username="alice")
    out = asyncio.run(auth_router.logout(current_user=principal, token=_bad_tokens()[kind]))
    assert out == {"status": "logged_out"}


# -----------------------------------------------------------------------------
# What refuses a token is its signature, its algorithm and its expiry
#
# The matrix above hands every helper tokens it refuses on their CLAIMS alone (a
# `{sub, exp}` token is no Workspace session, whoever signed it), so most of it
# stays green with signature verification switched off. Here every door is
# first shown a token it ACCEPTS — signed by the code under test — and then the
# same claims forged five ways. The control is what makes each refusal mean
# something.
# -----------------------------------------------------------------------------
FORGERIES = ("wrong_key", "other_hmac", "alg_none", "edited_after_signing", "expired")


def _minted(deps, kind: str) -> str:
    if kind == "session":
        return deps.create_access_token({"sub": "alice"}, timedelta(minutes=5), mode="admin")
    if kind == "mfa":
        return deps.create_mfa_challenge_token("alice", mode="email")
    if kind == "loopback":
        return deps.create_access_token(
            {"sub": "alice", "scope": deps.EVENT_LOOPBACK_SCOPE, "source_agent": "scout"},
            timedelta(minutes=5))
    if kind == "portal":
        # Signed in long enough ago to be worth rotating, so the rotation check
        # has a True to lose as well.
        idle_s, _ = deps._portal_session_policy()
        then = int(time.time()) - idle_s + 3600
        return deps.create_access_token(
            {"scope": deps.PORTAL_SESSION_SCOPE, "email": "bob@example.com", "iat": then, "sst": then,
             "minted_by": "code", "interactive": True},
            timedelta(minutes=5), mode="email")
    raise AssertionError(kind)


def _forge(deps, valid: str, how: str) -> str:
    """The claims of `valid`, in a token the backend did not sign that way."""
    import jwt as pyjwt
    claims = pyjwt.decode(valid, options={"verify_signature": False})
    head, body, signature = valid.split(".")
    if how == "wrong_key":
        return pyjwt.encode(claims, "k" * 32, algorithm=deps.ALGORITHM)
    if how == "other_hmac":
        return pyjwt.encode(claims, deps.SECRET_KEY, algorithm="HS512")
    if how == "alg_none":
        return _b64u({"alg": "none", "typ": "JWT"}) + "." + body + "."
    if how == "edited_after_signing":
        return head + "." + _b64u({**claims, "exp": claims["exp"] + 60}) + "." + signature
    if how == "expired":
        return pyjwt.encode({**claims, "exp": int(time.time()) - 1}, deps.SECRET_KEY, algorithm=deps.ALGORITHM)
    raise AssertionError(how)


def _resolve(deps, token):
    """The credential resolution every platform route and Workspace door shares."""
    from fastapi import HTTPException
    request = SimpleNamespace(method="POST", scope={"path": "/api/agents/scribe/task"},
                              headers={}, client=None)
    try:
        return asyncio.run(deps.resolve_platform_user_unfloored(request, token))
    except HTTPException as refused:
        return refused.status_code


def _validate(deps, token, carrier: str = "header"):
    from fastapi import HTTPException
    from routers import auth as auth_router
    request = SimpleNamespace(
        headers={"Authorization": f"Bearer {token}"} if carrier == "header" else {},
        cookies={"token": token} if carrier == "cookie" else {},
        query_params={"token": token} if carrier == "query" else {},
    )
    try:
        return asyncio.run(auth_router.validate_token(request))
    except HTTPException as refused:
        return refused.status_code


def _logout_revokes(deps, token) -> bool:
    """Whether signing out with this bearer puts its `jti` on the revocation list."""
    import jwt as pyjwt
    from routers import auth as auth_router
    jti = pyjwt.decode(token, options={"verify_signature": False})["jti"]
    out = asyncio.run(auth_router.logout(current_user=SimpleNamespace(username="alice"), token=token))
    assert out == {"status": "logged_out"}
    return deps.is_token_revoked(jti)


# door: (the token kind it serves, the call, what an accepted token looks like)
DOORS = {
    "decode_token": ("session", lambda d, t: d.decode_token(t),
                     lambda r: bool(r) and r["sub"] == "alice"),
    "platform_credential": ("session", _resolve,
                            lambda r: getattr(r, "username", None) == "alice"),
    "platform_credential_loopback": ("loopback", _resolve,
                                     lambda r: getattr(r, "is_event_loopback", None) is True),
    "validate_route": ("session", _validate,
                       lambda r: r == {"status": "valid", "user": "alice"}),
    "logout": ("session", _logout_revokes, lambda r: r is True),
    "decode_mfa_challenge": ("mfa", lambda d, t: d.decode_mfa_challenge(t),
                             lambda r: r == {"username": "alice", "mode": "email"}),
    "decode_portal_session": ("portal", lambda d, t: d.decode_portal_session(t),
                              lambda r: r == "bob@example.com"),
    "portal_session_minted_by": ("portal", lambda d, t: d.portal_session_minted_by(t),
                                 lambda r: r == "code"),
    "portal_session_is_interactive": ("portal", lambda d, t: d.portal_session_is_interactive(t),
                                      lambda r: r is True),
    "portal_session_needs_rotation": ("portal", lambda d, t: d.portal_session_needs_rotation(t),
                                      lambda r: r is True),
    "renew_portal_session": ("portal", lambda d, t: d.renew_portal_session(t),
                             lambda r: isinstance(r, str) and r.count(".") == 2),
}


@pytest.fixture()
def doors(deps, monkeypatch):
    """`deps`, with the two auth routes on its one-user database and its fake
    revocation store. The router can hold helpers from another `dependencies`
    module object than the one `deps` patched (see `deps`), so they are pointed
    at this one: the validate route answers through `decode_token` (which reads
    the account and the revocation list), sign-out through `revoke_token_jti`.
    Sign-out's own `jwt.decode` is untouched."""
    from routers import auth as auth_router
    for helper in ("decode_token", "revoke_token_jti"):
        monkeypatch.setattr(auth_router, helper, getattr(deps, helper))
    return deps


@pytest.mark.parametrize("door", DOORS)
def test_every_door_accepts_a_token_the_backend_minted(doors, door):
    kind, call, accepted = DOORS[door]
    assert accepted(call(doors, _minted(doors, kind))), (
        "the control failed: without it the refusals below prove nothing"
    )


@pytest.mark.parametrize("how", FORGERIES)
@pytest.mark.parametrize("door", DOORS)
def test_the_same_claims_forged_are_refused_at_every_door(doors, door, how):
    kind, call, accepted = DOORS[door]
    forged = _forge(doors, _minted(doors, kind), how)
    assert not accepted(call(doors, forged))


def test_a_key_pyjwt_will_not_sign_with_is_a_refusal_not_an_error(doors, monkeypatch):
    """`InvalidKeyError` is a `PyJWTError` but not an `InvalidTokenError`. Behind
    a narrower catch, an operator who pastes a public key into `SECRET_KEY`
    turns every request that carries a JWT-shaped bearer into a 500 instead of
    a refusal."""
    import jwt as pyjwt
    from routers import auth as auth_router
    tokens = {kind: _minted(doors, kind) for kind in ("session", "mfa", "loopback", "portal")}
    # Assembled: a key-shaped literal in a public repository is a scanner finding.
    unusable = "ssh-" + "rsa " + "A" * 40
    with pytest.raises(pyjwt.InvalidKeyError) as refused:
        pyjwt.decode(tokens["session"], unusable, algorithms=["HS256"])
    assert not isinstance(refused.value, pyjwt.InvalidTokenError)

    monkeypatch.setattr(doors, "SECRET_KEY", unusable)
    monkeypatch.setattr(auth_router, "SECRET_KEY", unusable)
    for door, (kind, call, accepted) in DOORS.items():
        assert not accepted(call(doors, tokens[kind])), door


# -----------------------------------------------------------------------------
# A token of another kind is not a session (abilityai/trinity-enterprise#1459)
#
# A platform session carries no `scope` claim; every token the backend mints for
# another purpose carries one. Two doors answer "is this a signed-in person"
# outside the shared credential resolver: the socket decoder (`decode_token`,
# both terminal sockets) and `GET /api/auth/validate`. Both answer on the
# claim's PRESENCE, not on a list of names, so a kind nobody has minted yet is
# refused together with the three that exist.
#
# Every token below is signed by the code under test. The two Workspace tokens
# as minted carry no `sub` and are refused for that already; every other one
# names an existing, active account, so its kind is the only thing left to
# refuse it. The controls are `test_every_door_accepts_a_token_the_backend_minted`
# above (a plain session at both doors) and the sessions as sign-in mints them,
# below.
#
# The absent claim is the privileged value, so the other direction matters as
# much: every mint that is not a session must carry `scope`. The fixtures are
# built by the real mint functions where one exists (and asserted to carry the
# claim), and `MINT_SITES` at the end of this section counts the calls in the
# public backend that sign a token. The private module's mints are not in that
# count.
# -----------------------------------------------------------------------------
SESSION_DOORS = ("decode_token", "validate_route")
NOT_A_SESSION = ("mfa", "loopback", "loopback_as_dispatched", "portal", "portal_as_minted",
                 "portal_with_sub", "unlisted_scope", "empty_scope", "null_scope", "number_scope")
WITHOUT_A_SUB = ("portal", "portal_as_minted")


def _not_a_session(deps, kind: str, monkeypatch) -> str:
    if kind == "loopback_as_dispatched":
        # The token exactly as the event dispatcher mints it: no `jti`, no
        # `iat`, no `mode`, `sub` = the provisioned admin.
        from services import event_dispatch_service
        monkeypatch.setenv("ADMIN_USERNAME", "alice")
        return event_dispatch_service._get_internal_token("scout", 2)
    if kind == "portal_as_minted":
        return deps.create_portal_session_token("bob@example.com", mode="email", minted_by="code")
    if kind == "portal_with_sub":
        # A Workspace token carries no `sub` today, and that alone refuses it at
        # both doors. With one, only its kind is left.
        return deps.create_access_token(
            {"sub": "alice", "scope": deps.PORTAL_SESSION_SCOPE, "email": "bob@example.com"},
            timedelta(minutes=5), mode="email")
    if kind == "unlisted_scope":
        return deps.create_access_token(
            {"sub": "alice", "scope": "a_kind_nobody_mints_yet"}, timedelta(minutes=5), mode="admin")
    if kind == "empty_scope":
        # Presence, not value: a session has no `scope` claim at all.
        return deps.create_access_token({"sub": "alice", "scope": ""}, timedelta(minutes=5), mode="admin")
    if kind == "null_scope":
        return deps.create_access_token({"sub": "alice", "scope": None}, timedelta(minutes=5), mode="admin")
    if kind == "number_scope":
        return deps.create_access_token({"sub": "alice", "scope": 0}, timedelta(minutes=5), mode="admin")
    return _minted(deps, kind)


@pytest.mark.parametrize("kind", NOT_A_SESSION)
@pytest.mark.parametrize("door", SESSION_DOORS)
def test_a_token_of_another_kind_is_not_a_session(doors, monkeypatch, door, kind):
    _, call, accepted = DOORS[door]
    token = _not_a_session(doors, kind, monkeypatch)
    import jwt as pyjwt
    claims = pyjwt.decode(token, doors.SECRET_KEY, algorithms=[doors.ALGORITHM])
    assert "scope" in claims, "the fixture must be a well-signed token of another kind"
    assert claims.get("sub") == (None if kind in WITHOUT_A_SUB else "alice"), (
        "the fixture must name the active account, or the refusal could be the missing account"
    )
    result = call(doors, token)
    assert not accepted(result)
    assert result in (None, 401), "a refusal, never an error"


@pytest.mark.parametrize("kind", ("mfa", "portal", "portal_as_minted", "portal_with_sub",
                                  "unlisted_scope", "empty_scope", "null_scope", "number_scope"))
def test_the_shared_resolver_refuses_every_scoped_token_but_the_loopback(doors, monkeypatch, kind):
    """The door in front of every HTTP route applies the same rule, with one
    exception it fences to one route: the loopback. The controls are the
    `platform_credential` rows above (a session resolves) and
    `platform_credential_loopback` (the loopback resolves on its route)."""
    assert _resolve(doors, _not_a_session(doors, kind, monkeypatch)) == 401


def test_the_shared_resolver_refuses_it_whatever_the_role_of_the_account(doors, monkeypatch):
    """The rule does not look at the role. The same account's session resolves first."""
    row = dict(doors.db.get_user_by_username("alice"), role="creator")
    monkeypatch.setattr(doors.db, "get_user_by_username", {"alice": row}.get)
    assert getattr(_resolve(doors, _minted(doors, "session")), "username", None) == "alice", "the control failed"
    for kind in ("unlisted_scope", "empty_scope"):
        assert _resolve(doors, _not_a_session(doors, kind, monkeypatch)) == 401, kind


def test_the_loopback_is_still_fenced_to_its_route_at_the_shared_resolver(doors):
    """Off its route the loopback is a 403 that says why, not the 401 of an
    unknown kind: the presence rule must not swallow the fence's own answer."""
    from fastapi import HTTPException
    request = SimpleNamespace(method="GET", scope={"path": "/api/agents"}, headers={}, client=None)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(doors.resolve_platform_user_unfloored(request, _minted(doors, "loopback")))
    assert refused.value.status_code == 403


@pytest.mark.parametrize("role", ["creator", "user"])
@pytest.mark.parametrize("door", SESSION_DOORS)
def test_the_kind_is_refused_whatever_the_role_of_the_account(doors, monkeypatch, door, role):
    """Neither door asks about the role (that is each terminal's own next step),
    so the kind is refused for an account that is not an admin as well. The same
    account's session is accepted first."""
    _, call, accepted = DOORS[door]
    row = dict(doors.db.get_user_by_username("alice"), role=role)
    monkeypatch.setattr(doors.db, "get_user_by_username", {"alice": row}.get)
    assert accepted(call(doors, _minted(doors, "session"))), "the control failed"
    for kind in ("loopback", "unlisted_scope"):
        result = call(doors, _not_a_session(doors, kind, monkeypatch))
        assert not accepted(result), kind
        assert result in (None, 401), kind


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("door", SESSION_DOORS)
def test_a_session_as_sign_in_mints_it_is_a_session(doors, door, interactive):
    """The other direction, with the claims the real builder returns (`sub`,
    plus `interactive` from the SPA) and the ones the signer adds (`mode`, `jti`,
    `iat`): none of them is a kind. If `_session_claims` ever put a `scope`
    claim on a session, both doors would refuse everyone who signs in, and this
    is the test that says so."""
    from routers import auth as auth_router
    _, call, accepted = DOORS[door]
    claims = auth_router._session_claims("alice", interactive=interactive)
    token = doors.create_access_token(claims, timedelta(minutes=5), mode="email" if interactive else "admin")
    assert accepted(call(doors, token))


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("door", SESSION_DOORS)
def test_a_signed_out_session_is_not_valid(doors, door, interactive):
    """#187: sign-out puts the token's `jti` on the revocation list. Both doors
    read that list in the decoder; the validate route has no check of its own.
    Each session shape sign-in mints is accepted first, then signed out through
    the real route."""
    from routers import auth as auth_router
    _, call, accepted = DOORS[door]
    token = doors.create_access_token(
        auth_router._session_claims("alice", interactive=interactive),
        timedelta(minutes=5), mode="email" if interactive else "admin")
    assert accepted(call(doors, token)), "the control failed"

    assert _logout_revokes(doors, token) is True
    result = call(doors, token)
    assert not accepted(result)
    assert result in (None, 401)


@pytest.mark.parametrize("door", SESSION_DOORS)
def test_the_session_of_a_deactivated_account_is_not_valid(doors, monkeypatch, door):
    """`users.suspended_at` (#995) ends a session at both doors, as it does at
    the shared resolver. Accepted first, so the refusal is that one field."""
    _, call, accepted = DOORS[door]
    token = _minted(doors, "session")
    assert accepted(call(doors, token)), "the control failed"

    row = dict(doors.db.get_user_by_username("alice"), suspended_at="2026-11-01T09:30:00Z")
    monkeypatch.setattr(doors.db, "get_user_by_username", {"alice": row}.get)
    result = call(doors, token)
    assert not accepted(result)
    assert result in (None, 401)


@pytest.mark.parametrize("carrier", ["header", "cookie", "query"])
def test_the_validate_route_asks_the_decoder_wherever_the_token_comes_from(doors, carrier):
    """The route reads the token from the `Authorization` header, a `token`
    cookie or a `token` query parameter. Each goes to the same decoder: a
    session is valid, a token of another kind is not, and the session is not
    valid any more once it is signed out."""
    session = _minted(doors, "session")
    assert _validate(doors, session, carrier) == {"status": "valid", "user": "alice"}
    for kind in ("loopback", "mfa"):
        assert _validate(doors, _minted(doors, kind), carrier) == 401, kind
    assert _logout_revokes(doors, session) is True
    assert _validate(doors, session, carrier) == 401


# Where the OSS backend signs a token, and of which kind. A session is the token
# WITHOUT a `scope` claim, so a mint for any other purpose that forgets the
# claim is a session at both doors above. A new call that signs a token is
# therefore a decision, and it is an edit to this table: "scoped" when the
# claims it signs include `scope`, "session" when they do not. A call the reader
# below cannot follow counts as "unreadable" and fails the guard until the code
# is written so that it can be read. The private module is outside this count.
MINT_SITES = {
    # the 2FA challenge, the Workspace session
    "src/backend/dependencies.py": {"scoped": 2},
    # password sign-in, email-code sign-in (both through `_session_claims`)
    "src/backend/routers/auth.py": {"session": 2},
    # the one session a password change keeps
    "src/backend/services/password_service.py": {"session": 1},
    # the event loopback
    "src/backend/services/event_dispatch_service.py": {"scoped": 1},
}
SIGNER = "create_access_token"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _has_scope_key(d: ast.Dict) -> bool:
    return any(isinstance(k, ast.Constant) and k.value == "scope" for k in d.keys)


def _readable_dict(node) -> bool:
    """A dict literal without a `**spread`: every key is there to read."""
    return isinstance(node, ast.Dict) and None not in node.keys


def _kind_of_local(fn, name: str) -> str:
    """The kind of the claims bound to `name` in `fn`: bound once, to a dict
    literal, with `name["scope"] = …` allowed only as a plain statement of the
    function body. Rebound, built another way or written on one branch only, it
    is not readable."""
    binds = [n for n in ast.walk(fn) if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)]
    if len(binds) != 1 or not _readable_dict(binds[0].value):
        return "unreadable"
    if _has_scope_key(binds[0].value):
        return "scoped"
    stores = [n for n in ast.walk(fn) if isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == name
        and isinstance(t.slice, ast.Constant) and t.slice.value == "scope" for t in n.targets)]
    if not stores:
        return "session"
    return "scoped" if all(store in fn.body for store in stores) else "unreadable"


def _kind_of_helper(helper) -> str:
    """The kind of the claims a helper returns: every `return` is a dict literal
    or a local that reads as one, and they all agree."""
    kinds = set()
    for ret in (n for n in ast.walk(helper) if isinstance(n, ast.Return)):
        if _readable_dict(ret.value):
            kinds.add("scoped" if _has_scope_key(ret.value) else "session")
        elif isinstance(ret.value, ast.Name):
            kinds.add(_kind_of_local(helper, ret.value.id))
        else:
            kinds.add("unreadable")
    return kinds.pop() if len(kinds) == 1 else "unreadable"


def _is_jwt_encode(node) -> bool:
    """`jwt.encode`, also reached through the package (`jwt.api_jwt.encode`,
    `jwt.PyJWT().encode`)."""
    if not (isinstance(node, ast.Attribute) and node.attr == "encode"):
        return False
    root = node.value
    while isinstance(root, (ast.Attribute, ast.Call)):
        root = root.value if isinstance(root, ast.Attribute) else root.func
    return isinstance(root, ast.Name) and root.id == "jwt"


def _mint_kinds(source: str) -> list[str]:
    """One entry per call in `source` that signs a token (`create_access_token(…)`
    or `jwt.encode(…)`, anywhere in the module except inside the signer itself),
    and one "unreadable" per other use of either name (an alias, a `partial`, the
    signer handed to a thread), which the reader cannot follow. The claims
    argument is followed one step: a dict literal, a local name, or a helper of
    the same module."""
    tree = ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    helpers: dict[str, list] = {}
    for node in ast.walk(tree):
        if isinstance(node, _FUNCTIONS):
            helpers.setdefault(node.name, []).append(node)

    def enclosing(node):
        while node in parent:
            node = parent[node]
            if isinstance(node, _FUNCTIONS):
                return node
        return None

    def kind(call, fn) -> str:
        keywords = {k.arg: k.value for k in call.keywords}
        claims = keywords.get("data") or keywords.get("payload") or (call.args[0] if call.args else None)
        if _readable_dict(claims):
            return "scoped" if _has_scope_key(claims) else "session"
        if isinstance(claims, ast.Name) and fn is not None:
            parameters = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}
            if claims.id in parameters:
                return "unreadable"  # a pass-through wrapper is a second signer
            return _kind_of_local(fn, claims.id)
        if (isinstance(claims, ast.Call) and isinstance(claims.func, ast.Name)
                and len(helpers.get(claims.func.id, [])) == 1):
            return _kind_of_helper(helpers[claims.func.id][0])
        return "unreadable"

    kinds, callees = [], set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        named = ((isinstance(func, ast.Name) and func.id == SIGNER)
                 or (isinstance(func, ast.Attribute) and func.attr == SIGNER))
        if not named and not _is_jwt_encode(func):
            continue
        callees.add(func)
        fn = enclosing(call)
        if fn is not None and fn.name == SIGNER:
            continue  # the signer's own `jwt.encode`
        kinds.append(kind(call, fn))
    for node in ast.walk(tree):
        if node in callees:
            continue
        if ((isinstance(node, ast.Name) and node.id == SIGNER and isinstance(node.ctx, ast.Load))
                or (isinstance(node, ast.Attribute) and (node.attr == SIGNER or _is_jwt_encode(node)))
                or (isinstance(node, ast.ImportFrom)
                    and any(a.name == SIGNER and a.asname not in (None, SIGNER) for a in node.names))):
            kinds.append("unreadable")
    return kinds


@pytest.mark.parametrize("source, kinds", [
    # the claims as a literal, a local, a helper
    ('def f():\n    return create_access_token(data={"sub": u, "scope": X})\n', ["scoped"]),
    ('def f():\n    return create_access_token({"sub": u}, ttl)\n', ["session"]),
    ('def f():\n    data = {"scope": X}\n    return create_access_token(data=data)\n', ["scoped"]),
    ('def f():\n    data = {"sub": u}\n    data["scope"] = X\n    return jwt.encode(data, K, algorithm=A)\n', ["scoped"]),
    ('def f():\n    payload = {"sub": u}\n    return jwt.encode(payload, K, algorithm=A)\n', ["session"]),
    ('def claims(u):\n    return {"sub": u}\ndef f():\n    return create_access_token(data=claims(u))\n', ["session"]),
    ('def claims(u):\n    c = {"sub": u}\n    if i:\n        c["interactive"] = True\n    return c\n'
     'def f():\n    return create_access_token(data=claims(u))\n', ["session"]),
    ('def claims(u):\n    return {"sub": u, "scope": "session"}\ndef f():\n    return create_access_token(data=claims(u))\n',
     ["scoped"]),
    # outside a function, and through the package
    ('TOKEN = create_access_token({"sub": "x"})\n', ["session"]),
    ('def f():\n    return jwt.api_jwt.encode({"sub": u}, K, algorithm=A)\n', ["session"]),
    # the signer itself is not a mint site
    ('def create_access_token(data):\n    return jwt.encode(data, K, algorithm=A)\n', []),
    # what the reader cannot follow is said, not guessed
    ('def f():\n    return create_access_token(data=other.claims(u))\n', ["unreadable"]),
    ('def f():\n    return create_access_token({**base, "sub": u})\n', ["unreadable"]),
    ('def f(x):\n    data = {"sub": u}\n    if x:\n        data["scope"] = X\n    return create_access_token(data)\n',
     ["unreadable"]),
    ('def f():\n    data = {"scope": X}\n    data = {"sub": u}\n    return create_access_token(data)\n', ["unreadable"]),
    ('def claims(u, x):\n    if x:\n        return {"sub": u, "scope": X}\n    return {"sub": u}\n'
     'def f():\n    return create_access_token(claims(u, x))\n', ["unreadable"]),
    ('def wrap(data):\n    return create_access_token(data)\n', ["unreadable"]),
    ('from dependencies import create_access_token as mint\ndef f():\n    return mint({"sub": u})\n', ["unreadable"]),
    ('def f():\n    mint = create_access_token\n    return mint({"sub": u})\n', ["unreadable"]),
    ('def f():\n    return functools.partial(create_access_token, {"sub": u})()\n', ["unreadable"]),
    ('def f():\n    enc = jwt.encode\n    return enc({"sub": u}, K, algorithm=A)\n', ["unreadable"]),
    ('def f():\n    return deps.create_access_token\n', ["unreadable"]),
])
def test_the_mint_census_reads_the_claims_each_signing_call_is_given(source, kinds):
    assert _mint_kinds(source) == kinds


def test_every_call_that_signs_a_token_is_a_known_kind():
    found = {}
    for p in _python_files(BACKEND, skip_parts=frozenset({"enterprise"})):
        kinds = _mint_kinds(p.read_text())
        if kinds:
            found[_rel(p)] = {kind: kinds.count(kind) for kind in sorted(set(kinds))}
    assert found == MINT_SITES, (
        "a token is signed somewhere new, a mint changed kind, or a signing call is written "
        "so that this guard cannot read its claims. A token that is not a session must carry "
        "a `scope` claim; a session must not"
    )


# -----------------------------------------------------------------------------
# Pre-swap fixtures — minted ONCE with python-jose 3.3.0, the version the backend
# image pins (learnings 2026-10-26: the test floor would run 3.5.0). Re-mint with:
#   pip install "python-jose[cryptography]==3.3.0"
#   from jose import jwt; jwt.encode(dict(CLAIMS[kind]), FIXTURE_KEY, algorithm="HS256")
# with the claim dicts below in exactly this key order (neither library sorts the
# payload, so the bytes depend on insertion order). `exp` is 2100-01-01, `iat`
# 2026-11-17 00:00Z. The reverse direction (a PyJWT token read by python-jose,
# the rollback case) needs the old library installed, so no test runs it. What
# is tested is the identity it rests on: PyJWT writes every fixture below byte
# for byte, so a rolled-back backend is handed the token it would have minted
# itself. Measured directly as well, by hand: on 2026-11-17, and again on
# 2026-12-02 against python-jose 3.5.0, a token of each kind minted by the
# swapped code verified under the old library.
# -----------------------------------------------------------------------------
FIXTURE_KEY = "ent1124-fixture-key-0123456789abcdef"
FIXTURE_EXP = 4102444800
FIXTURE_IAT = 1763337600
CLAIMS = {
    "session": {"sub": "alice", "interactive": True, "exp": FIXTURE_EXP, "mode": "admin",
                "jti": "fixture-session", "iat": FIXTURE_IAT, "iat_ms": FIXTURE_IAT * 1000},
    "mfa": {"sub": "alice", "scope": "mfa_challenge", "exp": FIXTURE_EXP, "mode": "email",
            "jti": "fixture-mfa", "iat": FIXTURE_IAT, "iat_ms": FIXTURE_IAT * 1000},
    "portal": {"scope": "portal_session", "email": "Bob@Example.com", "iat": FIXTURE_IAT,
               "sst": FIXTURE_IAT, "minted_by": "code", "interactive": True, "exp": FIXTURE_EXP,
               "mode": "email", "jti": "fixture-portal"},
    "loopback": {"sub": "alice", "scope": "event_loopback", "source_agent": "scout",
                 "chain_depth": 2, "exp": FIXTURE_EXP},
    "identity": {"sub": "alice", "exp": FIXTURE_EXP, "mode": "admin", "jti": "fixture-identity",
                 "iat": FIXTURE_IAT, "iat_ms": FIXTURE_IAT * 1000},
}
PRE_SWAP = {
    "session": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhbGljZSIsImludGVyYWN0aXZlIjp0cnVlLCJleHAiOjQxMDI0NDQ4MDAsIm1vZGUiOiJhZG1pbiIsImp0aSI6ImZpeHR1cmUtc2Vzc2lvbiIsImlhdCI6MTc2MzMzNzYwMCwiaWF0X21zIjoxNzYzMzM3NjAwMDAwfQ.gVujEEwF1GElTq3QOZYRL7nsOWbs4kJyG8jPLKa7u7w",
    "mfa": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhbGljZSIsInNjb3BlIjoibWZhX2NoYWxsZW5nZSIsImV4cCI6NDEwMjQ0NDgwMCwibW9kZSI6ImVtYWlsIiwianRpIjoiZml4dHVyZS1tZmEiLCJpYXQiOjE3NjMzMzc2MDAsImlhdF9tcyI6MTc2MzMzNzYwMDAwMH0.wLpU1-ewk5_RCT77Jxmeg3t820UVBBPWD5ilnKjls7U",
    "portal": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzY29wZSI6InBvcnRhbF9zZXNzaW9uIiwiZW1haWwiOiJCb2JARXhhbXBsZS5jb20iLCJpYXQiOjE3NjMzMzc2MDAsInNzdCI6MTc2MzMzNzYwMCwibWludGVkX2J5IjoiY29kZSIsImludGVyYWN0aXZlIjp0cnVlLCJleHAiOjQxMDI0NDQ4MDAsIm1vZGUiOiJlbWFpbCIsImp0aSI6ImZpeHR1cmUtcG9ydGFsIn0.RRmfwz1sIaNYzQrfEMNByI4xwlSGidrpuySc_pgZvzs",
    "loopback": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhbGljZSIsInNjb3BlIjoiZXZlbnRfbG9vcGJhY2siLCJzb3VyY2VfYWdlbnQiOiJzY291dCIsImNoYWluX2RlcHRoIjoyLCJleHAiOjQxMDI0NDQ4MDB9.BlxUgma0AC6tO8Kv5t7XvMQs7vb4B5_yjxqurpqTql0",
    "identity": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhbGljZSIsImV4cCI6NDEwMjQ0NDgwMCwibW9kZSI6ImFkbWluIiwianRpIjoiZml4dHVyZS1pZGVudGl0eSIsImlhdCI6MTc2MzMzNzYwMCwiaWF0X21zIjoxNzYzMzM3NjAwMDAwfQ.-kUY25FJMKrLSEjqGuXGw3uaovPKa6prhDL1fRCTQSg",
}


@pytest.fixture()
def pre_swap(deps, monkeypatch):
    """The helpers verify against the fixture key; the Workspace cap is widened
    so the 2026 `sst` is not past the 30-day default by the time this runs."""
    monkeypatch.setattr(deps, "SECRET_KEY", FIXTURE_KEY)
    century = 100 * 365 * 86400
    monkeypatch.setattr(deps, "_portal_session_policy", lambda: (century, century))
    return PRE_SWAP


def test_a_token_minted_by_python_jose_before_the_swap_still_authenticates(deps, pre_swap):
    """Every token kind the platform mints, signed by the OLD library at the
    image's exact version, decodes through the helpers the NEW library backs.
    If this fails, the upgrade signs every person out (7-day sessions) and
    breaks every open Workspace."""
    out = deps.decode_token(pre_swap["session"])
    assert out and out["sub"] == "alice" and out["mode"] == "admin"

    assert deps.decode_mfa_challenge(pre_swap["mfa"]) == {"username": "alice", "mode": "email"}
    assert deps.decode_token(pre_swap["mfa"]) is None, "a challenge token is still not a session"

    assert deps.decode_portal_session(pre_swap["portal"]) == "bob@example.com"
    assert deps.portal_session_minted_by(pre_swap["portal"]) == "code"
    assert deps.portal_session_is_interactive(pre_swap["portal"]) is True
    assert deps.decode_token(pre_swap["portal"]) is None, "a Workspace session is still not a platform session"

    request = SimpleNamespace(method="POST", scope={"path": "/api/agents/scribe/task"},
                              headers={}, client=None)
    principal = asyncio.run(deps.resolve_platform_user_unfloored(request, pre_swap["loopback"]))
    assert principal.is_event_loopback is True
    assert principal.vouched_source_agent == "scout"


@pytest.mark.parametrize("kind", sorted(CLAIMS))
def test_pyjwt_reproduces_a_python_jose_token_byte_for_byte(pre_swap, kind):
    """Same header, same payload serialisation, same signature — the property
    that makes the swap invisible to every token already in a browser, and a
    rollback invisible to every token minted after it."""
    import jwt as pyjwt
    assert pyjwt.encode(dict(CLAIMS[kind]), FIXTURE_KEY, algorithm="HS256") == pre_swap[kind]
    assert pyjwt.decode(pre_swap[kind], FIXTURE_KEY, algorithms=["HS256"]) == CLAIMS[kind]
    assert pyjwt.get_unverified_header(pre_swap[kind]) == {"alg": "HS256", "typ": "JWT"}


def _pinned(path: Path, package: str) -> str:
    import re
    pattern = re.compile(
        r'^\s*"?' + re.escape(package) + r'(?:\[[^\]]+\])?==([0-9][^"\s\\]*)"?\s*\\?\s*$',
        re.IGNORECASE | re.MULTILINE,
    )
    match = pattern.search(path.read_text())
    assert match, f"{package} is not pinned exactly in {path.relative_to(REPO)}"
    return match.group(1)


def test_pyjwt_is_pinned_identically_in_the_image_and_in_ci_and_is_what_runs_here():
    """Every behaviour this file asserts is PyJWT's; the version it asserts it
    on must be the one the image ships (learnings 2026-10-26). `pyjwt` also sits
    in `test_ent679_payments_pin_parity.py`'s TRANSITIVE_PINS as a payments-py
    dependency — if payments-py ever drops it, that entry goes and this one is
    what keeps the auth library from floating."""
    import importlib.metadata as md
    image = _pinned(REPO / "src" / "backend" / "requirements.txt", "pyjwt")
    ci = _pinned(REPO / "tests" / "requirements-test.txt", "pyjwt")
    assert image == ci == md.version("pyjwt"), (image, ci, md.version("pyjwt"))


def test_the_header_is_unchanged(deps):
    import jwt as pyjwt
    token = deps.create_access_token({"sub": "alice"}, timedelta(minutes=5))
    assert pyjwt.get_unverified_header(token) == {"alg": "HS256", "typ": "JWT"}


@pytest.fixture()
def password_route(deps, monkeypatch):
    """`PUT /api/users/me/password` with the auth dependency overridden and the
    service stubbed: the only thing under test is what the route reads out of
    the bearer it was handed."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import users as users_router
    from services import password_service

    seen = {}

    def fake_change(username, current, new, token_mode, revoke_keys=False):
        seen["token_mode"] = token_mode
        return password_service.PasswordChangeResult(
            access_token="fresh", other_sessions_signed_out=True, admin_env_stale=False,
            revoked_key_ids=[], active_key_count=0)

    monkeypatch.setattr(users_router.password_service, "change_own_password", fake_change)
    monkeypatch.setattr(users_router.platform_audit_service, "log", AsyncMock())
    principal = users_router.User(id=7, username="alice", role="admin")
    app = FastAPI()
    app.include_router(users_router.router)
    app.dependency_overrides[users_router.require_interactive] = lambda: principal
    app.dependency_overrides[users_router.get_current_user] = lambda: principal

    def put(bearer: str):
        client = TestClient(app, headers={"Authorization": f"Bearer {bearer}"})
        r = client.put("/api/users/me/password",
                       json={"current_password": "Old-Passw0rd-xyz!", "new_password": "New-Passw0rd-xyz!"})
        assert r.status_code == 200, r.text
        return seen.get("token_mode")

    return put


def test_the_password_route_reads_mode_from_the_bearer_without_verifying_it(deps, password_route):
    """The bearer was already verified by the auth dependency; the route only
    copies its `mode` into the fresh token. An expired or foreign-signed token
    must still yield its mode — a verification sneaking into that read would
    turn the person's own password change into a 500 at the edge of expiry."""
    import jwt as pyjwt
    from config import ALGORITHM, SECRET_KEY
    now = int(time.time())
    expired = pyjwt.encode({"sub": "alice", "mode": "email", "exp": now - 60}, SECRET_KEY, algorithm=ALGORITHM)
    assert password_route(expired) == "email"
    foreign = pyjwt.encode({"sub": "alice", "mode": "email", "exp": now + 60}, "k" * 32, algorithm=ALGORITHM)
    assert password_route(foreign) == "email"
    assert password_route("trinity_mcp_" + "a" * 43) is None, "a non-JWT bearer yields no mode, not an error"
