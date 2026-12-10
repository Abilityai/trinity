"""A system audit row may name which system act wrote it (abilityai/trinity-enterprise#1550).

The actor list stays closed: no new actor type. ``log(system_actor_id=...)``
only replaces the fixed ``trinity-system`` id on a row the resolver already
attributes to the system. Absent, every caller writes exactly what it wrote
before. The id is validated (``<prefix>:<name>``, a fixed character set, a
length bound); a bad one is refused and the row keeps ``trinity-system``, so
the id can never be ``trinity-system`` itself or read as a user id (digits)
or an agent name (no ``:``).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND_STR = str(_REPO / "src" / "backend")
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)


@pytest.fixture
def written(monkeypatch):
    try:
        import services.platform_audit_service as mod
    except ImportError:  # pragma: no cover - backend venv required
        pytest.skip("backend venv required")
    rows = []
    monkeypatch.setattr(mod.db, "create_audit_entry", rows.append, raising=False)
    monkeypatch.setattr(type(mod.platform_audit_service), "hash_chain_enabled",
                        property(lambda self: False))
    return mod, rows


def _log(mod, **kw):
    return asyncio.run(mod.platform_audit_service.log(
        mod.AuditEventType("execution"), "probe", "system", target_type="x", target_id="1", **kw))


def test_absent_writes_trinity_system_unchanged(written):
    mod, rows = written
    assert _log(mod)
    assert (rows[-1]["actor_type"], rows[-1]["actor_id"]) == ("system", "trinity-system")


def test_present_is_stored_as_the_system_rows_actor_id(written):
    mod, rows = written
    assert _log(mod, system_actor_id="schedule:plt_0123abcd")
    assert (rows[-1]["actor_type"], rows[-1]["actor_id"]) == ("system", "schedule:plt_0123abcd")


def test_it_never_replaces_a_resolved_user_or_agent(written):
    mod, rows = written
    _log(mod, actor_agent_name="a-alice", system_actor_id="schedule:plt_1")
    assert (rows[-1]["actor_type"], rows[-1]["actor_id"]) == ("agent", "a-alice")
    _log(mod, actor_user=SimpleNamespace(id=7, email="u@example.com"), system_actor_id="schedule:plt_1")
    assert (rows[-1]["actor_type"], rows[-1]["actor_id"]) == ("user", "7")


@pytest.mark.parametrize("bad", [
    "trinity-system", "42", "a-alice", "", "schedule:", ":plt_1", "Schedule:plt_1",
    "schedule:plt 1", "schedule:plt_1;drop", "schedule:" + "x" * 65, "s" * 17 + ":plt_1",
    "trinity:system", 5,
    # P1r: a prefix that reads as another actor kind is reserved too.
    "user:12", "agent:my-agent", "system:x", "admin:1", "mcp:key", "external:x",
])
def test_a_bad_id_is_refused_and_the_row_keeps_trinity_system(written, bad):
    mod, rows = written
    assert _log(mod, system_actor_id=bad)
    assert (rows[-1]["actor_type"], rows[-1]["actor_id"]) == ("system", "trinity-system")
    assert mod.valid_system_actor_id(bad) is False
