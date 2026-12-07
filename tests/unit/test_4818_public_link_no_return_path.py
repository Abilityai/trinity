"""abilityai/trinity#4818 (part b) — a delegation from a turn with no return
path is told so, and its wake is not run.

On a public link the visitor's page shows only what the visitor's own turn
answers: nothing writes into a public chat after that turn ends. A delegation
from such a turn used to get a receipt promising a wake (`on_ending`), so the
agent ended its turn; the wake then ran and its reply stayed on the wake's own
run, where the visitor never sees it. Paid (x402) and inbound A2A turns are the
same: nothing reaches their caller after the turn.

Now the dispatch reads the turn the call came from (the link the callee row
records, `continues_execution_id`) once, and when that turn's trigger is
`public` (not a Workspace turn), `paid` or `a2a`:

* the receipt says `wake_on_ending: {"effective": false, "source":
  "conversation"}` — the MCP server prints `wake: "none"`,
  `wake_reason: "no_return_path"` — on every receipt the backend builds;
* the verdict is kept in the callee row's call terms (#4538), and the ending
  starts no wake: audited `skipped_no_return_path`.

Best-effort, in one safe direction: a terms write that fails, or terms purged
after 24 h, wake as before (a turn whose reply reaches nobody — the old
behaviour). A receipt can say `none` while the ending still wakes; it can never
say `on_ending` while the wake is stood down, because both read the one verdict.

Driven through the REAL ``/task`` dispatch and the REAL hook over one real
database (the #4538 harness), and the REAL pulled ``/chat`` turn (the #3127
harness).

Related flow: docs/memory/feature-flows/agent-to-agent-collaboration.md
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_3127_pull_chat as _PULL  # noqa: E402 — the #3127 harness (pulled /chat)
import test_4536_wake_window as T  # noqa: E402 — the #4536 harness
import test_4538_wake_opt_out as _OPT  # noqa: E402 — the real /task dispatch
from db_harness import db_backend, count as _hcount  # noqa: E402,F401

import services.chat_execution_service as _CE  # noqa: E402
from database import db  # noqa: E402
from db.write_params import TaskExecutionFields  # noqa: E402
from models import ParallelTaskRequest, User  # noqa: E402

_WAKE = T._WAKE
BOSS, WORKER = T.BOSS, T.WORKER
OWNER = "zq4538-owner"
pytestmark = pytest.mark.unit

# The harnesses' fixtures, bound by name so pytest finds them here.
world = T.world
calls = _OPT.calls
tmp_db = _PULL.tmp_db
turn_env = _PULL.turn_env

NO_RETURN = {"effective": False, "source": "conversation"}


# ---------------------------------------------------------------------------
# the caller's turn, and a call made from inside it
# ---------------------------------------------------------------------------

def _turn(triggered_by: str, *, channel: str | None = None, agent: str = BOSS,
          continues: str | None = None, email: str = "anonymous (1.2.3.4)") -> str:
    """A RUNNING turn of ``agent``, written the way its producer writes it:
    a public-link turn carries the visitor's email or ``anonymous (ip)`` and no
    channel; a Workspace turn is ``public`` with ``source_channel="portal"``."""
    return db.create_task_execution(
        agent_name=agent, message="ask the worker", triggered_by=triggered_by,
        fields=TaskExecutionFields(source_user_email=email, source_channel=channel,
                                   continues_execution_id=continues),
    ).id


def _key_in(calls, turn: str | None, agent: str = BOSS) -> User:
    """``agent``'s own key, acting in ``turn`` (``X-Trinity-Execution-Id``)."""
    key = User(
        id=calls.owner_id, username=OWNER, email="owner@example.com", role="operator",
        agent_name=agent, mcp_scope="agent", mcp_key_id="k-" + agent,
        mcp_key_name=f"agent-{agent}-key",
    )
    key._acting_execution_id = turn
    return key


def _ids_on(agent: str) -> set:
    from db.engine import get_engine
    from sqlalchemy import text

    with get_engine().connect() as conn:
        return {r[0] for r in conn.execute(
            text("SELECT id FROM schedule_executions WHERE agent_name = :a"), {"a": agent})}


