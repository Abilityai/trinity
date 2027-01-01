"""trinity#5226 — a suspended account gets nothing through a public link.

A public link identifies a person by a code sent to an address, not by an
account, so the account's `users.suspended_at` is read on this door itself, as
the channel doors do (`adapters/message_router.py`, the `/login` redeemers):

- `/verify/confirm` gives a suspended address no session, with the answer a
  wrong code gets (and a failed attempt recorded, as for a wrong code);
- a session minted before the suspension is refused on its next request by
  every route that takes it (chat, intro, history, clear, the execution reads),
  with the answer an expired session gets, and no access request is filed;
- `/verify/request` is unchanged: it still sends the code, because skipping the
  send would answer measurably faster and so tell the address apart;
- a lookup that fails answers 503 "Agent is not available" everywhere, with no
  failed attempt recorded: an outage is not a wrong code.

Every test drives the real verify, chat and session routes over HTTP against a
real database; only the email send, the agent dispatch and the rate limits are
stood in for.
"""

from __future__ import annotations

import ast
import dataclasses
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _hrun, scalar as _hscalar  # noqa: E402,F401

# Imported at collection: a later-collected file installs a stub `routers.auth`
# when none is loaded yet, and `routers.public` imports from it (the
# test_ent1625_door_match_tier.py pattern).
_AUTH = sys.modules.get("routers.auth")
if _AUTH is None or getattr(_AUTH, "__file__", None):
    import routers.public  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _real_routers_auth(monkeypatch):
    if not getattr(sys.modules.get("routers.auth"), "__file__", None):
        import importlib
        import module_split_guard
        module_split_guard.evict(monkeypatch, "routers.auth")
        importlib.import_module("routers.auth")


AGENT = "zq5226-agent"
OWNER, OWNER_EMAIL = "zq5226-owner", "zq5226-owner@example.com"
MATE, MATE_EMAIL = "zq5226-mate", "zq5226-mate@example.com"
STRANGER, STRANGER_EMAIL = "zq5226-stranger", "zq5226-stranger@example.com"
# Two suspended accounts: one the agent is shared with (suspension wins over a
# share), one it is not.
SUSP_SHARED, SUSP_SHARED_EMAIL = "zq5226-susp-shared", "zq5226-susp-shared@example.com"
SUSP_ALONE, SUSP_ALONE_EMAIL = "zq5226-susp-alone", "zq5226-susp-alone@example.com"
SUSPENDED = {SUSP_SHARED: SUSP_SHARED_EMAIL, SUSP_ALONE: SUSP_ALONE_EMAIL}

EXPIRED = "Invalid or expired session. Please verify your email again."
UNAVAILABLE = "Agent is not available. Please try again later."
WRONG_CODE = {"verified": False, "session_token": None, "expires_at": None, "error": "invalid_code"}


def _suspend(username):
    _hrun("UPDATE users SET suspended_at='2026-12-01T00:00:00Z' WHERE username=:u", u=username)


