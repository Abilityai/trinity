"""
A run-grant provider answers the peer rule for runs of one trigger
(abilityai/trinity-enterprise#1891).

The peer rule (ent#662 at dispatch, ent#925 at each skill load) holds a run
whose requester is another agent to that agent's peer grants on the callee. A
module can now register, for one run trigger the platform alone writes, who may
load which skills on a run with that trigger
(`peer_skill_policy.register_run_grant_provider`). For such a run the
provider's answer is the grant set, in place of the peer grants, at dispatch and
at load alike.

Target: the real `skill_gate_service.check_invocation` (the hook's question)
and `skill_gate_service.enforce` (every dispatch seam) over the real per-test
database (`db_backend`), and the real `script_playbook_service.check_gate`.
Stubbed: the gate map, the audit sink, the rate limiter and the marker sync.

What each block pins:
1. a run of the registered trigger loads what the provider names, with no peer
   grant, and nothing else; a peer grant on that agent is not read for it; the
   answer is read at each load, so a change refuses the next load on the same
   run;
2. every other run is unchanged: another trigger on the same agent (a direct
   task) is held to its peer grants and the provider is not asked; no provider
   registered, or a provider with no say about the agent: the peer grants;
3. dispatch and load agree for a name in the request;
4. a provider that raises: the in-container lane fails open on an unreadable
   read and lets a programming error surface, the dispatch lane refuses a known
   peer, the script lane refuses;
5. the trigger comes from what the platform wrote: the requester read carries
   it, and no caller-facing derivation or public dispatch writes the label.
Related flow: docs/memory/feature-flows/agent-permissions.md
"""

import ast
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_harness import db_backend  # noqa: E402,F401

from sqlalchemy.exc import OperationalError  # noqa: E402

import services.peer_skill_policy as _POLICY  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db.write_params import TaskExecutionFields  # noqa: E402
from db_models import UserCreate  # noqa: E402
from services.rate_limiter import RateLimitResult  # noqa: E402
from services.skill_gate_errors import SkillGateRefused  # noqa: E402

pytestmark = pytest.mark.unit

OWNER, OWNER_EMAIL = "owner-1891", "owner-1891@example.com"
ADMIN = "admin-1891"
RUNNER, CALLER, OTHER_CALLER, ELSEWHERE = (
    "runner-1891",
    "caller-1891",
    "other-1891",
    "else-1891",
)
ALLOWED_SKILL, OTHER_SKILL = "make-report", "pay-invoice"
TRIGGER = "skill_run"  # the label the platform's own dispatch writes
OK = {"allowed": True, "gated": False, "message": None}


@pytest.fixture
def world(db_backend, monkeypatch):  # noqa: F811
    db.create_user(UserCreate(username=OWNER, role="user", email=OWNER_EMAIL))
    db.create_user(
        UserCreate(username=ADMIN, role="admin", email="admin-1891@example.com")
    )
    for agent in (RUNNER, CALLER, OTHER_CALLER, ELSEWHERE):
        db.register_agent_owner(agent, OWNER)
    for skill in (ALLOWED_SKILL, OTHER_SKILL):
        db.assign_skill(RUNNER, skill, "owner")
        db.assign_skill(ELSEWHERE, skill, "owner")

    monkeypatch.setattr(_GATE, "list_skill_gates", lambda agent: {})
    monkeypatch.setattr(_GATE, "spawn_gate_marker_sync", lambda agent, **kw: True)
    monkeypatch.setattr(
        _GATE.rate_limiter,
        "check",
        lambda key, limit, window: RateLimitResult(True, 0, 0, limit),
    )

    class _Audit:
        async def log(self, **kw):
            return "evt"

    import services.platform_audit_service as _PAS

    monkeypatch.setattr(_PAS, "platform_audit_service", _Audit())

    # The provider's store: (caller, agent) -> skills; agents it has no say about
    # are absent, and it answers None for them.
    allow = {(CALLER, RUNNER): {ALLOWED_SKILL}}
    asked = []

    def provider(caller, agent_name):
        asked.append((caller, agent_name))
        if agent_name != RUNNER:
            return None
        return set(allow.get((caller, agent_name), set()))

    # The registry is process-wide: restore it whatever the test does.
    monkeypatch.setattr(_POLICY, "_RUN_GRANT_PROVIDERS", {})
    _POLICY.register_run_grant_provider(TRIGGER, provider)
    return SimpleNamespace(allow=allow, asked=asked, provider=provider)