async def _call(calls, turn, *, key=None, target=WORKER, **body):
    """One ``POST /task`` from BOSS's key acting in ``turn``. (child id, answer)."""
    calls.n += 1
    before = _ids_on(target)
    answer = await _CE.dispatch_parallel_task(
        request=ParallelTaskRequest(message="ping", **body),
        name=target,
        current_user=_key_in(calls, turn),
        container=SimpleNamespace(status="running"),
        x_source_agent=BOSS,
        x_via_mcp="true",
        idempotency_key=key or f"zq4818-{calls.n}",
        x_event_trigger=None,
        x_internal_secret=None,
    )
    if getattr(answer, "snapshot", None) is not None:     # an idempotent replay
        return None, answer.snapshot
    (child,) = _ids_on(target) - before
    return child, answer


async def _ends(execution_id: str):
    T._end(execution_id)
    return await _WAKE.maybe_wake_caller(execution_id)


def _wake_rows() -> int:
    return _hcount("schedule_executions", "agent_name=:a AND triggered_by='caller_wake'", a=BOSS)


def _audits(world, status: str) -> list:
    return [(a["status"], a.get("reason")) for a in world.audits if a["status"] == status]


def _delegate_and_end(calls, turn, **body):
    async def go():
        child, answer = await _call(calls, turn, async_mode=True, **body)
        return child, answer, await _ends(child)

    return asyncio.run(go())


# ---------------------------------------------------------------------------
# (1)+(2) the issue's case: a visitor's turn on a public link
# ---------------------------------------------------------------------------

def test_a_public_link_turns_delegation_is_told_no_wake_will_reach_the_visitor(world, calls):
    child, answer, woken = _delegate_and_end(calls, _turn("public"))
    assert answer["status"] == "accepted"
    assert answer["wake_on_ending"] == NO_RETURN, (
        "the receipt promised a wake whose reply the visitor's page never shows")
    assert woken is None
    assert _wake_rows() == 0, "the wake ran and wrote its reply nowhere the visitor can see"
    assert _audits(world, "skipped_no_return_path") == [
        ("skipped_no_return_path", "no_return_path")]
    # Its own audit status: a count of callers who declined must not count it.
    assert _audits(world, "skipped_declined") == []
    assert _WAKE._call_terms(WORKER, child)["no_return_path"] is True


def test_the_stored_receipt_a_replay_answers_with_says_the_same(world, calls):
    turn = _turn("public")

    async def go():
        _child, first = await _call(calls, turn, key="zq4818-replay", async_mode=True)
        _none, again = await _call(calls, turn, key="zq4818-replay", async_mode=True)
        return first, again

    first, again = asyncio.run(go())
    assert first["wake_on_ending"] == NO_RETURN
    assert again["wake_on_ending"] == NO_RETURN


def test_a_wake_of_a_public_root_that_delegates_again_has_no_return_path_either(world, calls):
    """The link is recorded at the root of a continuation chain, so a turn that
    continues a visitor's turn (a wake, an answered ask) is the visitor's too."""
    root = _turn("public")
    T._end(root)
    wake = _turn("caller_wake", continues=root, email=None)
    _child, answer, woken = _delegate_and_end(calls, wake)
    assert answer["wake_on_ending"] == NO_RETURN
    assert woken is None


@pytest.mark.parametrize("trigger", ["paid", "a2a"])
def test_paid_and_inbound_a2a_turns_have_no_return_path(world, calls, trigger):
    """A paid (x402) caller and an outside agent get the turn's own answer and
    nothing after it."""
    _child, answer, woken = _delegate_and_end(calls, _turn(trigger))
    assert answer["wake_on_ending"] == NO_RETURN
    assert woken is None
    assert _wake_rows() == 0


def test_a_workspace_feedback_filing_turn_is_caught_too(world, calls):
    """Stated consequence: the Workspace's capture-feedback turn dispatches as
    `public` with no channel (nobody reads its output), so it reads the same."""
    _child, answer, woken = _delegate_and_end(calls, _turn("public", email="client@example.com"))
    assert answer["wake_on_ending"] == NO_RETURN
    assert woken is None


