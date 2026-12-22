"""trinity-enterprise#1865: a turn a managed model source refused reaches the
Workspace in the refusal's own words.

The execution engine already ends such a turn `MODEL_SOURCE_REFUSED`, with the
row's error "[model_source_refused] <sentence>" and the sentence as the API's
`detail`. The Workspace's failure ladder had no arm for the code, so the turn
fell to the generic "The agent couldn't respond. Please try again." — a
sentence that drops why, and invites a retry that is refused the same way
until the owner (or the clock) changes something.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_ent403_workspace_model import AGENT, EMAIL, SESSION  # noqa: E402
from test_ent403_workspace_model import _failed_turn, svc  # noqa: E402,F401
from test_ent403_workspace_model import _run  # noqa: E402

pytestmark = pytest.mark.unit

SENTENCE = (
    "This instance's credits are used up until 00:00 UTC on 2026-12-23. "
    "To keep going now, use your own OpenRouter key on this agent."
)


def _refused(svc, monkeypatch, error, model=None):
    """As the agent's owner — the person the sentence is written for (the
    audience tests further down cover everyone else)."""
    import database
    from client_portal.service import ClientPortalError
    from services.execution_envelope import TaskExecutionErrorCode

    monkeypatch.setattr(database.db, "get_user_by_email",
                        lambda e: {"username": "olivia", "role": "creator"}, raising=False)
    monkeypatch.setattr(database.db, "can_user_share_agent", lambda u, a: True, raising=False)
    _failed_turn(svc, monkeypatch, code=TaskExecutionErrorCode.MODEL_SOURCE_REFUSED, error=error)
    with pytest.raises(ClientPortalError) as exc:
        _run(svc.portal_chat(AGENT, "hi", EMAIL, session_id=SESSION, model=model,
                             include_owned=True))
    return exc.value


@pytest.mark.parametrize("error", [
    SENTENCE,                                          # the engine's own result.error
    f"[model_source_refused] {SENTENCE}",              # the row's stored form
    f"Model source refused the call (402, credits_exhausted): {SENTENCE}",  # the agent's raw text
])
def test_the_workspace_shows_the_refusals_own_sentence(svc, monkeypatch, error):
    err = _refused(svc, monkeypatch, error)
    assert err.detail == SENTENCE
    assert "couldn't respond" not in err.detail
    assert "[model_source_refused]" not in err.detail


def test_a_refusal_is_not_offered_as_a_retry(svc, monkeypatch):
    """Sending again is refused the same way until something changes."""
    err = _refused(svc, monkeypatch, SENTENCE)
    assert err.retryable is False
    assert err.category in svc.PORTAL_FAILURE_CATEGORIES
    assert err.category == "model_source_refused"


def test_a_chosen_model_does_not_reword_a_refusal(svc, monkeypatch):
    """The generic arm blames a picked model; a refusal is not the model's fault."""
    err = _refused(svc, monkeypatch, SENTENCE, model="claude-haiku-4-5-20251001")
    assert err.detail == SENTENCE
    assert err.category == "model_source_refused"


def test_a_refusal_without_words_still_says_retrying_wont_help(svc, monkeypatch):
    err = _refused(svc, monkeypatch, "")
    assert err.detail
    assert "try again" not in err.detail.lower()
    assert err.retryable is False


def test_other_failures_keep_their_wording(svc, monkeypatch):
    from client_portal.service import ClientPortalError
    from services.execution_envelope import TaskExecutionErrorCode

    _failed_turn(svc, monkeypatch, code=TaskExecutionErrorCode.AGENT_ERROR, error="boom")
    with pytest.raises(ClientPortalError) as exc:
        _run(svc.portal_chat(AGENT, "hi", EMAIL, session_id=SESSION))
    assert exc.value.detail == "The agent couldn't respond. Please try again."
    assert exc.value.category == "agent_error"


# ---------------------------------------------------------------------------
# Who reads the sentence (ruling on trinity-enterprise#1865, review of #5370)
# ---------------------------------------------------------------------------
# The sentence is written for a person who can manage the agent: it names the
# operator's credit state and provider setup, and tells them what to change.
# Everyone else reads the fixed line, still not retryable — the #4482 rule that
# operator guidance is not shown to a Workspace viewer or an external client.
# Resolved through `may_manage_canvases`, the existing owner-or-admin predicate
# (platform-only, `can_user_share_agent`), never a second one.

OWNER = "owner@example.com"
ADMIN = "admin@example.com"
SHARED = "shared@example.com"
CLIENT = "client@example.com"

# (email, is_platform, sees the sentence)
AUDIENCES = {
    "owner": (OWNER, True, True),
    "admin": (ADMIN, True, True),
    "shared person": (SHARED, True, False),
    "external client": (CLIENT, False, False),
}


