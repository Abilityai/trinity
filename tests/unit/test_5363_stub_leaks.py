"""
Module stand-ins must not outlive the test file that installs them (#5363).

Each case runs a child pytest session with a formerly leaking file first and one
test it used to break second.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_TESTS = Path(__file__).resolve().parent.parent
_CHAT = (
    "unit/test_848_mcp_inline_auth.py::TestAccessGate::"
    "test_chat_allowed_dispatches_and_returns_response"
)
_ADMIN_TOKEN = (
    "unit/test_ent849_email_code_policy.py::test_admin_token_never_consults_the_gate"
)


@pytest.mark.parametrize(
    "first, then",
    [
        ("test_2317_pull_envelope_parity.py", _CHAT),
        ("test_2433_limiter_inflight.py", _CHAT),
        ("test_2433_review_fixes.py", _CHAT),
        ("test_904_agent_call_limiter.py", _CHAT),
        ("test_backlog.py", _CHAT),
        ("test_telegram_login_gate.py", _CHAT),
        ("test_skill_service_user_agent.py", _CHAT),
        ("test_voice_auth.py", _ADMIN_TOKEN),
    ],
)
def test_file_leaves_no_stand_in_for_the_next(first, then):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"unit/{first}",
            then,
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
        ],
        cwd=_TESTS,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