# ---------------------------------------------------------------------------
# (4) the other shape: the owner's switch is off
# ---------------------------------------------------------------------------

def test_with_the_wake_switched_off_a_public_turn_still_reads_in_the_turn(world, calls, monkeypatch):
    """`opted_out` tells an agent to `set_reminder`, and a reminder's turn
    cannot reach the visitor either: the receipt names the path, not the switch."""
    from services.wake_policy import WakeVerdict

    off = WakeVerdict(enabled=False, source="agent")
    monkeypatch.setattr(_CE.wake_policy, "resolve", lambda _a: off)
    monkeypatch.setattr(_WAKE, "_resolve_policy", lambda _a: off)
    _child, answer, woken = _delegate_and_end(calls, _turn("public"))
    assert answer["wake_on_ending"] == NO_RETURN
    assert woken is None
    assert world.audits == [], "a caller that is never woken stays silent in the audit"


# ---------------------------------------------------------------------------
# turns that DO have a way back keep the wake
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("trigger, channel", [
    ("public", "portal"),   # a Workspace turn: report-back reaches the person, and its wake
    ("chat", None),         # an agent chat thread: the wake's reply is posted there (#4537)
    ("room", "room"),       # a room has its own Work tab (stops at the trigger check)
    ("schedule", None),
    # A Slack or Telegram DM turn's message starts with the same public-link
    # header, and its delegated runs report back into the channel themselves.
    ("slack", "slack"),
    ("telegram", "telegram"),
])
def test_a_turn_with_a_way_back_keeps_its_wake(world, calls, trigger, channel):
    child, answer, woken = _delegate_and_end(
        calls, _turn(trigger, channel=channel, email="person@example.com"))
    assert answer["wake_on_ending"] == {"effective": True, "source": "instance"}
    assert woken, f"a {trigger} turn lost its wake"
    assert _WAKE._call_terms(WORKER, child) is None, "terms were written with nothing to record"


def test_a_rest_call_without_the_turn_header_keeps_todays_receipt(world, calls):
    """No link on the callee row: nothing says where the call came from."""
    _child, answer, woken = _delegate_and_end(calls, None)
    assert answer["wake_on_ending"] == {"effective": True, "source": "instance"}
    assert woken


def test_a_declined_call_from_a_public_turn_is_the_callers_own_choice(world, calls):
    """`wake: false` wins: the receipt confirms the caller's word."""
    _child, answer, woken = _delegate_and_end(calls, _turn("public"), wake=False)
    assert answer["wake_on_ending"] == {"effective": False, "source": "call"}
    assert woken is None
    assert _audits(world, "skipped_declined") == [("skipped_declined", "caller_declined")]


# ---------------------------------------------------------------------------
# best-effort, in the one safe direction
# ---------------------------------------------------------------------------

def test_a_terms_write_that_fails_says_none_and_the_ending_still_wakes(world, calls, monkeypatch):
    """The documented direction: the receipt read the verdict, the row kept
    nothing, so the ending wakes as before — a wasted turn, never a promise
    broken the other way."""
    real_begin = _WAKE._begin_idempotency

    def _begin(scope, key):
        if key.startswith("caller_wake:terms:"):
            raise RuntimeError("db down")
        return real_begin(scope, key)

    monkeypatch.setattr(_WAKE, "_begin_idempotency", _begin)
    _child, answer, woken = _delegate_and_end(calls, _turn("public"))
    assert answer["wake_on_ending"] == NO_RETURN
    assert woken, "terms that were not kept stood the wake down"


def test_terms_purged_after_their_day_wake(world, calls):
    from db.engine import get_engine
    from sqlalchemy import text

    async def go():
        child, _answer = await _call(calls, _turn("public"), async_mode=True)
        with get_engine().begin() as conn:     # what the 24 h purge does
            conn.execute(text("DELETE FROM idempotency_keys WHERE idempotency_key = :k"),
                         {"k": f"caller_wake:terms:{child}"})
        return await _ends(child)

    assert asyncio.run(go())


