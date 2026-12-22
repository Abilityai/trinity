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
    from client_portal.service import ClientPortalError
    from services.execution_envelope import TaskExecutionErrorCode

    _failed_turn(svc, monkeypatch, code=TaskExecutionErrorCode.MODEL_SOURCE_REFUSED, error=error)
    with pytest.raises(ClientPortalError) as exc:
        _run(svc.portal_chat(AGENT, "hi", EMAIL, session_id=SESSION, model=model))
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
