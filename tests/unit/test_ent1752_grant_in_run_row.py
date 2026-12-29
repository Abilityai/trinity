"""A run started over an MCP sign-in, wherever its key column is read
(abilityai/trinity-enterprise#1752).

`schedule_executions.source_mcp_key_id` holds an MCP key's id, or, for a run a
signed-in person started, that sign-in's grant (`signin:<32 hex>`). A grant is
not an MCP key: nothing may look it up in the key table, take it for the key of
an agent, or show it as a key. One block per reader that DECIDES something; then
the copies, which must carry it unchanged; then one run through all of them with
the key table watched.

Which functions read the column at all is held by `test_ent1752_run_key_readers.py`.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
for _p in (_BACKEND, Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from db_harness import db_backend  # noqa: E402,F401

import _gate_world as W  # noqa: E402
import _turn_tier_world as T  # noqa: E402
import services.peer_skill_policy as _POLICY  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db.write_params import TaskExecutionFields  # noqa: E402
from db_models import McpApiKeyCreate  # noqa: E402
from models import User  # noqa: E402

pytestmark = pytest.mark.unit

GRANT = "signin:" + "ab" * 16
GRANT_2 = "signin:" + "cd" * 16
HOST = "claude.ai"


def signed_in(user_id=7, email="pat@example.com", grant=GRANT, role="user"):
    """The principal a sign-in token resolves to."""
    return User(id=user_id, username=email, email=email, role=role,
                mcp_scope="oauth", mcp_key_id=grant, mcp_key_name=HOST)


def run_row(agent=W.FIN, triggered_by="mcp", **fields):
    fields.setdefault("source_mcp_key_id", GRANT)
    fields.setdefault("source_mcp_key_name", HOST)
    return db.create_task_execution(agent_name=agent, message="please pay the invoice",
                                    triggered_by=triggered_by,
                                    fields=TaskExecutionFields(**fields)).id


@pytest.fixture
def world(db_backend, monkeypatch):
    return W.build(monkeypatch)


@pytest.fixture
def key_table(monkeypatch):
    """Every key-table method, watched. `asked` holds each text argument.

    The class is the facade's own. Other files in this suite drop `db.*` from
    `sys.modules`; after one of them ran in this process, a fresh import gives a
    new class that no call lands on."""
    table = type(db._mcp_key_ops)
    asked = []
    for name, fn in list(vars(table).items()):
        if name.startswith("__") or isinstance(fn, (staticmethod, classmethod)) or not callable(fn):
            continue

        def watched(self, *a, __fn=fn, __name=name, **kw):
            asked.extend((__name, v) for v in (*a, *kw.values()) if isinstance(v, str))
            return __fn(self, *a, **kw)
        monkeypatch.setattr(table, name, watched)
    return SimpleNamespace(asked=asked, grants=lambda: [x for x in asked if x[1].startswith("signin:")])


# ---------------------------------------------------------------------------
# Who asked: the peer rule
# ---------------------------------------------------------------------------

def test_a_grant_is_never_looked_up_as_an_agents_key(world, key_table):
    assert _POLICY.requesting_agent(source_agent=None, key_id=GRANT) is None
    assert _POLICY.requesting_agent(source_agent=W.REQ, key_id=GRANT) == W.REQ
    assert key_table.grants() == []


def test_the_key_table_itself_refuses_a_grant(world):
    """Even a key row that carried such an id would not name an agent."""
    from sqlalchemy import update
    from db.engine import get_engine
    from db.tables import mcp_api_keys
    made = db.create_agent_mcp_api_key(W.REQ, W.OWNER).id
    with get_engine().begin() as conn:
        conn.execute(update(mcp_api_keys).where(mcp_api_keys.c.id == made).values(id=GRANT))
    assert db.get_agent_name_for_agent_key(GRANT) is None


def test_a_signed_in_persons_run_is_not_a_peers(world, key_table):
    db.assign_skill(W.FIN, "pay-invoice", "owner")
    row = db.get_execution_requester(run_row(source_user_email="pat@example.com"))
    assert _POLICY.run_requester(W.FIN, row) is None
    assert key_table.grants() == []


def test_the_requester_read_is_by_name(world):
    """Each column lands on its own name, and the read is exactly these columns
    (never the row's response or log). `triggered_by` (ent#1891) is the row's
    own label, which the peer rule's run-grant seam reads."""
    row = db.get_execution_requester(run_row(source_agent_name=W.REQ, triggered_by="agent"))
    assert (row.agent_name, row.status, row.source_agent_name, row.source_mcp_key_id,
            row.triggered_by) == (W.FIN, "running", W.REQ, GRANT, "agent")
    assert tuple(row) == (W.FIN, "running", W.REQ, GRANT, "agent")


# ---------------------------------------------------------------------------
# Who asked: the approval gate
# ---------------------------------------------------------------------------

def test_the_gate_sees_a_signed_in_person_not_a_key():
    asker = _GATE.requester_from_principal(signed_in())
    assert (asker.key, asker.display(), asker.mcp_key_id, asker.is_person) == \
        (GRANT, "pat@example.com", None, False)


def test_no_requester_can_hold_a_grant_as_a_key():
    """Every constructor, also the one a retry goes through."""
    assert _GATE.Requester(kind="other", key="x", mcp_key_id=GRANT).mcp_key_id is None
    assert _GATE.Requester(kind="other", key="x", mcp_key_id="Zk3v9-Q").mcp_key_id == "Zk3v9-Q"
    again = _GATE.requester_for_dispatch(triggered_by="retry", source_user_email="pat@example.com",
                                         source_mcp_key_id=GRANT)
    assert again.mcp_key_id is None


def test_a_gated_request_over_a_sign_in_waits_and_names_the_person(world, key_table):
    with pytest.raises(_GATE.SkillApprovalRequired) as info:
        W.chat(signed_in(user_id=world.other_id, email=W.OTHER_EMAIL))
    record = db.get_gate_request(info.value.request_id)
    assert record["requester_mcp_key_id"] is None
    assert record["requester_key"] == GRANT
    assert record["dispatch"]["source_mcp_key_id"] == GRANT      # the approved run is still theirs
    assert W.OTHER_EMAIL in json.dumps(W.card(info.value.request_id), default=str)
    assert "A caller" not in json.dumps(W.card(info.value.request_id), default=str)
    assert key_table.grants() == []


def test_an_approver_over_a_sign_in_cannot_approve_their_own_request(world):
    """The owner approves this skill. Over a sign-in the same account waits."""
    with pytest.raises(_GATE.SkillApprovalRequired):
        W.chat(signed_in(user_id=world.owner_id, email=W.OWNER_EMAIL))


# ---------------------------------------------------------------------------
# What the run may do: rated as the account, never by the column
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("user_id", [T.OWNER_ID, T.ADMIN_ID, T.MATE_ID])
def test_a_run_rates_the_same_with_a_grant_as_with_a_key(user_id):
    import services.turn_tier_service as tier

    def rated(key_id):
        row = SimpleNamespace(**{c: None for c in tier.LEDGER_COLUMNS})
        row.id, row.agent_name, row.triggered_by = "r1", T.AGENT, "mcp"
        row.source_user_id, row.source_mcp_key_id = user_id, key_id
        world = T.World(executions={"r1": row})
        world.get_mcp_key_scope = {"Zk3v9-QpX_1aBcDeFgHiJk": "user"}.get   # the person's own key
        return tier.turn_actor(world, T.AGENT, execution=row)

    assert rated(GRANT) == rated("Zk3v9-QpX_1aBcDeFgHiJk")


def test_a_run_over_a_sign_in_is_not_the_persons_own_conversation():
    import services.turn_tier_service as tier
    row = {"triggered_by": "chat", "source_channel": None, "schedule_id": None}
    assert tier.persons_conversation_turn(SimpleNamespace(**row, source_mcp_key_id=None)) is True
    assert tier.persons_conversation_turn(SimpleNamespace(**row, source_mcp_key_id=GRANT)) is False


# ---------------------------------------------------------------------------
# Shared memory: a row an agent's key started beside a turn that holds the shell
# ---------------------------------------------------------------------------

def test_a_signed_in_owners_run_is_not_a_row_the_agents_key_started(world, monkeypatch):
    """`memory_subject._started_by_a_key_beside_a_shell_turn` asks which agent
    the row's key belongs to. A sign-in is no agent's key: beside a visitor's
    turn that holds the shell, the owner's run from an app keeps the agent's
    shared memory, where a row the agent's own key started loses it. Even a key
    row that carried the grant as its id does not make it one."""
    import services.memory_subject as subject
    import services.turn_tier_service as tier
    from sqlalchemy import update
    from db.engine import get_engine
    from db.tables import mcp_api_keys

    monkeypatch.setattr(tier, "visitor_shell_allowed", lambda _db, _name: True)
    db.create_task_execution(agent_name=W.FIN, message="hello", triggered_by="mcp")   # a visitor's turn, running
    own_key = db.create_agent_mcp_api_key(W.FIN, W.OWNER).id
    mine = dict(source_user_id=world.owner_id, source_user_email=W.OWNER_EMAIL)

    by_key = db.get_execution(run_row(triggered_by="manual", source_mcp_key_id=own_key, **mine))
    assert subject._started_by_a_key_beside_a_shell_turn(db, by_key) is True, "the control: a key's row is caught"
    assert subject.shared_memory_turn(by_key).allowed is False

    with get_engine().begin() as conn:
        conn.execute(update(mcp_api_keys).where(mcp_api_keys.c.id == own_key).values(id=GRANT))
    signed_in_run = db.get_execution(run_row(**mine))
    assert signed_in_run.source_mcp_key_id == GRANT
    assert subject._started_by_a_key_beside_a_shell_turn(db, signed_in_run) is False
    assert subject.shared_memory_turn(signed_in_run).allowed is True


# ---------------------------------------------------------------------------
# Retry keys
# ---------------------------------------------------------------------------

def test_two_sign_ins_with_one_retry_key_are_two_callers():
    from services.idempotency_service import make_caller_scope
    one, two = (make_caller_scope("a", signed_in(grant=g)) for g in (GRANT, GRANT_2))
    assert one != two
    assert one == f"agent:a:caller:{GRANT}"                       # no `key:` in front of a grant


# ---------------------------------------------------------------------------
# The audit log
# ---------------------------------------------------------------------------

def _audit(**kw):
    from services.platform_audit_service import AuditEventType, PlatformAuditService
    event_id = asyncio.run(PlatformAuditService().log(
        event_type=AuditEventType.EXECUTION, event_action="probe", source="api", **kw))
    assert event_id, "the row was not written"
    return db.get_audit_entry(event_id)


def _details(row):
    return json.loads(row["details"]) if isinstance(row["details"], str) else (row["details"] or {})


def test_the_audit_log_files_a_sign_in_under_the_account(world):
    row = _audit(actor_user=signed_in(user_id=world.other_id, email=W.OTHER_EMAIL),
                 details={"kept": 1})
    assert (row["actor_type"], row["actor_id"], row["actor_email"]) == \
        ("user", str(world.other_id), W.OTHER_EMAIL)
    assert (row["mcp_key_id"], row["mcp_key_name"], row["mcp_scope"]) == (None, None, "oauth")
    assert _details(row) == {"kept": 1, "sign_in_grant": GRANT, "sign_in_client": HOST}


def test_a_tool_call_the_mcp_server_reports_is_filed_under_the_account(world):
    """`POST /api/internal/audit` sends no principal, only what the token resolved to."""
    row = _audit(mcp_key_id=GRANT, mcp_key_name=HOST, mcp_scope="oauth", actor_email=W.OTHER_EMAIL)
    assert (row["actor_type"], row["actor_id"], row["actor_email"]) == \
        ("user", str(world.other_id), W.OTHER_EMAIL)
    assert row["mcp_key_id"] is None and _details(row)["sign_in_grant"] == GRANT


def test_an_account_the_report_does_not_name_is_never_the_platform_or_a_client(world):
    row = _audit(mcp_key_id=GRANT, mcp_scope="oauth", actor_email="gone@example.com")
    assert (row["actor_type"], row["actor_email"]) == ("user", "gone@example.com")
    assert row["actor_id"] not in (GRANT, "trinity-system")


def test_a_key_in_the_audit_log_is_unchanged(world):
    row = _audit(mcp_key_id="Zk3v9-Q", mcp_key_name="laptop", mcp_scope="user")
    assert (row["actor_type"], row["mcp_key_id"], row["mcp_key_name"]) == \
        ("mcp_client", "Zk3v9-Q", "laptop")
    assert "sign_in_grant" not in _details(row)


def test_a_script_run_names_the_grant_as_a_grant(world):
    import services.script_playbook_service as scripts
    asked = scripts._requester(run_row(source_user_id=world.other_id))
    assert (asked["mcp_key_id"], asked["sign_in_grant"]) == (None, GRANT)
    asked = scripts._requester(run_row(source_mcp_key_id="Zk3v9-Q"))
    assert asked["mcp_key_id"] == "Zk3v9-Q" and "sign_in_grant" not in asked, "a key's row is as before"


# ---------------------------------------------------------------------------
# What the agent reads
# ---------------------------------------------------------------------------

def test_the_agent_is_told_where_the_person_signed_in():
    from services.platform_prompt_service import ExecutionContext, _render_triggered_by
    line = _render_triggered_by(ExecutionContext(
        triggered_by="mcp", source_mcp_key_name=HOST, source_mcp_key_id=GRANT,
        source_user_email="pat@example.com"))
    assert line == "mcp (signed in from: 'claude.ai', user: 'pat@example.com')"
    line = _render_triggered_by(ExecutionContext(
        triggered_by="mcp", source_mcp_key_name="laptop", source_mcp_key_id="Zk3v9-Q"))
    assert line == "mcp (mcp key: 'laptop')"


SIGNED_IN = "signed in from: 'claude.ai'"


def test_a_chat_tells_the_agent_so(world, monkeypatch):
    import services.chat_execution_service as chat
    from models import ChatMessageRequest
    monkeypatch.setattr(chat, "is_execution_context_enabled", lambda: True)
    payload = chat.build_chat_payload(
        name=W.FIN, request=ChatMessageRequest(message="hi"), triggered_by="mcp",
        current_user=signed_in(), x_source_agent=None, task_execution_id=run_row())
    assert SIGNED_IN in payload["system_prompt"]


def test_a_pushed_run_tells_the_agent_so(world, monkeypatch):
    """Through `execute_task`, which hands the column to the prompt it composes."""
    from unittest.mock import AsyncMock
    tes, prompts = W._TES, []
    monkeypatch.setattr(tes, "agent_post_with_retry", AsyncMock(side_effect=RuntimeError("no agent")))
    real = tes.compose_system_prompt
    monkeypatch.setattr(tes, "is_execution_context_enabled", lambda: True)
    monkeypatch.setattr(tes, "compose_system_prompt",
                        lambda **kw: prompts.append(real(**kw)) or prompts[-1])
    W.execute(message="hi", triggered_by="mcp", source_user_id=world.other_id,
              source_user_email=W.OTHER_EMAIL, source_mcp_key_id=GRANT, source_mcp_key_name=HOST)
    assert len(prompts) == 1 and SIGNED_IN in prompts[0]


def test_a_pulled_run_tells_the_agent_so(world, monkeypatch):
    import services.pull_coordination_service as pull
    monkeypatch.setattr(pull, "is_execution_context_enabled", lambda: True)
    answer = pull._build_claim_response({
        "id": run_row(), "agent_name": W.FIN, "message": "hi", "triggered_by": "mcp",
        "source_user_email": W.OTHER_EMAIL, "source_mcp_key_id": GRANT,
        "source_mcp_key_name": HOST, "backlog_metadata": None})
    assert SIGNED_IN in json.dumps(answer)


# ---------------------------------------------------------------------------
# The copies
# ---------------------------------------------------------------------------

def _scheduler_copy(run):
    """The scheduler's own model of the row, and what a retry rebuilds from it."""
    sys.path.insert(0, str(_REPO / "src")) if str(_REPO / "src") not in sys.path else None
    from scheduler.models import ExecutionOrigin
    origin = ExecutionOrigin.from_payload({"source_mcp_key_id": GRANT, "source_mcp_key_name": HOST})
    return origin.mcp_key_id


COPIES = {
    "the row": lambda run: db.get_execution(run).source_mcp_key_id,
    "the agent's list": lambda run: next(
        r["source_mcp_key_id"] for r in db.get_agent_executions_summary(W.FIN, limit=5) if r["id"] == run),
    "the fleet list": lambda run: next(
        r["source_mcp_key_id"] for r in db.get_fleet_executions(None) if r["id"] == run),
    "the turn's own columns": lambda run: db.get_turn_attribution(run)["source_mcp_key_id"],
    "the scheduler": _scheduler_copy,
}


@pytest.mark.parametrize("read", COPIES.values(), ids=COPIES.keys())
def test_a_copy_carries_the_grant_unchanged(world, read):
    assert read(run_row()) == GRANT


# ---------------------------------------------------------------------------
# All of it at once, with the key table watched
# ---------------------------------------------------------------------------

def test_no_reader_asks_the_key_table_about_a_grant(world, key_table):
    db.create_mcp_api_key(W.OWNER, McpApiKeyCreate(name="watched"))
    assert key_table.asked, "the watch sees nothing"
    db.assign_skill(W.FIN, "pay-invoice", "owner")
    run = run_row(source_user_id=world.other_id, source_user_email=W.OTHER_EMAIL)
    person = signed_in(user_id=world.other_id, email=W.OTHER_EMAIL)
    asyncio.run(_GATE.check_invocation(
        W.FIN, via="skill_tool", invoked="pay-invoice", names=["pay-invoice"], resolved=True,
        execution_id=run, current_user=person))
    with pytest.raises(_GATE.SkillApprovalRequired):
        W.chat(person)
    _audit(actor_user=person)
    _audit(mcp_key_id=GRANT, mcp_scope="oauth", actor_email=W.OTHER_EMAIL)
    for read in COPIES.values():
        read(run)
    assert key_table.grants() == []


# ---------------------------------------------------------------------------
# An agent's key reading back its own dispatch (abilityai/trinity-enterprise#1844)
# ---------------------------------------------------------------------------

def test_a_grant_is_never_an_agents_key_reading_back_its_dispatch(world):
    """The read-back opens a row that names the agent AND carries the key's
    id. A grant is no key's id: a row that carries one never matches, a
    principal whose key id is a grant gets no reach, and the fan-out batch's
    WHERE drops a leg that carries one, even if the two strings were equal."""
    import dependencies as dep

    target = "gate1844-target"
    db.register_agent_owner(target, W.OTHER)              # another owner's agent: the share tier
    owner_id = db.get_user_by_username(W.OWNER)["id"]
    key_id = db.create_agent_mcp_api_key(W.FIN, W.OWNER).id
    mine = dict(source_agent_name=W.FIN, fan_out_id="fo_grant1844", source_user_id=owner_id)

    by_key = db.get_execution(run_row(agent=target, fan_out_task_id="key", **{**mine, "source_mcp_key_id": key_id}))
    by_grant = db.get_execution(run_row(agent=target, fan_out_task_id="grant", **mine))
    assert by_grant.source_mcp_key_id == GRANT
    assert dep.row_is_own_agents_dispatch(dep.OwnDispatchReach(W.FIN, key_id), by_key) is True, "the control"
    assert dep.row_is_own_agents_dispatch(dep.OwnDispatchReach(W.FIN, GRANT), by_grant) is False

    def principal(key):
        return User(id=owner_id, username=W.OWNER, email=W.OWNER_EMAIL, role="creator",
                    mcp_scope="agent", agent_name=W.FIN, mcp_key_id=key)
    assert dep.own_dispatch_reach(principal(key_id), target, owner_id) == (W.FIN, key_id), "the control"
    assert dep.own_dispatch_reach(principal(GRANT), target, owner_id) is None

    def legs(key):
        return [r["id"] for r in db.get_fan_out_executions(target, "fo_grant1844", source_user_id=-1,
                                                             dispatched_with=(W.FIN, key))]
    assert legs(key_id) == [by_key.id], "the control"
    assert legs(GRANT) == []