def test_unreadable_terms_wake(world, calls, monkeypatch):
    async def go():
        child, _answer = await _call(calls, _turn("public"), async_mode=True)

        def _boom(scope, key):
            if key.startswith("caller_wake:terms:"):
                raise RuntimeError("pool timeout")
            return None

        monkeypatch.setattr(_WAKE, "_peek_idempotency", _boom)
        return await _ends(child)

    assert asyncio.run(go()), "a read error stood the wake down"


def test_an_unreadable_link_is_todays_receipt_and_wake(world, calls, monkeypatch):
    turn = _turn("public")

    def _boom(_execution_id):
        raise RuntimeError("pool timeout")

    monkeypatch.setattr(db, "get_turn_attribution", _boom)
    assert _WAKE.no_return_path(BOSS, turn) is False


# ---------------------------------------------------------------------------
# the verdict itself
# ---------------------------------------------------------------------------

def test_the_verdict_reads_only_the_callers_own_turn(world):
    public = _turn("public")
    foreign = _turn("public", agent=WORKER)
    assert _WAKE.no_return_path(BOSS, public) is True
    assert _WAKE.no_return_path(BOSS, foreign) is False, "another agent's turn decided"
    assert _WAKE.no_return_path(BOSS, None) is False
    assert _WAKE.no_return_path(BOSS, "no-such-turn") is False
    assert _WAKE.no_return_path(None, public) is False
    assert _WAKE.no_return_path(BOSS, _turn("public", channel="portal")) is False


def test_the_trigger_set_is_public_paid_and_a2a():
    assert _WAKE.NO_RETURN_PATH_TRIGGERS == frozenset({"public", "paid", "a2a"})


def test_a_self_task_or_a_persons_call_makes_no_claim(world, calls):
    """No caller to wake: the receipt stays `{}`, as before."""
    assert _CE._wake_on_ending_receipt(None, WORKER, no_return_path=True) == {}
    assert _CE._wake_on_ending_receipt(WORKER, WORKER, no_return_path=True) == {}


# ---------------------------------------------------------------------------
# (11) every receipt the backend builds carries the verdict
# ---------------------------------------------------------------------------

def test_a_queued_receipt_carries_it(world, calls, monkeypatch):
    async def _queued(**_kw):
        return SimpleNamespace(state="queued_persistent", pull=True), 900

    monkeypatch.setattr(_CE, "_acquire_task_capacity", _queued)
    monkeypatch.setattr(_CE, "_queue_wait_fields", lambda *a, **k: {})

    async def go():
        return await _call(calls, _turn("public"), async_mode=True)

    _child, answer = asyncio.run(go())
    assert answer["status"] == "queued"
    assert answer["wake_on_ending"] == NO_RETURN


def test_the_sync_backlogs_timeout_receipt_carries_it(world, calls, monkeypatch):
    """A sync call that waited out the long-poll is answered with a stored
    receipt (`queued_timeout`), which a replay answers with."""
    stored = []

    async def _never(*_a, **_k):
        raise asyncio.TimeoutError

    monkeypatch.setattr(_CE, "wait_for_sync_terminal", _never)
    monkeypatch.setattr(_CE, "_queue_wait_fields", lambda *a, **k: {})
    monkeypatch.setattr(_CE.idempotency_service, "complete",
                        lambda idem, eid, payload: stored.append(payload))
    child = T._callee_run()
    from services.chat_signals import ChatDispatchError

    with pytest.raises(ChatDispatchError):
        asyncio.run(_CE._dispatch_sync_backlog(
            name=WORKER, execution_id=child, sync_effective_timeout=1, idem=object(),
            x_source_agent=BOSS, declined=False, no_return_path=True))
    assert stored[-1]["status"] == "queued_timeout"
    assert stored[-1]["wake_on_ending"] == NO_RETURN