@pytest.fixture()
def platform_users(monkeypatch):
    """The platform's users, with `can_user_share_agent`'s own rule: the
    agent's owner, or an admin. An external client has no `users` row."""
    import database

    users = {
        OWNER: {"username": "olivia", "role": "creator"},
        ADMIN: {"username": "admin", "role": "admin"},
        SHARED: {"username": "sam", "role": "user"},
    }
    by_name = {u["username"]: u for u in users.values()}
    monkeypatch.setattr(database.db, "get_user_by_email", lambda e: users.get(e), raising=False)
    monkeypatch.setattr(
        database.db, "can_user_share_agent",
        lambda username, agent: username == "olivia" or by_name.get(username, {}).get("role") == "admin",
        raising=False,
    )


def _refused_as(svc, monkeypatch, email, is_platform):
    from client_portal.service import ClientPortalError
    from services.execution_envelope import TaskExecutionErrorCode

    _failed_turn(svc, monkeypatch, code=TaskExecutionErrorCode.MODEL_SOURCE_REFUSED,
                 error=f"[model_source_refused] {SENTENCE}")
    with pytest.raises(ClientPortalError) as exc:
        _run(svc.portal_chat(AGENT, "hi", email, session_id=SESSION, include_owned=is_platform))
    return exc.value


@pytest.mark.parametrize("audience", list(AUDIENCES))
def test_the_live_answer_shows_the_sentence_only_to_who_can_manage_the_agent(
        svc, monkeypatch, platform_users, audience):
    email, is_platform, sees = AUDIENCES[audience]
    err = _refused_as(svc, monkeypatch, email, is_platform)

    assert err.detail == (SENTENCE if sees else svc._MODEL_SOURCE_REFUSAL_FALLBACK)
    if not sees:
        assert "credits" not in err.detail and "OpenRouter" not in err.detail
    assert err.retryable is False
    assert err.category == "model_source_refused"


@pytest.fixture()
def thread(monkeypatch, svc):
    """A thread whose last turn was refused, with the verdict as the turn's
    sender was answered. Redis is an in-memory dict."""
    import redis_breaker_util
    from client_portal import db as portal_db

    store = {}

    class _Redis:
        def set(self, k, v, ex=None):
            store[k] = v

        def get(self, k):
            return store.get(k)

        def delete(self, k):
            store.pop(k, None)

        def ttl(self, k):
            return 900 if k in store else -2

    monkeypatch.setattr(redis_breaker_util, "get_breaker_redis", lambda: _Redis())
    monkeypatch.setattr(svc, "agent_on_roster", lambda a, e, include_owned=False: True)
    monkeypatch.setattr(portal_db, "get_portal_session", lambda *a, **kw: {"title": "t"})
    monkeypatch.setattr(portal_db, "get_portal_thread_window",
                        lambda *a, **kw: type("W", (), {"rows": [], "truncated": False,
                                                        "has_earlier": False, "next_before": None})())
    monkeypatch.setattr(portal_db, "get_portal_messages", lambda *a, **kw: [])
    return store


@pytest.mark.parametrize("audience", list(AUDIENCES))
def test_the_recorded_thread_shows_on_reload_what_the_live_answer_showed(
        svc, monkeypatch, platform_users, thread, audience):
    """What `start_portal_turn` records is the live answer, and the reload reads
    it back to the same person — so each audience reads the same words twice."""
    email, is_platform, sees = AUDIENCES[audience]
    err = _refused_as(svc, monkeypatch, email, is_platform)
    svc.record_turn_outcome(SESSION, "exec-1", category=err.category,
                            message=err.detail, retryable=err.retryable)

    out = svc.get_history(AGENT, email, session_id=SESSION, include_owned=is_platform)

    outcome = out["last_turn_outcome"]
    assert outcome["message"] == (SENTENCE if sees else svc._MODEL_SOURCE_REFUSAL_FALLBACK)
    assert outcome["retryable"] is False


@pytest.mark.parametrize("audience", ["shared person", "external client"])
def test_a_recorded_sentence_is_not_replayed_to_someone_who_cannot_manage_the_agent(
        svc, monkeypatch, platform_users, thread, audience):
    """The reload checks the READER, not only the sender: a verdict recorded
    with the sentence (the person could manage the agent when they sent, and
    lost that within the verdict's 15 minutes) reads back as the fixed line."""
    email, is_platform, _ = AUDIENCES[audience]
    svc.record_turn_outcome(SESSION, "exec-1", category="model_source_refused",
                            message=SENTENCE, retryable=False)

    out = svc.get_history(AGENT, email, session_id=SESSION, include_owned=is_platform)

    assert out["last_turn_outcome"]["message"] == svc._MODEL_SOURCE_REFUSAL_FALLBACK
    assert out["last_turn_outcome"]["retryable"] is False