class _Dispatch:
    """Stands in for `dispatch_and_await_terminal`: records each turn that
    reached the dispatch and writes its row, as `execute_task` would."""

    def __init__(self):
        self.ids = []

    async def __call__(self, *, agent_name, message, triggered_by, service=None,
                       wait_timeout=None, claim_budget=None, caller_waiting=False, **kw):
        from database import db
        from db.write_params import TaskExecutionFields

        execution_id = kw.get("execution_id")
        if not execution_id:
            names = {f.name for f in dataclasses.fields(TaskExecutionFields)}
            execution_id = db.create_task_execution(
                agent_name=agent_name, message=message, triggered_by=triggered_by,
                fields=TaskExecutionFields(**{k: v for k, v in kw.items() if k in names}),
            ).id
        self.ids.append(execution_id)
        return SimpleNamespace(status="success", response="ok", error=None, cost=0.0,
                               execution_id=execution_id, context_used=None, context_max=None)


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from database import db
    from db_models import UserCreate
    import routers.public as pub
    import services.public_chat_service as pcs
    import services.task_execution_service as tes

    for username, role, email in ((OWNER, "creator", OWNER_EMAIL), (MATE, "user", MATE_EMAIL),
                                  (STRANGER, "user", STRANGER_EMAIL),
                                  (SUSP_SHARED, "user", SUSP_SHARED_EMAIL),
                                  (SUSP_ALONE, "user", SUSP_ALONE_EMAIL)):
        db.create_user(UserCreate(username=username, role=role, email=email))
    db.register_agent_owner(AGENT, OWNER)
    db.share_agent(AGENT, OWNER, MATE_EMAIL)
    db.share_agent(AGENT, OWNER, SUSP_SHARED_EMAIL)

    dispatch = _Dispatch()
    monkeypatch.setattr(tes, "dispatch_and_await_terminal", dispatch)
    codes = {}

    async def _send(email, code, agent_name=None):
        codes[email] = code
        return True

    attempts = []
    monkeypatch.setattr(pub.email_service, "send_verification_code", _send)
    monkeypatch.setattr(pub, "check_public_link_rate_limit", lambda ip: None)
    monkeypatch.setattr(pub, "check_login_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(pub, "record_login_attempt",
                        lambda ip, success, account=None: attempts.append((account, success)))
    monkeypatch.setattr(pub, "_get_client_ip", lambda request: "203.0.113.9")
    monkeypatch.setattr(pub.login_policy_gate, "email_code_allowed", lambda: True)
    monkeypatch.setattr(pub.login_policy_gate, "email_code_allowed_for", lambda email: True)
    # The intro route reads the container after the session; no agent runs here.
    monkeypatch.setattr(pub, "get_agent_container", lambda name: None)
    monkeypatch.setattr(pcs, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(pcs.memory_service, "recall", AsyncMock(return_value=[]))

    async def _background(**kwargs):
        dispatch.ids.append(kwargs.get("execution_id"))

    monkeypatch.setattr(pcs, "_execute_public_chat_background", _background)
    link = db.create_public_link(AGENT, OWNER)
    app = FastAPI()
    app.include_router(pub.router)
    return SimpleNamespace(db=db, http=TestClient(app), token=link["token"], link_id=link["id"],
                           codes=codes, attempts=attempts, dispatch=dispatch)


def _policy(world, open_access):
    world.db.set_access_policy(AGENT, require_email=True, open_access=open_access)


def _request_code(world, email):
    r = world.http.post("/api/public/verify/request", json={"token": world.token, "email": email})
    assert r.status_code == 200, r.text
    return r


def _confirm(world, email, code=None):
    return world.http.post("/api/public/verify/confirm", json={
        "token": world.token, "email": email, "code": code or world.codes[email]})


def _session(world, email):
    _request_code(world, email)
    r = _confirm(world, email)
    assert r.status_code == 200 and r.json()["verified"], r.text
    return r.json()["session_token"]


def _chat(world, session_token=None, **extra):
    body = {"message": "hello", "async_mode": False, **extra}
    if session_token:
        body["session_token"] = session_token
    return world.http.post(f"/api/public/chat/{world.token}", json=body)


def _verified_sessions(email):
    return _hscalar(
        "SELECT COUNT(*) FROM public_link_verifications WHERE email=:e AND verified=1 "
        "AND session_token IS NOT NULL", e=email)


def _requests_for(world, email):
    return [r for r in world.db.list_access_requests(AGENT) if (r.get("email") or "").lower() == email]


# The other routes that take a session, each as the page calls it.
SESSION_ROUTES = {
    "intro": lambda w, tok: w.http.get(f"/api/public/intro/{w.token}", params={"session_token": tok}),
    "history": lambda w, tok: w.http.get(f"/api/public/history/{w.token}", params={"session_token": tok}),
    "clear": lambda w, tok: w.http.delete(f"/api/public/session/{w.token}", params={"session_token": tok}),
    "execution status": lambda w, tok: w.http.get(
        f"/api/public/executions/{w.token}/exec-zq5226/status", params={"session_token": tok}),
}


# ---- a session minted before the suspension ----------------------------------------------

@pytest.mark.parametrize("who", sorted(SUSPENDED))
@pytest.mark.parametrize("open_access", [True, False], ids=["open", "restricted"])
def test_a_session_minted_while_active_is_refused_on_the_next_chat_message(world, who, open_access):
    _policy(world, open_access)
    email = SUSPENDED[who]
    tok = _session(world, email)
    _suspend(who)
    r = _chat(world, tok)
    assert (r.status_code, r.json().get("detail")) == (401, EXPIRED), r.text
    assert world.dispatch.ids == []
    assert _requests_for(world, email) == [], "an access request was filed for a suspended address"


@pytest.mark.parametrize("route", sorted(SESSION_ROUTES))
def test_every_other_route_that_takes_the_session_refuses_it_too(world, route):
    _policy(world, True)
    tok = _session(world, SUSP_SHARED_EMAIL)
    _suspend(SUSP_SHARED)
    r = SESSION_ROUTES[route](world, tok)
    assert (r.status_code, r.json().get("detail")) == (401, EXPIRED), r.text


# ---- no session for a suspended address ---------------------------------------------------

@pytest.mark.parametrize("who", sorted(SUSPENDED))
def test_a_suspended_address_gets_no_session_and_the_wrong_code_answer(world, who):
    _policy(world, True)
    email = SUSPENDED[who]
    _suspend(who)
    _request_code(world, email)
    r = _confirm(world, email)                       # the right code
    assert r.status_code == 200
    assert r.json() == WRONG_CODE
    assert _verified_sessions(email) == 0
    assert world.attempts == [(email, False)], "recorded unlike a wrong code"


def test_the_suspended_answer_is_the_answer_a_wrong_code_gets(world):
    _policy(world, True)
    _request_code(world, STRANGER_EMAIL)
    wrong = _confirm(world, STRANGER_EMAIL, code="000000" if world.codes[STRANGER_EMAIL] != "000000" else "111111")
    _suspend(SUSP_ALONE)
    _request_code(world, SUSP_ALONE_EMAIL)
    suspended = _confirm(world, SUSP_ALONE_EMAIL)
    assert (suspended.status_code, suspended.json()) == (wrong.status_code, wrong.json())


def test_the_code_request_is_unchanged_for_a_suspended_address(world):
    """Decided 2026-12-17: the code is still sent. Skipping the send would
    answer measurably faster, which tells anyone with the link that the address
    is a suspended account; the code cannot be redeemed."""
    _policy(world, True)
    active = _request_code(world, STRANGER_EMAIL)
    _suspend(SUSP_ALONE)
    suspended = _request_code(world, SUSP_ALONE_EMAIL)
    assert (suspended.status_code, suspended.json()) == (active.status_code, active.json())
    assert SUSP_ALONE_EMAIL in world.codes


# ---- a lookup that fails ------------------------------------------------------------------

def _lookup_down(world, monkeypatch):
    """The suspension lookup raises. Returns the addresses it was asked about:
    the intro route answers the same 503 when the agent is not running, so a
    503 alone does not show the lookup was made."""
    asked = []

    def down(email):
        asked.append(email)
        raise RuntimeError("db down")
    monkeypatch.setattr(world.db, "is_email_account_suspended", down)
    return asked


def test_a_failed_lookup_at_confirm_answers_503_and_records_nothing(world, monkeypatch):
    _policy(world, True)
    _request_code(world, MATE_EMAIL)
    asked = _lookup_down(world, monkeypatch)
    r = _confirm(world, MATE_EMAIL)
    assert (r.status_code, r.json().get("detail")) == (503, UNAVAILABLE), r.text
    assert asked
    assert _verified_sessions(MATE_EMAIL) == 0
    assert world.attempts == [], "an outage was counted as a failed attempt"


@pytest.mark.parametrize("route", ["chat", *sorted(SESSION_ROUTES)])
def test_a_failed_lookup_on_a_held_session_answers_503(world, monkeypatch, route):
    _policy(world, True)
    tok = _session(world, MATE_EMAIL)
    asked = _lookup_down(world, monkeypatch)
    r = _chat(world, tok) if route == "chat" else SESSION_ROUTES[route](world, tok)
    assert (r.status_code, r.json().get("detail")) == (503, UNAVAILABLE), r.text
    assert asked == [MATE_EMAIL]
    assert world.dispatch.ids == []


# ---- one session check --------------------------------------------------------------------

_SKIP_DIRS = {"venv", ".venv", "node_modules", "__pycache__"}


def test_only_the_service_helper_validates_a_public_session():
    """Every route that takes a public-link session goes through
    `public_chat_service.validate_public_session`, which also reads the
    account's suspension. A new route that calls `db.validate_session` itself
    would skip that check."""
    callers = []
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND)
        if _SKIP_DIRS & set(rel.parts) or rel.parts[0] == "db" or rel.name == "database.py":
            continue                                   # the DB layer defines it
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "validate_session"):
                    callers.append(f"{rel}::{fn.name}")
    assert sorted(set(callers)) == ["services/public_chat_service.py::validate_public_session"], callers


# ---- nothing widens -----------------------------------------------------------------------

@pytest.mark.parametrize("email,open_access", [
    (STRANGER_EMAIL, True),      # an active account, let in by open access
    (MATE_EMAIL, False),         # an active shared person on a restricted agent
    ("nobody-zq5226@example.com", True),  # an address with no account
])
def test_an_active_address_still_chats(world, email, open_access):
    _policy(world, open_access)
    r = _chat(world, _session(world, email))
    assert r.status_code == 200, r.text
    assert len(world.dispatch.ids) == 1


def test_an_anonymous_link_is_unaffected(world):
    world.db.set_access_policy(AGENT, require_email=False, open_access=True)
    r = _chat(world)
    assert r.status_code == 200, r.text
    assert len(world.dispatch.ids) == 1


def test_a_restricted_agent_still_files_an_active_strangers_request(world):
    _policy(world, False)
    r = _chat(world, _session(world, STRANGER_EMAIL))
    assert r.status_code == 403, r.text
    assert len(_requests_for(world, STRANGER_EMAIL)) == 1