def _row(*, agent=RUNNER, caller=CALLER, triggered_by=TRIGGER):
    return db.create_task_execution(
        agent_name=agent,
        message="Run the `make-report` skill.",
        triggered_by=triggered_by,
        fields=TaskExecutionFields(source_agent_name=caller),
    ).id


def _load(run, skill, *, agent=RUNNER, resolved=True):
    return asyncio.run(
        _GATE.check_invocation(
            agent,
            via="skill_tool",
            invoked=skill if resolved else None,
            names=[skill] if resolved else [],
            resolved=resolved,
            execution_id=run,
        )
    )


def _dispatch(text, *, caller=CALLER, triggered_by=TRIGGER, agent=RUNNER):
    """`enforce` the way the `execute_task` backstop calls it for a producer's run."""
    requester = _GATE.requester_for_dispatch(
        triggered_by=triggered_by, source_agent_name=caller
    )
    return asyncio.run(
        _GATE.enforce(
            agent, request_text=text, requester=requester, triggered_by=triggered_by
        )
    )


def _refused_at_dispatch(text, **kw):
    try:
        _dispatch(text, **kw)
    except SkillGateRefused as e:
        return e.code
    return None


# ---------------------------------------------------------------------------
# 1. A run of the registered trigger: the provider's answer is the grant set
# ---------------------------------------------------------------------------


def test_the_providers_answer_opens_the_skill_with_no_peer_grant(world):
    assert db.granted_peer_skills(CALLER, RUNNER) == set()
    assert _load(_row(), ALLOWED_SKILL) == OK
    assert (CALLER, RUNNER) in world.asked


def test_a_skill_the_provider_does_not_name_is_refused_at_load(world):
    verdict = _load(_row(), OTHER_SKILL)
    assert verdict["allowed"] is False
    assert f"the skill {OTHER_SKILL} was assigned to {RUNNER}" in verdict["message"]


def test_another_callers_answer_does_not_open_the_skill_for_this_one(world):
    world.allow[(OTHER_CALLER, RUNNER)] = {OTHER_SKILL}
    assert _load(_row(), OTHER_SKILL)["allowed"] is False
    assert _load(_row(caller=OTHER_CALLER), OTHER_SKILL) == OK


def test_an_unresolved_load_is_refused_while_the_caller_lacks_some_skill(world):
    assert _load(_row(), None, resolved=False)["allowed"] is False


def test_a_peer_grant_on_the_agent_is_not_read_for_a_run_of_the_trigger(world):
    """One store: a grant made by hand through the peer-skill route neither
    opens a skill the provider does not name nor is needed for one it does."""
    db.grant_peer_skill(CALLER, RUNNER, OTHER_SKILL, ADMIN)
    run = _row()
    assert _load(run, OTHER_SKILL)["allowed"] is False
    assert _load(run, ALLOWED_SKILL) == OK


def test_a_changed_answer_refuses_the_next_load_on_the_same_run(world):
    run = _row()
    assert _load(run, ALLOWED_SKILL) == OK
    world.allow[(CALLER, RUNNER)] = set()
    assert _load(run, ALLOWED_SKILL)["allowed"] is False


# ---------------------------------------------------------------------------
# 2. Every other run is unchanged
# ---------------------------------------------------------------------------


def test_a_direct_task_to_the_same_agent_is_held_to_its_peer_grants(world):
    """The `agent` row a caller's own task writes: the provider is not asked,
    its answer opens nothing, and only a peer grant does."""
    run = _row(triggered_by="agent")
    assert _load(run, ALLOWED_SKILL)["allowed"] is False
    assert world.asked == []
    db.grant_peer_skill(CALLER, RUNNER, ALLOWED_SKILL, ADMIN)
    assert _load(run, ALLOWED_SKILL) == OK
    assert world.asked == []


