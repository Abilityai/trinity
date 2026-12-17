"""
A run-context admitter registered by one test file must not refuse another
file's dispatches (abilityai/trinity-enterprise#1549).

`import main` runs the edition's register(), which hands
`services.dispatch_admission_service` the workflow runner's admitter. That
module is shared by the whole unit session, so the registration outlived the
file that made it: `test_3274_gate_replay` (x5) and
`test_3526_held_chat_trace` (x2) were refused `run_lookup_failed` whenever
they ran after `test_ent443_rooms_oss_core.py`. The unit conftest now clears
the slot at every test-file boundary.

Driven through a real child pytest session over the unit conftest, in both
file orders: the registration happens at COLLECTION time, so a file collected
later still leaks into one that runs earlier.
"""
from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_UNIT = Path(__file__).resolve().parent
_REGISTERS = "_admitter_leak_sample_registers.py"
_DISPATCHES = "_admitter_leak_sample_dispatches.py"


def _run(tmp_path, *samples):
    report = tmp_path / "report.xml"
    env = dict(os.environ)
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("TRINITY_UNIT_TESTS_DEFAULTED_ENV", None)
    env.update({
        "TRINITY_DB_PATH": str(tmp_path / "trinity.db"),
        "TRINITY_RETAINED_RESULTS_DIR": str(tmp_path / "retained"),
        "TRINITY_CHAT_SESSION_FILE": str(tmp_path / "chat-session.json"),
    })
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *(str(_UNIT / s) for s in samples),
         "-c", str(_UNIT / "pytest.ini"), "--rootdir", str(_UNIT), "-q",
         "-p", "no:randomly", "-p", "no:cacheprovider", f"--junitxml={report}"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300,
    )
    out = result.stdout + result.stderr
    assert report.exists(), out[-3000:]
    cases = {}
    for case in ET.parse(report).iter("testcase"):
        bad = [c.get("message", "") + (c.text or "") for c in case if c.tag in {"failure", "error"}]
        cases[case.get("name")] = bad
    return cases, out


@pytest.mark.parametrize("order", [
    (_REGISTERS, _DISPATCHES),
    (_DISPATCHES, _REGISTERS),
], ids=["registering-file-first", "registering-file-collected-last"])
def test_another_files_admitter_does_not_refuse_a_dispatch(tmp_path, order):
    cases, out = _run(tmp_path, *order)
    for name in ("test_first_dispatch_is_admitted", "test_second_dispatch_is_admitted",
                 "test_registers_one_inside_a_test"):
        assert name in cases, out[-3000:]
        assert cases[name] == [], f"{name}: {cases[name]}"


def test_a_file_that_registers_still_refuses_inside_itself(tmp_path):
    """Control: the conftest clears the slot at file boundaries only. Inside a
    test a registered admitter still refuses, so the fix does not switch the
    production seam off for the suite."""
    import services.dispatch_admission_service as dispatch
    from services.chat_signals import DelegationRefused
    from types import SimpleNamespace

    dispatch.register_run_context_admitter(lambda **kw: ("run_lookup_failed", "x"))
    try:
        caller = SimpleNamespace(agent_name="a", mcp_scope="agent", email=None, id=1,
                                 _acting_execution_id="e")
        with pytest.raises(DelegationRefused):
            dispatch.admit_run_context(current_user=caller, target="b", caller="a")
    finally:
        dispatch.clear_run_context_admitter()
