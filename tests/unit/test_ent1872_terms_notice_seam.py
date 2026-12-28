"""The terms accept records the notice the screen showed (abilityai/trinity-enterprise#1872, round 2 item B).

Related flow: docs/memory/feature-flows/terms-of-use.md

A module may show a notice under the instance's terms. What the person saw is
recorded by the accept itself, on the server, through a generic seam
(`terms_service.register_notice_hook`), never by a second call from the
browser. Driven through the real terms router and the real `get_current_user`:

* the accept body may carry `notice` (`{variant, version, sha256}`); a hook
  registered on the seam is called inline with the person's id, that notice,
  the address and the `X-Time-Zone` header;
* what the hook hands back (its delivery) runs after the accept has answered;
* a hook that raises, or a delivery that fails, never fails the accept;
* no notice, a repeated accept, or no hook → nothing is called;
* a notice out of shape never fails the accept (it is passed on as sent;
  the module decides).
"""
from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

pytestmark = pytest.mark.unit

ADMIN = {"id": 41, "username": "admin", "email": "admin@example.com", "role": "admin", "suspended_at": None}
SHOWN = {"variant": "region", "version": "n-fake-1", "sha256": "ab" * 32}


@pytest.fixture(autouse=True)
def clean_terms():
    from database import db
    from db.engine import get_engine
    from services import terms_gate, terms_service

    def reset():
        terms_gate.clear_provider()
        terms_service.clear_acceptance_hooks()
        for key in ("terms_required", "terms_version", "terms_text", "terms_title"):
            try:
                db.delete_setting(key)
            except Exception:  # noqa: BLE001
                pass
        with get_engine().begin() as conn:
            conn.exec_driver_sql("DELETE FROM terms_acceptances")

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def quiet_audit(monkeypatch):
    from services import platform_audit_service as pas

    async def _log(**kwargs):
        return "audit-1"

    monkeypatch.setattr(pas.platform_audit_service, "log", _log)


@pytest.fixture
def token(monkeypatch):
    import database
    import jwt
    from config import ALGORITHM, SECRET_KEY

    monkeypatch.setattr(database.db, "get_user_by_username", lambda name, *_a, **_k: dict(ADMIN, username=name))
    return jwt.encode({"sub": "admin", "exp": int(time.time()) + 300, "interactive": True},
                      SECRET_KEY, algorithm=ALGORITHM)


def _client():
    from routers.terms import router as terms_router

    app = FastAPI()
    app.include_router(terms_router)
    return TestClient(app, client=("203.0.113.7", 50000))


def _accept(client, token, **body):
    headers = {"Authorization": f"Bearer {token}", "X-Time-Zone": "Europe/Berlin"}
    version = client.get("/api/terms/current", headers=headers).json()["version"]
    return client.post("/api/terms/accept", json={"version": version, **body}, headers=headers)


def _hook(calls, order, deliver=True, raises=False):
    def hook(user_id, notice, ip, time_zone):
        calls.append((user_id, notice, ip, time_zone))
        order.append("hook")
        if raises:
            raise RuntimeError("module fault")

        async def delivery():
            order.append("delivery")
            if deliver == "fail":
                raise RuntimeError("delivery down")
        return delivery() if deliver else None
    return hook


def test_the_accept_hands_the_shown_notice_to_the_hook_and_runs_its_delivery_after(token):
    from services import terms_service as ts

    calls, order = [], []
    ts.register_notice_hook(_hook(calls, order))
    response = _accept(_client(), token, notice=SHOWN)
    assert response.status_code == 200 and response.json()["accepted"] is True
    assert calls == [(ADMIN["id"], SHOWN, "203.0.113.7", "Europe/Berlin")]
    assert order == ["hook", "delivery"]


@pytest.mark.parametrize("kind", ["raises", "fail"])
def test_a_hook_or_delivery_fault_never_fails_the_accept(token, kind):
    from services import terms_service as ts

    calls, order = [], []
    ts.register_notice_hook(_hook(calls, order, deliver="fail", raises=kind == "raises"))
    response = _accept(_client(), token, notice=SHOWN)
    assert response.status_code == 200 and response.json()["accepted"] is True
    assert len(calls) == 1


def test_no_notice_or_a_repeated_accept_calls_nothing(token):
    from services import terms_service as ts

    calls, order = [], []
    ts.register_notice_hook(_hook(calls, order))
    client = _client()
    assert _accept(client, token).status_code == 200
    assert calls == []
    assert _accept(client, token, notice=SHOWN).json()["created"] is False
    assert calls == []


@pytest.mark.parametrize("notice", [{"variant": 7}, {"anything": ["x"]}, {}])
def test_a_notice_out_of_shape_never_fails_the_accept(token, notice):
    from services import terms_service as ts

    calls, order = [], []
    ts.register_notice_hook(_hook(calls, order))
    response = _accept(_client(), token, notice=notice)
    assert response.status_code == 200 and response.json()["accepted"] is True


def test_with_no_hook_the_notice_is_ignored(token):
    response = _accept(_client(), token, notice=SHOWN)
    assert response.status_code == 200 and response.json()["accepted"] is True


def test_registration_is_idempotent_and_cleared_with_the_other_hooks():
    from services import terms_service as ts

    def hook(*_a):
        return None

    ts.register_notice_hook(hook)
    ts.register_notice_hook(hook)
    assert ts.notice_hooks() == (hook,)
    ts.clear_acceptance_hooks()
    assert ts.notice_hooks() == ()