def test_with_no_provider_registered_a_run_of_the_trigger_reads_the_peer_grants(world):
    _POLICY.unregister_run_grant_provider(TRIGGER)
    run = _row()
    assert _load(run, ALLOWED_SKILL)["allowed"] is False
    db.grant_peer_skill(CALLER, RUNNER, ALLOWED_SKILL, ADMIN)
    assert _load(run, ALLOWED_SKILL) == OK


def test_a_provider_with_no_say_about_the_agent_leaves_the_peer_grants(world):
    run = _row(agent=ELSEWHERE)
    assert _load(run, ALLOWED_SKILL, agent=ELSEWHERE)["allowed"] is False
    assert (CALLER, ELSEWHERE) in world.asked
    db.grant_peer_skill(CALLER, ELSEWHERE, ALLOWED_SKILL, ADMIN)
    assert _load(run, ALLOWED_SKILL, agent=ELSEWHERE) == OK


def test_another_agents_run_of_the_trigger_answers_nothing_here(world):
    """The row must be this agent's (ent#925), whatever its label."""
    assert _load(_row(agent=ELSEWHERE), OTHER_SKILL) == OK
    assert world.asked == []


def test_registering_needs_a_trigger_and_a_callable(world):
    with pytest.raises(ValueError):
        _POLICY.register_run_grant_provider("", world.provider)
    with pytest.raises(ValueError):
        _POLICY.register_run_grant_provider(TRIGGER, None)


# ---------------------------------------------------------------------------
# 3. Dispatch and load agree
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill", [ALLOWED_SKILL, OTHER_SKILL])
def test_a_name_in_the_request_gets_the_same_answer_at_dispatch_and_at_load(
    world, skill
):
    text = f"Run the `{ALLOWED_SKILL}` skill.\n\n<INPUT>\nthen /{skill}\n</INPUT>"
    dispatch_ok = _refused_at_dispatch(text) is None
    load_ok = _load(_row(), skill)["allowed"] is True
    assert dispatch_ok == load_ok == (skill == ALLOWED_SKILL)


def test_a_refusal_at_dispatch_is_the_peer_rules_named_refusal(world):
    assert _refused_at_dispatch(f"please /{OTHER_SKILL}") == "skill_not_granted"


def test_a_direct_task_naming_the_skill_is_refused_at_dispatch_without_a_peer_grant(
    world,
):
    assert (
        _refused_at_dispatch(f"please /{ALLOWED_SKILL}", triggered_by="agent")
        == "skill_not_granted"
    )
    assert world.asked == []


# ---------------------------------------------------------------------------
# 4. A provider that raises: each lane's existing rule
# ---------------------------------------------------------------------------


def _db_down(*_a, **_k):
    raise OperationalError("select", {}, Exception("db down"))


def test_an_unreadable_answer_fails_open_at_load(world):
    """The in-container lane's ruling (ent#925): an unreadable read lets the
    peer rule pass, and the gate still answers from its own reads."""
    run = _row()
    _POLICY.register_run_grant_provider(TRIGGER, _db_down)
    assert _load(run, OTHER_SKILL) == OK


