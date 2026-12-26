"""#5265 — a pulled turn whose --resume session file is gone is not an auth failure."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from services import pull_coordination_service as pcs

pytestmark = pytest.mark.unit

_TEXT = "Execution failed: No conversation found with session ID: c9025a21-0000"


def test_resume_not_found_is_recoded_from_auth():
    assert pcs._recode_credential_independent_auth("auth", _TEXT) == "agent_error"
    assert (
        pcs._recode_credential_independent_auth("auth", f"[auth] {_TEXT}")
        == "agent_error"
    )


def test_resume_not_found_never_switches_subscription():
    assert pcs._switch_failure_kind("auth", _TEXT) is None


def test_real_auth_failure_is_untouched():
    assert pcs._recode_credential_independent_auth("auth", "token expired") == "auth"
    assert pcs._switch_failure_kind("auth", "token expired") == "auth"
