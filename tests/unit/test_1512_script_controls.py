"""Script playbook controls (#1512, checkpoints H3–H5).

A script run has no model, so no in-container hook ever sees it. Every
control the hooks hold for a model-run playbook is asked in the backend
before any run, and each one fails CLOSED:

* H3 — the gate and the caller's grant, for the RESOLVED names (folder name
  and frontmatter `name`). The real `skill_gate_service.check_invocation` and
  `peer_skill_policy.check_load` run; only their database reads are stubbed,
  on the shared `database.db` object. Anything but `allowed is True` refuses,
  and an unreadable grant read refuses (the hook's fail-open is not copied).
* H4 — `turn_tier_service.turn_tier_answer`, the answer the container's
  turn-tier route gives its hooks: `shell is True` or no run.
* H5 — read-only mode, a non-default tool-access profile, or any deny list
  refuses, and the reason names which. `tool_access_profiles.resolve` is the
  real policy; only the row read is stubbed.

Each control's check was deleted from a scratch copy and the tests here went
red (recorded in the commit message of this checkpoint).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from db.schedules.executions import ExecutionRequester  # noqa: E402

pytestmark = pytest.mark.unit

AGENT = "agent-1512-controls"
RUN = "exec-1512-controls"


@pytest.fixture
def svc():
    from services import script_playbook_service
    return script_playbook_service


def _call(svc, name="nightly", names=None):
    return svc.ScriptCall(name=name, script="run.sh", path=f"/skills/{name}/run.sh",
                          argv=(f"/skills/{name}/run.sh",), names=tuple(names or (name,)))


class _World:
    """The database reads the real controls make, as plain state."""

    def __init__(self):
        self.gates = {}                 # name -> gate (only keys are read)
        self.gate_state = (AGENT, "running")
        self.gate_record = None
        self.library = []               # AgentSkill-like rows
        self.requester = (AGENT, "running", None, None)
        self.granted = set()
        self.tier = {"tier": "owner", "kind": "user", "shell": True}
        self.tool_row = {"guardrails_raw": None, "guardrails": {}, "read_only": False,
                         "read_only_config": None}
        self.raise_on = set()
        self.tier_calls = []

    def _maybe(self, what):
        if what in self.raise_on:
            from sqlalchemy.exc import OperationalError
            raise OperationalError("SELECT", {}, Exception(f"{what} unreadable"))


@pytest.fixture
def world(monkeypatch, svc):
    from database import db
    from services import peer_skill_policy, skill_gate_service, turn_tier_service

    w = _World()

    def list_skill_gates(agent):
        w._maybe("gates")
        return dict(w.gates)

    def get_agent_skills(agent):
        w._maybe("library")
        return list(w.library)

    def get_execution_requester(execution_id):
        w._maybe("requester")
        return ExecutionRequester(*w.requester) if w.requester else None

    def granted_peer_skills(caller, target):
        w._maybe("grants")
        return set(w.granted)

    def turn_tier_answer(db_arg, agent, execution_id):
        w.tier_calls.append((db_arg, agent, execution_id))
        w._maybe("tier")
        return w.tier

    def get_tool_access_row(agent):
        w._maybe("tool_access")
        return w.tool_row

    async def no_audit(*a, **k):
        return None

    monkeypatch.setattr(skill_gate_service, "list_skill_gates", list_skill_gates)
    monkeypatch.setattr(skill_gate_service, "_audit_refusal", no_audit)
    monkeypatch.setattr(db, "get_execution_gate_state", lambda eid: w.gate_state, raising=False)
    monkeypatch.setattr(db, "get_gate_request_by_dispatched_execution",
                        lambda eid: w.gate_record, raising=False)
    monkeypatch.setattr(db, "get_agent_skills", get_agent_skills, raising=False)
    monkeypatch.setattr(db, "get_execution_requester", get_execution_requester, raising=False)
    monkeypatch.setattr(db, "granted_peer_skills", granted_peer_skills, raising=False)
    monkeypatch.setattr(db, "get_agent_name_for_agent_key", lambda k: None, raising=False)
    monkeypatch.setattr(db, "get_tool_access_row", get_tool_access_row, raising=False)
    monkeypatch.setattr(peer_skill_policy, "_spawned", lambda c, t, strict=False: False)
    monkeypatch.setattr(turn_tier_service, "turn_tier_answer", turn_tier_answer)
    return w


def _gate(svc, call, execution_id=RUN):
    return asyncio.run(svc.check_gate(AGENT, call, execution_id=execution_id))


def _controls(svc, call, execution_id=RUN):
    return asyncio.run(svc.check_controls(AGENT, call, execution_id=execution_id))


def _refused(fn, *a, **k):
    from services.script_playbook_service import ScriptPlaybookRefusal
    with pytest.raises(ScriptPlaybookRefusal) as exc:
        fn(*a, **k)
    return exc.value


# ---------------------------------------------------------------------------
# H3 — gate and grant on the resolved name
# ---------------------------------------------------------------------------

class TestGate:
    def test_an_ungated_playbook_for_the_owner_is_allowed(self, svc, world):
        assert _gate(svc, _call(svc)) is None

    def test_a_gated_playbook_without_a_clearance_is_refused(self, svc, world):
        world.gates = {"nightly": object()}
        r = _refused(_gate, svc, _call(svc))
        assert r.reason == "script_gate_refused"

    def test_a_gated_playbook_cleared_for_this_run_is_allowed(self, svc, world):
        world.gates = {"nightly": object()}
        world.gate_record = {"agent_name": AGENT, "state": "dispatched", "skills": ["nightly"]}
        from services import skill_gate_service
        assert "dispatched" in skill_gate_service._CLEARING_STATES
        assert _gate(svc, _call(svc)) is None

    def test_the_gate_is_asked_for_the_frontmatter_name_too(self, svc, world):
        """Folder `nightly`, frontmatter `name: Nightly-Report`, gated under
        the frontmatter name: the resolver's name and the gate's must not
        disagree."""
        world.gates = {"Nightly-Report": object()}
        r = _refused(_gate, svc, _call(svc, names=("nightly", "Nightly-Report")))
        assert r.reason == "script_gate_refused"

    def test_a_gated_playbook_with_no_run_is_refused(self, svc, world):
        world.gates = {"nightly": object()}
        assert _refused(_gate, svc, _call(svc), execution_id=None).reason == "script_gate_refused"

    def test_an_unreadable_gate_map_is_refused(self, svc, world):
        world.raise_on.add("gates")
        assert _refused(_gate, svc, _call(svc)).reason == "script_gate_unreadable"

    @pytest.mark.parametrize("verdict", [
        None, {}, {"allowed": None}, {"allowed": 1}, {"allowed": "true"}, [True],
    ])
    def test_anything_but_an_explicit_allow_is_refused(self, svc, world, monkeypatch, verdict):
        from services import skill_gate_service

        async def odd(*a, **k):
            return verdict
        monkeypatch.setattr(skill_gate_service, "check_invocation", odd)
        assert _refused(_gate, svc, _call(svc)).reason == "script_gate_refused"


class TestGrant:
    def _peer_run(self, world):
        world.library = [SimpleNamespace(skill_name="nightly", delivery_status="delivered")]
        world.requester = (AGENT, "running", "peer-agent", None)

    def test_a_peer_without_a_grant_is_refused(self, svc, world):
        self._peer_run(world)
        r = _refused(_gate, svc, _call(svc))
        assert r.reason == "skill_not_granted"

    def test_a_peer_with_the_grant_is_allowed(self, svc, world):
        self._peer_run(world)
        world.granted = {"nightly"}
        assert _gate(svc, _call(svc)) is None

    @pytest.mark.parametrize("what", ["library", "requester", "grants"])
    def test_an_unreadable_grant_read_is_refused_not_failed_open(self, svc, world, what):
        """The in-container hook lets the peer rule pass on a database error;
        a script run has no hook behind it, so this path refuses."""
        self._peer_run(world)
        world.raise_on.add(what)
        assert _refused(_gate, svc, _call(svc)).reason == "script_gate_unreadable"

    def test_the_owner_s_own_run_needs_no_grant(self, svc, world):
        world.library = [SimpleNamespace(skill_name="nightly", delivery_status="delivered")]
        assert _gate(svc, _call(svc)) is None


# ---------------------------------------------------------------------------
# H4 — the turn tier's shell answer
# ---------------------------------------------------------------------------

class TestShell:
    def test_shell_true_is_allowed_and_asked_through_the_database_manager(self, svc, world):
        from database import DatabaseManager, db
        assert svc.check_shell(AGENT, execution_id=RUN) is None
        (db_arg, agent, eid), = world.tier_calls
        assert db_arg is db and isinstance(db_arg, DatabaseManager)
        assert (agent, eid) == (AGENT, RUN)

    @pytest.mark.parametrize("answer", [
        {"tier": "shared", "kind": "user", "shell": False},
        {"tier": "visitor", "kind": "public", "shell": False},
        {"tier": "owner", "kind": "user"},
        {"tier": "owner", "kind": "user", "shell": "yes"},
        {"tier": "owner", "kind": "user", "shell": 1},
    ])
    def test_anything_but_shell_true_is_refused(self, svc, world, answer):
        world.tier = answer
        assert _refused(svc.check_shell, AGENT, execution_id=RUN).reason == "script_no_shell"

    def test_a_turn_that_is_not_this_agent_s_is_refused(self, svc, world):
        world.tier = None
        r = _refused(svc.check_shell, AGENT, execution_id=RUN)
        assert (r.reason, r.detail) == ("script_no_shell", "tier_unknown")

    def test_an_unreadable_tier_is_refused(self, svc, world):
        world.raise_on.add("tier")
        r = _refused(svc.check_shell, AGENT, execution_id=RUN)
        assert (r.reason, r.detail) == ("script_no_shell", "tier_unreadable")


# ---------------------------------------------------------------------------
# H5 — read-only mode and tool-access profiles
# ---------------------------------------------------------------------------

def _row(read_only=False, cfg=None, raw=None):
    raw = raw if raw is not None else (json.dumps(cfg) if cfg is not None else None)
    return {"guardrails_raw": raw, "guardrails": cfg or {}, "read_only": read_only,
            "read_only_config": None}


class TestToolAccess:
    def test_the_default_profile_is_allowed(self, svc, world):
        assert svc.check_tool_access(AGENT) is None

    def test_read_only_mode_is_refused_and_named(self, svc, world):
        world.tool_row = _row(read_only=True)
        assert _refused(svc.check_tool_access, AGENT).reason == "script_refused_read_only"

    @pytest.mark.parametrize("profile", ["workspace_only", "read_only_report"])
    def test_a_named_non_default_profile_is_refused_and_named(self, svc, world, profile):
        world.tool_row = _row(cfg={"tool_access": {"profile": profile}})
        r = _refused(svc.check_tool_access, AGENT)
        assert r.reason == "script_refused_tool_profile"
        assert profile in r.detail

    @pytest.mark.parametrize("key", ["disallowed_tools", "extra_bash_deny", "extra_path_deny"])
    def test_any_deny_list_is_refused_and_named(self, svc, world, key):
        world.tool_row = _row(cfg={key: ["curl"]})
        r = _refused(svc.check_tool_access, AGENT)
        assert r.reason == "script_refused_tool_profile"
        assert key in r.detail or "custom" in r.detail

    def test_an_extra_bash_deny_on_the_full_profile_names_the_list(self, svc, world):
        world.tool_row = _row(cfg={"tool_access": {"profile": "full"}, "extra_bash_deny": ["rm"]})
        r = _refused(svc.check_tool_access, AGENT)
        assert (r.reason, r.detail) == ("script_refused_tool_profile", "deny list extra_bash_deny")

    @pytest.mark.parametrize("row", [
        None, "x", _row(raw="{not json"), _row(raw='["a list"]'),
        {"guardrails_raw": None, "read_only": None},
        {"guardrails_raw": None},
    ])
    def test_an_unreadable_row_is_refused(self, svc, world, row):
        world.tool_row = row
        assert _refused(svc.check_tool_access, AGENT).reason in (
            "script_refused_tool_profile", "script_refused_read_only")

    def test_a_read_that_raises_is_refused(self, svc, world):
        world.raise_on.add("tool_access")
        assert _refused(svc.check_tool_access, AGENT).reason == "script_refused_tool_profile"


# ---------------------------------------------------------------------------
# All three, in order
# ---------------------------------------------------------------------------

class TestCheckControls:
    def test_all_allow(self, svc, world):
        assert _controls(svc, _call(svc)) is None

    @pytest.mark.parametrize("setup,reason", [
        (lambda w: w.gates.update({"nightly": object()}), "script_gate_refused"),
        (lambda w: w.tier.update({"shell": False}), "script_no_shell"),
        (lambda w: w.tool_row.update({"read_only": True}), "script_refused_read_only"),
        (lambda w: w.tool_row.update({"guardrails_raw": '{"disallowed_tools": ["Bash"]}'}),
         "script_refused_tool_profile"),
    ])
    def test_each_control_is_asked(self, svc, world, setup, reason):
        setup(world)
        assert _refused(_controls, svc, _call(svc)).reason == reason


class TestResolvedNames:
    """`resolve` hands the controls every name the playbook answers to."""

    def test_frontmatter_name_is_carried(self, svc, tmp_path, monkeypatch):
        import subprocess
        from services import docker_service
        root = tmp_path / "skills"
        d = root / "nightly"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: Nightly-Report\nscript: run.sh\n---\nx\n")
        (d / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(d / "run.sh", 0o755)

        async def local(container, command, timeout=60, *, environment=None, user="developer"):
            out = subprocess.run(command, capture_output=True, timeout=30)
            return {"exit_code": out.returncode, "output": out.stdout.decode(), "timed_out": False}
        monkeypatch.setattr(svc, "SKILLS_ROOT", str(root))
        monkeypatch.setattr(docker_service, "execute_command_in_container", local)
        monkeypatch.setattr(docker_service, "agent_container_state", lambda n: "running")
        # Review H6 (ruled): a name unlike the folder is refused outright.
        with pytest.raises(svc.ScriptPlaybookRefusal) as exc:
            asyncio.run(svc.resolve(AGENT, "/nightly"))
        assert exc.value.reason == "script_declaration_invalid"
        (d / "SKILL.md").write_text("---\nname: nightly\nscript: run.sh\n---\nx\n")
        assert asyncio.run(svc.resolve(AGENT, "/nightly")).names == ("nightly",)