def test_the_sync_dispatch_hands_the_verdict_to_the_backlog(world, calls, monkeypatch):
    """The join: `/task` sync at capacity reaches the backlog with the verdict."""
    seen = {}

    async def _queued(**_kw):
        return SimpleNamespace(state="queued_persistent", pull=False), 900

    async def _backlog(**kw):
        seen.update(kw)
        return {"status": "success"}

    monkeypatch.setattr(_CE, "_dispatch_sync", _REAL_DISPATCH_SYNC)
    monkeypatch.setattr(_CE, "_acquire_task_capacity", _queued)
    monkeypatch.setattr(_CE, "_dispatch_sync_backlog", _backlog)
    asyncio.run(_call(calls, _turn("public"), async_mode=False))
    assert seen["no_return_path"] is True and seen["x_source_agent"] == BOSS


_REAL_DISPATCH_SYNC = _CE._dispatch_sync


class TestThePulledChat:
    """A pulled `/chat` keeps call terms (#4538) and answers a stored
    `queued_timeout` receipt when its wait runs out."""

    @pytest.fixture
    def env(self, turn_env):
        return turn_env

    def _visitor_key(self, turn):
        key = SimpleNamespace(id=1, email="u1@example.com", username="u1", mcp_key_id=None,
                              mcp_key_name=None, mcp_scope="agent", agent_name="caller")
        key._acting_execution_id = turn
        return key

    def _pulled(self, env, key):
        from models import ChatMessageRequest

        return asyncio.run(env.ce.run_chat_turn(
            name="alpha", request=ChatMessageRequest(message="hello"),
            current_user=key, x_source_agent="caller", triggered_by="agent",
            task_execution_id=env.row.id, _chat_subscription_id=None,
            chat_activity_id="act-chat", collaboration_activity_id="act-collab",
            session=env.session, execution=SimpleNamespace(id="q1"), queue_result="queued",
            is_queued=False, chat_timeout=900, idem="IDEM", capacity=None, chain_depth=2,
        ))

    def test_its_timeout_receipt_and_its_terms_carry_the_verdict(self, env, monkeypatch):
        from services.chat_signals import ChatDispatchError
        from services.wake_policy import WakeVerdict
        import services.caller_wake_service as wake

        monkeypatch.setattr(env.ce.wake_policy, "resolve",
                            lambda _a: WakeVerdict(enabled=True, source="instance"))
        turn = env.db.create_task_execution(
            "caller", "ask", triggered_by="public",
            fields=TaskExecutionFields(source_user_email="anonymous (1.2.3.4)"),
        ).id
        _PULL._timed_out(env)
        with pytest.raises(ChatDispatchError):
            self._pulled(env, self._visitor_key(turn))
        (_, _eid, receipt), _ = env.idem.complete.call_args
        assert receipt["status"] == "queued_timeout"
        assert receipt["wake_on_ending"] == NO_RETURN
        assert wake._call_terms("alpha", env.row.id)["no_return_path"] is True



# ---------------------------------------------------------------------------
# (c) the contract says what a visitor's turn does, keyed on the receipt
# ---------------------------------------------------------------------------

def test_the_contract_keys_the_rule_on_the_receipt_not_on_the_public_link_header(world):
    """A Slack, Telegram or WhatsApp DM turn's message starts with the same
    Public Link Access Mode header (`build_public_chat_context`), and Slack and
    Telegram have a working report-back. A rule keyed on the header would tell
    those turns to hold their turn and read the result; keyed on the receipt,
    it reaches exactly the turns the backend found have no return path."""
    from db.public_chat import PUBLIC_LINK_MODE_HEADER
    from services.platform_prompt_service import DELEGATION_CONTRACT

    dm = db.build_public_chat_context("zq4818-slack-dm-session", "hi")
    assert dm.startswith(PUBLIC_LINK_MODE_HEADER), "the premise: a channel DM shares the header"
    assert "Public Link Access Mode" not in DELEGATION_CONTRACT
    (bullet,) = [b for b in DELEGATION_CONTRACT.split("\n") if "`wake`" in b]
    rule = bullet.split("`none`", 1)[1]
    assert "never on `no_return_path`" in rule
    assert "read the result before your turn ends" in rule.split("`no_return_path`", 1)[1]