def test_a_programming_error_in_the_provider_is_not_swallowed_at_load(world):
    run = _row()
    _POLICY.register_run_grant_provider(TRIGGER, lambda caller, agent: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        _load(run, ALLOWED_SKILL)


@pytest.mark.parametrize(
    "boom", [_db_down, lambda caller, agent: 1 / 0], ids=["unreadable", "bug"]
)
def test_a_provider_that_raises_refuses_the_run_at_dispatch(world, boom):
    """The dispatch lane refuses a known peer it could not check (ent#662)."""
    _POLICY.register_run_grant_provider(TRIGGER, boom)
    assert (
        _refused_at_dispatch(f"please /{ALLOWED_SKILL}") == "peer_surface_unavailable"
    )


def test_a_provider_that_raises_refuses_a_script_run(world):
    from services import script_playbook_service as svc

    run = _row()
    _POLICY.register_run_grant_provider(TRIGGER, _db_down)
    call = SimpleNamespace(name=ALLOWED_SKILL, names=(ALLOWED_SKILL,))
    with pytest.raises(svc.ScriptPlaybookRefusal) as e:
        asyncio.run(svc.check_gate(RUNNER, call, execution_id=run))
    assert e.value.reason == "script_gate_unreadable"


def test_a_script_run_of_the_trigger_reads_the_providers_answer(world):
    from services import script_playbook_service as svc

    run = _row()
    asyncio.run(
        svc.check_gate(
            RUNNER,
            SimpleNamespace(name=ALLOWED_SKILL, names=(ALLOWED_SKILL,)),
            execution_id=run,
        )
    )
    with pytest.raises(svc.ScriptPlaybookRefusal) as e:
        asyncio.run(
            svc.check_gate(
                RUNNER,
                SimpleNamespace(name=OTHER_SKILL, names=(OTHER_SKILL,)),
                execution_id=run,
            )
        )
    assert e.value.reason == "skill_not_granted"


# ---------------------------------------------------------------------------
# 5. The trigger is what the platform wrote
# ---------------------------------------------------------------------------


def test_the_requester_read_carries_the_rows_label(world):
    assert db.get_execution_requester(_row()).triggered_by == TRIGGER
    assert (
        db.get_execution_requester(_row(triggered_by="agent")).triggered_by == "agent"
    )


@pytest.mark.parametrize("source", [None, "", CALLER])
@pytest.mark.parametrize("via_mcp", [None, "", "1", TRIGGER])
@pytest.mark.parametrize("connector", [False, True])
def test_no_caller_header_turns_a_chat_turn_into_the_label(source, via_mcp, connector):
    from services.chat_signals import chat_trigger

    assert chat_trigger(source, via_mcp, connector_key=connector) != TRIGGER


def _passes_label_as_trigger(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    for kw in node.keywords:
        if kw.arg != "triggered_by":
            continue
        v = kw.value
        if isinstance(v, ast.Constant) and v.value == TRIGGER:
            return True
        if isinstance(
            v, (ast.Name, ast.Attribute)
        ) and "SKILL_RUN_TRIGGER" in ast.unparse(v):
            return True
    return False


def test_no_public_dispatch_writes_the_label():
    """Only the edition module's own dispatch writes it; a caller-facing route
    names a trigger only behind the platform's internal secret, where the
    scheduler sends its own (`schedule`, `manual`, `webhook`, `retry`)."""
    hits = []
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND)
        if rel.parts[0] in ("enterprise", "tests") or "migrations" in rel.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hits += [
            f"{rel}:{n.lineno}" for n in ast.walk(tree) if _passes_label_as_trigger(n)
        ]
    assert hits == []


def test_the_guard_sees_a_call_that_writes_the_label():
    """The scan above has teeth: both spellings are found."""
    for src in (
        'f(triggered_by="skill_run")',
        "f(triggered_by=SKILL_RUN_TRIGGER)",
        "f(triggered_by=turn_tier_service.SKILL_RUN_TRIGGER)",
    ):
        assert any(_passes_label_as_trigger(n) for n in ast.walk(ast.parse(src)))
    assert not any(
        _passes_label_as_trigger(n)
        for n in ast.walk(ast.parse('f(triggered_by="agent")'))
    )


def test_the_seam_file_is_held_to_the_open_core_docs_guard():
    """The seam's comments describe the mechanism only; the guard greps the
    file, and only when it is edited if its `paths:` filters list it too."""
    guard = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "enterprise-docs-guard.yml"
    text = guard.read_text()
    seam_line = next(line for line in text.splitlines() if line.strip().startswith("SEAM_FILES="))
    assert "src/backend/services/peer_skill_policy.py" in seam_line
    assert text.count("- 'src/backend/services/peer_skill_policy.py'") == 2
