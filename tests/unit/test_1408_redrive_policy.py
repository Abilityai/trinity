"""#1408 — a client retry re-drives a delivered turn's settle only when that cannot charge twice.

`run_paid_turn` stores a delivered-but-unsettled turn with `complete()`, so the
payer's retry (same payment-signature + message) replays the work and may
re-drive the settle. Whether it does is decided by the outcome the earlier
settle left in the snapshot (`services/settle_outcome.redrive_allowed`):

| prior outcome      | v2 token  | v3 token  |
|--------------------|-----------|-----------|
| unknown            | no        | no        |
| failed             | re-drive  | no        |
| not_charged        | re-drive  | re-drive  |
| token_spent        | —         | no        |
| absent (pre-#1408) | re-drive  | re-drive  |
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "backend"))

from payments_py.x402.token import encode_access_token  # noqa: E402
from services import paid_turn_service as pts  # noqa: E402
from services import settle_outcome as so  # noqa: E402

pytestmark = pytest.mark.asyncio


def _token(*, single_use=False):
    auth = {"from": "0xpayer"}
    if single_use:
        auth["nonce"] = "0x" + "cd" * 32
    return encode_access_token({"payload": {"authorization": auth}})


class FakeIdem:
    def __init__(self, decision):
        self.decision = decision
        self.completed, self.failed, self.upgrades = [], [], []

    def begin(self, scope, key):
        return self.decision

    def complete(self, decision, execution_id, snapshot):
        self.completed.append((execution_id, snapshot))

    def fail(self, decision):
        self.failed.append(decision)

    def attach_execution(self, decision, execution_id):
        pass

    def upgrade_snapshot(self, scope, key, snapshot):
        self.upgrades.append((scope, key, snapshot))


class FakeDb:
    def __init__(self):
        self.logs = []

    def log_nevermined_payment(self, **kwargs):
        self.logs.append(kwargs)

    def actions(self):
        return [log["action"] for log in self.logs]


class FakePayment:
    def __init__(self, settle):
        self._settle = settle
        self.settle_calls = []

    async def verify_payment(self, **kwargs):
        return SimpleNamespace(success=True, payer="0xpayer", agent_request_id="areq-2",
                               error=None, retryable=False)

    async def settle_payment_once(self, **kwargs):
        self.settle_calls.append(kwargs)
        return self._settle


def _config():
    return SimpleNamespace(agent_name="agent-a", enabled=True, nvm_environment="sandbox",
                           nvm_plan_id="plan-1", nvm_agent_id="did:nv:1", credits_per_request=1)


def _unsettled_snapshot(outcome):
    payment = {"settled": False, "error": "x", "settle_retry_needed": True}
    if outcome is not None:
        payment["settle_outcome"] = outcome
    return {"response": "the work", "execution_id": "exec-1",
            "status": "success_unsettled", "payment": payment}


def _replay(outcome):
    return SimpleNamespace(replay=True, in_flight=False, snapshot=_unsettled_snapshot(outcome),
                           scope="paid:agent-a", key="trigger-key")


def _fresh():
    return SimpleNamespace(replay=False, in_flight=False, snapshot=None,
                           scope="paid:agent-a", key="trigger-key")


async def _run(*, decision, token, settle, execute_status="success"):
    idem, db, pay = FakeIdem(decision), FakeDb(), FakePayment(settle)

    async def _execute():
        return SimpleNamespace(status=execute_status, response="the work",
                               execution_id="exec-1")

    outcome = await pts.run_paid_turn(
        agent_name="agent-a", config=_config(), nvm_api_key="k", access_token=token,
        idem_scope="paid:agent-a", idem_key="trigger-key", execute=_execute,
        payment_service=pay, idem=idem, db=db,
    )
    return outcome, idem, db, pay


_SETTLED = SimpleNamespace(success=True, outcome=so.SETTLED, payer="0xpayer",
                           credits_redeemed="1", remaining_balance="9", tx_hash="0xtx",
                           error=None)
_UNKNOWN = SimpleNamespace(success=False, outcome=so.UNKNOWN, payer=None,
                           error="Settlement timed out; the outcome is unknown")
_FAILED = SimpleNamespace(success=False, outcome=so.FAILED, payer="0xpayer",
                          error="Cannot order plan")


class TestReplayMatrix:

    @pytest.mark.parametrize("prior,single_use,redrives", [
        (so.UNKNOWN, False, False),
        (so.UNKNOWN, True, False),
        (so.FAILED, False, True),
        (so.FAILED, True, False),
        (so.NOT_CHARGED, False, True),
        (so.NOT_CHARGED, True, True),
        (so.TOKEN_SPENT, True, False),
        (None, False, True),
        (None, True, True),
    ])
    async def test_redrive_follows_the_prior_outcome(self, prior, single_use, redrives):
        outcome, _idem, _db, pay = await _run(
            decision=_replay(prior), token=_token(single_use=single_use), settle=_SETTLED)
        assert bool(pay.settle_calls) is redrives
        if redrives:
            assert pay.settle_calls[0]["redrive_key"] == "trigger-key"
            assert outcome.kind == pts.SETTLED
        else:
            assert outcome.kind == pts.REPLAY_UNSETTLED
            assert outcome.payload["response"] == "the work"

    async def test_a_redrive_that_ends_unknown_is_recorded_so_the_next_retry_stops(self):
        outcome, idem, db, _pay = await _run(
            decision=_replay(so.NOT_CHARGED), token=_token(), settle=_UNKNOWN)
        assert outcome.kind == pts.REPLAY_UNSETTLED
        assert outcome.payload["payment"]["settle_outcome"] == so.UNKNOWN
        assert outcome.payload["payment"]["settle_retry_needed"] is False
        assert idem.upgrades and idem.upgrades[-1][2]["payment"]["settle_outcome"] == so.UNKNOWN
        assert db.actions().count("settle_unknown") == 1
        assert "settle_failed" not in db.actions()


class TestFirstSettle:

    async def test_unknown_is_logged_as_settle_unknown_and_not_retry_needed(self):
        outcome, idem, db, _pay = await _run(decision=_fresh(), token=_token(), settle=_UNKNOWN)
        assert outcome.kind == pts.UNSETTLED
        payment = outcome.payload["payment"]
        assert payment["settle_outcome"] == so.UNKNOWN
        assert payment["settle_retry_needed"] is False
        assert "settle_unknown" in db.actions() and "settle_failed" not in db.actions()
        assert idem.completed  # complete(), never fail(): the work is not re-run

    async def test_a_v2_refusal_stays_retry_needed(self):
        outcome, _idem, db, _pay = await _run(decision=_fresh(), token=_token(), settle=_FAILED)
        payment = outcome.payload["payment"]
        assert payment["settle_outcome"] == so.FAILED
        assert payment["settle_retry_needed"] is True
        assert "settle_failed" in db.actions()

    async def test_a_v3_refusal_is_final(self):
        outcome, _idem, db, _pay = await _run(
            decision=_fresh(), token=_token(single_use=True), settle=_FAILED)
        payment = outcome.payload["payment"]
        assert payment["settle_outcome"] == so.FAILED
        assert payment["settle_retry_needed"] is False
        assert "settle_failed" in db.actions()

    async def test_a_settle_that_raised_before_sending_is_not_charged(self):
        class _Raises(FakePayment):
            async def settle_payment_once(self, **kwargs):
                raise RuntimeError("plan lookup failed")

        idem, db = FakeIdem(_fresh()), FakeDb()

        async def _execute():
            return SimpleNamespace(status="success", response="w", execution_id="exec-1")

        with pytest.raises(RuntimeError):
            await pts.run_paid_turn(
                agent_name="agent-a", config=_config(), nvm_api_key="k", access_token=_token(),
                idem_scope="s", idem_key="k", execute=_execute,
                payment_service=_Raises(None), idem=idem, db=db,
            )
        stored = idem.completed[-1][1]["payment"]
        assert stored["settle_outcome"] == so.NOT_CHARGED
        assert stored["settle_retry_needed"] is True


class TestRedriveSurvivesCancel:

    async def test_a_cancelled_retry_leaves_the_redrive_settle_running(self):
        """The payer hanging up mid-redrive must not abort the settle: its claim
        would be released while the HTTP call lands, and the next retry would
        settle a v2 token again."""
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class _Slow(FakePayment):
            async def settle_payment_once(self, **kwargs):
                self.settle_calls.append(kwargs)
                started.set()
                await release.wait()
                finished.set()
                return _SETTLED

        idem, db, pay = FakeIdem(_replay(so.NOT_CHARGED)), FakeDb(), _Slow(None)

        async def _execute():
            raise AssertionError("a replay never re-executes")

        turn = asyncio.ensure_future(pts.run_paid_turn(
            agent_name="agent-a", config=_config(), nvm_api_key="k", access_token=_token(),
            idem_scope="paid:agent-a", idem_key="trigger-key", execute=_execute,
            payment_service=pay, idem=idem, db=db,
        ))
        await started.wait()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        release.set()
        await asyncio.wait_for(finished.wait(), 1)
        assert len(pay.settle_calls) == 1

    @staticmethod
    def _slow(settle):
        """A re-drive settle that blocks until released."""
        started, release = asyncio.Event(), asyncio.Event()

        class _Slow(FakePayment):
            async def settle_payment_once(self, **kwargs):
                self.settle_calls.append(kwargs)
                started.set()
                await release.wait()
                return settle

        return _Slow(None), started, release

    @staticmethod
    def _turn(pay, idem, db):
        async def _execute():
            raise AssertionError("a replay never re-executes")

        return pts.run_paid_turn(
            agent_name="agent-a", config=_config(), nvm_api_key="k", access_token=_token(),
            idem_scope="paid:agent-a", idem_key="trigger-key", execute=_execute,
            payment_service=pay, idem=idem, db=db,
        )

    @staticmethod
    async def _until(predicate, timeout=2.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                return
            await asyncio.sleep(0.01)

    async def test_a_cancelled_retry_still_records_the_redrive_settle(self):
        """Hang-up mid-redrive: the settle row and the settled snapshot are still
        written, by the detached task, without waiting for another retry."""
        pay, started, release = self._slow(_SETTLED)
        idem, db = FakeIdem(_replay(so.NOT_CHARGED)), FakeDb()

        turn = asyncio.ensure_future(self._turn(pay, idem, db))
        await started.wait()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        release.set()

        await self._until(lambda: "settle" in db.actions() and idem.upgrades)
        assert db.actions().count("settle") == 1
        assert idem.upgrades[-1][2]["payment"]["settled"] is True

    async def test_cancel_scope_mid_redrive_still_records_an_unknown(self):
        """Starlette cancels a SCOPE (level-triggered), not the task: the
        `settle_unknown` row and the stop-re-driving snapshot must still land."""
        pay, started, release = self._slow(_UNKNOWN)
        idem, db = FakeIdem(_replay(so.NOT_CHARGED)), FakeDb()

        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: self._turn(pay, idem, db))
            await asyncio.wait_for(started.wait(), 2)
            tg.cancel_scope.cancel()
            release.set()

        await self._until(lambda: "settle_unknown" in db.actions() and idem.upgrades)
        assert db.actions().count("settle_unknown") == 1
        assert idem.upgrades[-1][2]["payment"]["settle_outcome"] == so.UNKNOWN
        assert idem.upgrades[-1][2]["payment"]["settle_retry_needed"] is False
