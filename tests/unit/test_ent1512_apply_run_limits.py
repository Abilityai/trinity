"""trinity-enterprise#1512: `apply_system` reconciles a member's `run_limits:`.

A declared run limit is written only while the stored one is unset or still
holds the value a template or manifest wrote (the `run_limits_declared`
record). A limit a person set by hand — a Settings save or `PUT /guardrails`
drops the record — is reported (`run_limit_set_by_hand`) and never
overwritten. A caller the guardrails route would refuse (an agent key without
`agents.manage`, or one naming itself) writes nothing and is told: a report,
`summary.run_limits.held_back` and one warning line. Create-mode deploy warns
the same way.

Runs over the REAL `db` on a full schema; Docker is faked at its read seams
(`_ent695_world.py`).
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

from db_harness import db_backend  # noqa: E402,F401

pytest.importorskip("docker", reason="backend venv required (system_service chain)")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _ent695_world as W  # noqa: E402
from database import db  # noqa: E402
from services import system_service  # noqa: E402
from utils import run_limits  # noqa: E402

pytestmark = pytest.mark.unit

SYSTEM = W.SYSTEM
LEAD = f"{SYSTEM}-lead"
DECLARED = run_limits.DECLARED_KEY


@pytest.fixture
def world(db_backend, monkeypatch, tmp_path):
    w = W.make_world(monkeypatch, tmp_path)
    W.install_executor_seams(w, monkeypatch)
    w.calls = []
    start = w.docker.start

    async def recorded_start(name):
        w.calls.append(("start", name, dict(db.get_guardrails_config(name))))
        return await start(name)

    w.docker.start = recorded_start
    return w


def _manifest(limits=None, *, tags=None) -> str:
    lines = [f"name: {SYSTEM}", "agents:", "  lead:", "    template: local:plain"]
    if limits is not None:
        lines.append("    run_limits:")
        lines.extend(f"      {k}: {v}" for k, v in limits.items())
    if tags is not None:
        lines.append(f"    tags: [{', '.join(tags)}]")
    return "\n".join(lines) + "\n"


def _apply(world, text, user, *, dry_run):
    return asyncio.run(system_service.apply_manifest(
        text, user, None, dry_run=dry_run,
        create_agent_fn=world.create, start_agent_fn=world.docker.start))


def _deploy(world, text, user, *, dry_run=False):
    return asyncio.run(system_service.deploy_manifest(
        text, user, None, dry_run=dry_run, create_agent_fn=world.create))


def _member(res, name=LEAD):
    return next(m for m in res.members if m.name == name)


def _limit_changes(member):
    return [(c.action, c.code, c.current, c.desired) for c in member.changes
            if c.field == "run_limits"]


def _agent_key(world, agent="orchestrator"):
    return world.user(W.ADMIN).model_copy(update={"mcp_scope": "agent", "agent_name": agent})


def _stored(name=LEAD):
    return db.get_guardrails_config(name)


# What a new agent's guardrails hold before anything is written
# (abilityai/trinity-enterprise#1624: visitor_shell is stored off at creation).
NEW_AGENT = {"visitor_shell": False}


class TestCensus:
    def test_run_limits_is_reconciled(self):
        cls, why = system_service.APPLY_FIELD_CLASSIFICATION["SystemAgentConfig.run_limits"]
        assert cls == "reconciled" and "by hand" in why


class TestPlan:
    def test_an_unset_limit_is_a_write_and_needs_a_restart(self, world):
        world.seed_agent(LEAD)
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=True)
        lead = _member(res)
        assert res.status == "valid" and lead.verdict == "update"
        assert _limit_changes(lead) == [
            ("write", "run_limit_differs", {"max_turns_task": None}, {"max_turns_task": 300})]
        assert lead.restart_required is True
        assert res.summary["run_limits"]["write"] == 1
        assert res.summary["run_limits"]["held_back"] == []
        assert _stored() == NEW_AGENT   # a dry run writes nothing

    def test_a_limit_that_still_holds_the_declared_value_is_rewritten(self, world):
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_task": 200, DECLARED: {"max_turns_task": 200}})
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=True)
        assert _limit_changes(_member(res)) == [
            ("write", "run_limit_differs", {"max_turns_task": 200}, {"max_turns_task": 300})]

    def test_a_limit_set_by_hand_is_reported_and_never_a_write(self, world):
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_task": 120})
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=True)
        lead = _member(res)
        assert lead.verdict == "unchanged"
        (change,) = [c for c in lead.changes if c.field == "run_limits"]
        assert (change.action, change.code) == ("report", "run_limit_set_by_hand")
        assert change.current == {"max_turns_task": 120} and change.desired == {"max_turns_task": 300}
        assert "Settings" in change.note
        assert res.summary["run_limits"]["report"] == 1 and res.summary["run_limits"]["write"] == 0

    def test_a_record_for_another_value_is_set_by_hand(self, world):
        """The record says 200 was declared; 150 is stored: a person changed it."""
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_task": 150, DECLARED: {"max_turns_task": 200}})
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=True)
        assert [c[1] for c in _limit_changes(_member(res))] == ["run_limit_set_by_hand"]

    def test_an_equal_limit_is_nothing(self, world):
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_task": 300})
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=True)
        assert _limit_changes(_member(res)) == [] and _member(res).verdict == "unchanged"

    def test_fields_are_judged_one_by_one(self, world):
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_chat": 40})
        res = _apply(world, _manifest({"max_turns_task": 300, "max_turns_chat": 250}),
                     world.user(W.ALICE), dry_run=True)
        assert sorted(c[1] for c in _limit_changes(_member(res))) == [
            "run_limit_differs", "run_limit_set_by_hand"]

    def test_an_agent_key_without_agents_manage_is_held_back_and_told(self, world):
        res = _apply(world, _manifest({"max_turns_task": 300}, tags=["x"]),
                     _agent_key(world), dry_run=True)
        lead = _member(res)
        assert res.status == "valid" and lead.verdict == "create"
        assert _limit_changes(lead) == [
            ("report", "run_limits_held_back", None, {"max_turns_task": 300})]
        assert res.summary["run_limits"]["held_back"] == [
            {"name": LEAD, "run_limits": {"max_turns_task": 300}}]
        lines = [w for w in res.warnings if "run_limits_held_back" in w]
        assert len(lines) == 1 and LEAD in lines[0] and "agents.manage" in lines[0]

    def test_an_unreadable_stored_config_blocks_the_member(self, world):
        world.seed_agent(LEAD)
        from sqlalchemy import update
        from db.engine import get_engine
        from db.tables import agent_ownership
        with get_engine().begin() as conn:
            conn.execute(update(agent_ownership).where(agent_ownership.c.agent_name == LEAD)
                         .values(guardrails_config="{not json"))
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=True)
        assert _member(res).verdict == "blocked"
        assert [b.code for b in res.blockers] == ["member_reads_unavailable"]


class TestExecute:
    def test_a_real_run_writes_the_limit_with_its_record_once(self, world):
        world.seed_agent(LEAD)
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=False)
        assert res.status == "applied", res.failed
        assert _stored() == {**NEW_AGENT, "max_turns_task": 300, DECLARED: {"max_turns_task": 300}}
        assert res.summary["run_limits"]["write"] == 1
        # The container still runs without it: the platform's own predicate says so.
        assert _member(res).restart_required is True
        again = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=False)
        assert _member(again).verdict == "unchanged" and _limit_changes(_member(again)) == []

    def test_other_guardrails_survive_the_write(self, world):
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"extra_bash_deny": ["rm -rf"], "visitor_shell": False})
        _apply(world, _manifest({"max_turns_chat": 250}), world.user(W.ALICE), dry_run=False)
        assert _stored() == {"extra_bash_deny": ["rm -rf"], "visitor_shell": False,
                             "max_turns_chat": 250, DECLARED: {"max_turns_chat": 250}}

    def test_a_limit_set_by_hand_survives_a_real_run(self, world):
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_task": 120})
        res = _apply(world, _manifest({"max_turns_task": 300}, tags=["x"]),
                     world.user(W.ALICE), dry_run=False)
        assert res.status == "applied", res.failed
        assert _stored() == {"max_turns_task": 120}

    def test_a_hand_edit_between_plan_and_write_wins(self, world, monkeypatch):
        """The writer re-reads and compare-and-sets: a person's save that lands
        after the snapshot is never overwritten."""
        world.seed_agent(LEAD)
        real = db.get_tool_access_row

        def person_saves_first(name):
            db.set_guardrails_config(name, {"max_turns_task": 120})
            monkeypatch.setattr(db, "get_tool_access_row", real)
            return real(name)

        monkeypatch.setattr(db, "get_tool_access_row", person_saves_first)
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=False)
        assert _stored() == {"max_turns_task": 120}
        assert [(f.step, f.reason.split(":")[0]) for f in res.failed] == [
            ("run_limits", "run_limit_set_by_hand")]
        assert res.summary["run_limits"]["write"] == 0

    def test_a_created_member_starts_with_its_limits(self, world):
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=False)
        assert res.status == "applied", res.failed
        assert world.calls == [("start", LEAD, {**NEW_AGENT, "max_turns_task": 300,
                                                DECLARED: {"max_turns_task": 300}})]

    def test_a_held_back_caller_writes_nothing(self, world):
        res = _apply(world, _manifest({"max_turns_task": 300}), _agent_key(world), dry_run=False)
        assert res.status == "applied", res.failed
        assert _stored() == NEW_AGENT

    def test_an_agent_key_holding_agents_manage_writes_a_created_members_limits(self, world):
        db.register_agent_owner("orchestrator", W.ADMIN)
        db.grant_agent_capability("orchestrator", "agents.manage", "admin")
        res = _apply(world, _manifest({"max_turns_task": 300}), _agent_key(world), dry_run=False)
        assert res.status == "applied", res.failed
        assert _stored()["max_turns_task"] == 300


class TestDeploy:
    @pytest.fixture(autouse=True)
    def _started(self, monkeypatch):
        async def started(names):
            return {n: "started" for n in names}
        monkeypatch.setattr(system_service, "start_all_agents", started)

    def test_a_held_back_deploy_is_told_in_the_preview_and_after(self, world):
        text = _manifest({"max_turns_task": 300})
        preview = _deploy(world, text, _agent_key(world), dry_run=True)
        assert [w for w in preview.warnings if "run_limits_held_back" in w]
        res = _deploy(world, text, _agent_key(world))
        lines = [w for w in res.warnings if "run_limits_held_back" in w]
        assert len(lines) == 1 and LEAD in lines[0] and "max_turns_task 300" in lines[0]

    def test_a_person_deploys_without_a_warning(self, world):
        text = _manifest({"max_turns_task": 300})
        assert not [w for w in _deploy(world, text, world.user(W.ALICE), dry_run=True).warnings
                    if "run_limits" in w]


class TestTheFloor:
    """Operator ruling 2026-12-05: a manifest never sets a turn limit below
    the platform default (200). A declared value below it is raised to it,
    and the plan, the summary and the warnings say so."""

    def test_apply_writes_the_default_not_the_lower_value_and_says_so(self, world):
        world.seed_agent(LEAD)
        res = _apply(world, _manifest({"max_turns_task": 120}), world.user(W.ALICE), dry_run=True)
        lead = _member(res)
        changes = _limit_changes(lead)
        assert ("write", "run_limit_differs", {"max_turns_task": None},
                {"max_turns_task": 200}) in changes
        assert ("report", "run_limit_raised_to_default", None, {"max_turns_task": 200}) in changes
        assert res.summary["run_limits"]["raised"] == [
            {"name": LEAD, "field": "max_turns_task", "declared": 120, "applied": 200}]
        assert [w for w in res.warnings if "run_limit_raised_to_default" in w and "120" in w]

    def test_a_real_apply_stores_the_default(self, world):
        world.seed_agent(LEAD)
        res = _apply(world, _manifest({"max_turns_chat": 10}), world.user(W.ALICE), dry_run=False)
        assert res.status == "applied", res.failed
        assert _stored()["max_turns_chat"] == 200
        assert _stored()[DECLARED] == {"max_turns_chat": 200}

    def test_a_re_apply_writes_nothing_but_still_says_it(self, world):
        world.seed_agent(LEAD)
        _apply(world, _manifest({"max_turns_chat": 10}), world.user(W.ALICE), dry_run=False)
        res = _apply(world, _manifest({"max_turns_chat": 10}), world.user(W.ALICE), dry_run=True)
        lead = _member(res)
        assert [c for c in _limit_changes(lead) if c[0] == "write"] == []
        assert lead.verdict == "unchanged"
        assert res.summary["run_limits"]["raised"]

    def test_a_created_member_starts_with_the_default(self, world):
        res = _apply(world, _manifest({"max_turns_task": 1}), world.user(W.ALICE), dry_run=False)
        assert res.status == "applied", res.failed
        assert world.calls[0][2]["max_turns_task"] == 200

    def test_a_hand_set_lower_limit_is_still_never_touched(self, world):
        """The floor governs what #1512 writes; a person's own PUT /guardrails
        value (1–500) stays theirs."""
        world.seed_agent(LEAD)
        db.set_guardrails_config(LEAD, {"max_turns_task": 50})
        res = _apply(world, _manifest({"max_turns_task": 300}), world.user(W.ALICE), dry_run=False)
        assert _stored()["max_turns_task"] == 50
        assert res.summary["run_limits"]["raised"] == []

    def test_deploy_says_it_in_the_preview_and_after(self, world, monkeypatch):
        async def started(names):
            return {n: "started" for n in names}
        monkeypatch.setattr(system_service, "start_all_agents", started)
        text = _manifest({"max_turns_task": 120})
        preview = _deploy(world, text, world.user(W.ALICE), dry_run=True)
        assert [w for w in preview.warnings
                if "run_limit_raised_to_default" in w and "max_turns_task 120 → 200" in w]
        res = _deploy(world, text, world.user(W.ALICE))
        lines = [w for w in res.warnings if "run_limit_raised_to_default" in w]
        assert len(lines) == 1 and LEAD in lines[0]
