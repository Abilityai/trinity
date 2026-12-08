"""Three edition slots for work run as a sequence of dispatched executions
(abilityai/trinity-enterprise#1550).

Each slot is inert in an OSS build (nothing registered), and each is driven
here at the layer it lives in, through the real hand-off every caller already
passes:

* run-context admission — ``dispatch_admission_service.enforce_inter_agent_depth``,
  the one guard /chat, /task, fan-out, sessions, loops and event emits share;
  a refusal is ``DelegationRefused`` (named 403), a provider fault refuses
  (fail closed);
* run-context recorder — ``execution_attribution.record_row``, the call every
  ``create_task_execution`` site makes (census: test_1105); a sibling of the
  attributor, called with or without one, fail-open;
* terminal listener — ``event_dispatch_service.emit_task_terminal_event``, the
  point every CAS-won terminal reaches; fires with no subscription, fail-open.
"""
from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import services.dispatch_admission_service as _DISPATCH  # noqa: E402
from services import event_dispatch_service as _EDS  # noqa: E402
from services import execution_attribution as _ATTR  # noqa: E402
from services.chat_signals import DelegationRefused, RUN_CONTEXT_CHECK_FAILED  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_slots():
    _DISPATCH.clear_run_context_admitter()
    _ATTR.clear_run_context_recorder()
    _ATTR.clear_attributor()
    _EDS.clear_terminal_listeners()
    yield
    _DISPATCH.clear_run_context_admitter()
    _ATTR.clear_run_context_recorder()
    _ATTR.clear_attributor()
    _EDS.clear_terminal_listeners()


# ------------------------------------------------------------ run-context admission

def _agent(name="agent-a", acting="exec-parent"):
    p = SimpleNamespace(agent_name=name, mcp_scope="agent", email=None, id=1)
    p._acting_execution_id = acting
    return p


@pytest.fixture
def depth_db(monkeypatch):
    monkeypatch.setattr(_DISPATCH.db, "get_max_running_chain_depth", lambda caller: 0)
    monkeypatch.setattr(_DISPATCH, "_max_chain_depth", lambda: 8)


def _enforce(principal, target="agent-b"):
    return asyncio.run(_DISPATCH.enforce_inter_agent_depth(
        current_user=principal, target=target, endpoint="/task", x_via_mcp=None))


def test_no_admitter_admits_as_before(depth_db):
    assert _enforce(_agent()) == 1


def test_a_refusal_is_raised_before_any_row(depth_db):
    seen = {}

    def admitter(**kw):
        seen.update(kw)
        return ("not_declared_in_run", "agent-b is not part of this work.")

    _DISPATCH.register_run_context_admitter(admitter)
    with pytest.raises(DelegationRefused) as e:
        _enforce(_agent())
    assert seen == {"caller_agent": "agent-a", "acting_execution_id": "exec-parent",
                    "target": "agent-b"}
    assert e.value.detail()["error"] == "not_declared_in_run"
    assert e.value.detail()["target"] == "agent-b"


def test_an_admitted_call_keeps_its_depth(depth_db):
    _DISPATCH.register_run_context_admitter(lambda **kw: None)
    assert _enforce(_agent()) == 1


def test_a_provider_fault_refuses(depth_db):
    def boom(**kw):
        raise RuntimeError("db down")

    _DISPATCH.register_run_context_admitter(boom)
    with pytest.raises(DelegationRefused) as e:
        _enforce(_agent())
    assert e.value.code == RUN_CONTEXT_CHECK_FAILED


def test_a_person_is_never_asked(depth_db):
    called = []
    _DISPATCH.register_run_context_admitter(lambda **kw: called.append(kw) or ("x", "y"))
    person = SimpleNamespace(agent_name=None, mcp_scope=None)
    assert _enforce(person) is None
    assert called == []


