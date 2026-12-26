"""abilityai/trinity-enterprise#1916: the message a pulling agent claims."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services import pull_coordination_service as pcs  # noqa: E402
from unit.test_ent1916_push_doors import (  # noqa: E402
    AGENT, COMMAND, EXEC, MATE_ID, OWNER_ID, RAW, SAFE, SAFE_COMMAND, _db, _row)

pytestmark = pytest.mark.unit


def _claim(who, message=RAW, trigger="chat", redelivery=0, db=None):
    row = dict(vars(_row(who, trigger, message=message)), backlog_metadata=None, model_used=None,
               lease_expires_at=None, claim_token="t", claimed_by_worker="w", redelivery_count=redelivery)
    with patch.object(pcs, "db", db or _db(_row(who, trigger, message=message))), \
         patch.object(pcs, "_compose_pull_system_prompt", return_value=None), \
         patch.object(pcs, "_auto_memory_off", return_value=False), \
         patch.object(pcs, "_served_person", return_value=None):
        out = pcs._build_claim_response(row)["envelope"]["payload"]["message"]
    assert row["message"] == message
    return out


@pytest.mark.parametrize("who, trigger, message, sent", [
    (OWNER_ID, "chat", RAW, RAW),
    (MATE_ID, "chat", RAW, SAFE),
    (MATE_ID, "chat", COMMAND, SAFE_COMMAND),
    (None, "public", RAW, SAFE),
    (OWNER_ID, "room", RAW, SAFE),
])
def test_only_the_owners_own_text_keeps_its_mentions(who, trigger, message, sent):
    assert _claim(who, message, trigger) == sent


def test_a_redelivered_command_is_judged_as_the_text_the_agent_gets():
    """The banner goes in front, so the CLI reads a plain message, not a command."""
    out = _claim(MATE_ID, COMMAND, redelivery=2)
    assert out.endswith("/report \\@notes.txt")
    assert not out.startswith("/")
    assert _claim(MATE_ID, COMMAND, redelivery=3).count("\\@") == 1


def test_an_unreadable_run_has_none():
    db = MagicMock()
    db.get_execution.side_effect = RuntimeError("db down")
    assert _claim(OWNER_ID, db=db) == SAFE
