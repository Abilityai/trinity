"""A run stopped by its turn limit tells the person so in plain words, with the
one step that helps (abilityai/trinity-enterprise#1512).

The agent's own error already says it ("Task exceeded turn limit: The task used
every turn it is allowed ..."), but a person never reads the raw error: the
result mail, the Workspace work list and a channel's completion report all pass
it through `person_safe_failure` (#4482), which turned it into "The agent
couldn't finish this." — no reason, no next step.

Module: src/backend/services/channel_completion_report.py
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

import pytest  # noqa: E402

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services import channel_completion_report as ccr  # noqa: E402
from services import schedule_result_email  # noqa: E402

pytestmark = pytest.mark.unit

# The agent image's answer (headless_executor / opencode_runtime, TURN_LIMIT_REMEDY),
# as stored on the row: bare, and with the pull sink's `[code]` prefix.
AGENT_ANSWER = (
    "Task exceeded turn limit: The task used every turn it is allowed and stopped "
    "before it finished. To let it finish, raise \"Max turns (task)\" in the agent's "
    "Settings › Guardrails, or split the work into smaller tasks."
)
STORED = [AGENT_ANSWER, f"[max_turns] {AGENT_ANSWER}", "  task exceeded turn limit: 200 turns"]


@pytest.mark.parametrize("error", STORED)
def test_a_turn_limit_stop_reads_as_the_turn_limit_with_the_step_that_helps(error):
    text = ccr.person_safe_failure("failed", error)
    assert text == ccr.TURN_LIMIT_FAILURE
    assert "turn" in text and "limit" in text      # says what stopped it
    assert "split the work" in text                  # and the step that helps


def test_the_sentence_carries_no_number_and_no_field_name():
    # A number would trip the auth classifier's 401/403 substring match; a field
    # name is a word a person never sees.
    assert not any(ch.isdigit() for ch in ccr.TURN_LIMIT_FAILURE)
    assert "max_turns" not in ccr.TURN_LIMIT_FAILURE


def test_the_result_mail_says_it():
    assert schedule_result_email.person_text("failed", None, f"[max_turns] {AGENT_ANSWER}") \
        == ccr.TURN_LIMIT_FAILURE


@pytest.mark.parametrize("error", [
    "Execution timed out after 3600s",
    "something else broke",
    "the turn limit was fine",                       # not the agent's answer
])
def test_other_failures_keep_their_sentence(error):
    assert ccr.person_safe_failure("failed", error) != ccr.TURN_LIMIT_FAILURE