def test_the_refusal_maps_to_the_named_403():
    from error_handlers import inter_agent_depth_exceeded
    exc = DelegationRefused("agent-a", "agent-b", "not_declared_in_run", "no")
    resp = asyncio.run(inter_agent_depth_exceeded(None, exc))
    assert resp.status_code == 403
    assert resp.headers["x-trinity-error-code"] == "not_declared_in_run"


def test_main_registers_the_refusal_handler():
    # Importing main costs ~14 s and side effects; pin the one registration by AST.
    tree = ast.parse((_BACKEND / "main.py").read_text())
    regs = [
        (n.args[0].id, n.args[1].id) for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "add_exception_handler"
        and all(isinstance(a, ast.Name) for a in n.args[:2])
    ]
    assert ("_DelegationRefused", "_inter_agent_depth_exceeded") in regs


# ------------------------------------------------------------ run-context recorder

def _row(eid="exec-1", agent="agent-b"):
    return SimpleNamespace(id=eid, agent_name=agent, triggered_by="agent")


def test_no_recorder_records_nothing():
    assert _ATTR.record_row(_row(), principal=_agent()) is None


def test_the_recorder_sees_every_created_row_without_an_attributor():
    seen = []
    _ATTR.register_run_context_recorder(seen.append)
    assert _ATTR.record_row(_row(), principal=_agent()) is None
    assert len(seen) == 1
    created = seen[0]
    assert (created.execution_id, created.agent_name) == ("exec-1", "agent-b")
    assert (created.caller_agent, created.acting_execution_id) == ("agent-a", "exec-parent")


def test_the_recorder_runs_beside_the_attributor_and_fails_open():
    class Attr:
        def record(self, created):
            return _ATTR.RECORDED

    _ATTR.register_attributor(Attr())

    def boom(created):
        raise RuntimeError("write failed")

    _ATTR.register_run_context_recorder(boom)
    assert _ATTR.record_row(_row()) == _ATTR.RECORDED


def test_record_row_is_still_the_census_hand_off():
    # test_1105 counts record_row at every create_task_execution site; the
    # recorder rides it, so it must stay the first statement of record_row.
    import inspect
    body = inspect.getsource(_ATTR.record_row)
    assert body.index("_record_run_context(row, principal)") < body.index("if _attributor is None")


# ------------------------------------------------------------ terminal listener

@pytest.fixture
def no_subs(monkeypatch):
    calls = {"subs": 0}
    monkeypatch.setattr(_EDS.db, "get_execution", lambda eid: SimpleNamespace(triggered_by="event"))

    def subs(agent, event):
        calls["subs"] += 1
        return []

    monkeypatch.setattr(_EDS.db, "find_matching_event_subscriptions", subs)
    return calls


def _emit(eid="exec-1"):
    from models import TaskExecutionStatus
    asyncio.run(_EDS.emit_task_terminal_event("agent-b", eid,
                                              terminal_status=TaskExecutionStatus.SUCCESS))


def test_listeners_hear_every_terminal_even_with_no_subscription(no_subs):
    heard = []

    async def async_listener(agent, eid, status):
        heard.append(("async", agent, eid, status))

    _EDS.register_terminal_listener(lambda a, e, s: heard.append(("sync", a, e, s)))
    _EDS.register_terminal_listener(async_listener)
    _emit()
    assert heard == [("sync", "agent-b", "exec-1", "success"),
                     ("async", "agent-b", "exec-1", "success")]


def test_a_failing_listener_does_not_stop_the_next(no_subs):
    heard = []

    def boom(*a):
        raise RuntimeError("x")

    _EDS.register_terminal_listener(boom)
    _EDS.register_terminal_listener(lambda *a: heard.append(a))
    _emit()
    assert heard == [("agent-b", "exec-1", "success")]


def test_no_listener_and_no_execution_id_are_inert(no_subs, monkeypatch):
    heard = []
    _EDS.register_terminal_listener(lambda *a: heard.append(a))
    _emit(eid=None)
    assert heard == []
    _EDS.clear_terminal_listeners()
    _emit()                                    # OSS: nothing registered, emit unchanged
    assert heard == []
