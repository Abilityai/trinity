"""Sample for test_ent1549_admitter_test_leak.py — never collected on its own.
An ordinary agent-to-agent dispatch with no workflow anywhere: the OSS seam
has nothing to check, so it must be admitted."""
import sys
from pathlib import Path
from types import SimpleNamespace

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import services.dispatch_admission_service as _DISPATCH  # noqa: E402


def _caller():
    return SimpleNamespace(agent_name="gate-mkt", mcp_scope="agent", email=None, id=1,
                           _acting_execution_id="exec-1")


def test_first_dispatch_is_admitted():
    _DISPATCH.admit_run_context(current_user=_caller(), target="gate-fin", caller="gate-mkt")


def test_second_dispatch_is_admitted():
    _DISPATCH.admit_run_context(current_user=_caller(), target="gate-fin", caller="gate-mkt")
