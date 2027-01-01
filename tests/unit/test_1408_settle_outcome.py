"""#1408 — every Nevermined settle ends in one named outcome.

A settle that may have landed is never retried. The facilitator burns credits on
every successful ``settle_permissions`` call, and ``asyncio.wait_for`` around
``asyncio.to_thread`` does not stop the HTTP request, so a retry after a local
timeout could settle twice. The outcomes:

* ``settled``     — the facilitator answered success;
* ``failed``      — the facilitator answered at the settle stage and refused
                    (sandbox: this consumes a v3 token's nonce);
* ``not_charged`` — the request never reached the settle stage (busy gate,
                    HTTP 4xx validation refusal: sandbox shows ``BCK.X402.0013``
                    leaves a v3 token usable);
* ``unknown``     — the request may have landed (timeout, network error,
                    HTTP 5xx, ``BCK.X402.0059`` on a re-drive);
* ``token_spent`` — ``BCK.X402.0059`` on the first settle of a fresh claim: the
                    payer presented a v3 token that was already settled.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "backend"))

from payments_py.common.payments_error import PaymentsError  # noqa: E402
from payments_py.x402.token import encode_access_token  # noqa: E402
from services import nevermined_payment_service as nps  # noqa: E402
from services import settle_outcome as so  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _config():
    return SimpleNamespace(
        agent_name="agent-a", nvm_plan_id="plan-1", nvm_agent_id="did:nv:1",
        nvm_environment="sandbox", credits_per_request=1, enabled=True,
    )


def _token(*, single_use=False):
    auth = {"from": "0xpayer"}
    if single_use:
        auth["nonce"] = "0x" + "ab" * 32
    return encode_access_token({
        "payload": {"authorization": auth},
        "accepted": {"scheme": "nvm:erc4337", "network": "eip155:84532", "planId": "plan-1"},
    })


def _reply(success=True):
    return SimpleNamespace(success=success, payer="0xpayer", credits_redeemed="1",
                           remaining_balance="9", transaction="0xtx",
                           error_reason=None if success else "Cannot order plan")


def _http_error(status, code):
    """The shape `x402_error_from_response` raises: a PaymentsError whose
    `.code` is the body's BCK code, chained from the requests.HTTPError."""
    response = requests.Response()
    response.status_code = status
    err = PaymentsError(f"Permission settlement failed (HTTP {status})", code)
    err.__cause__ = requests.HTTPError(response=response)
    return err


class _Facilitator:
    def __init__(self, *outcomes, delay=0.0):
        self._outcomes = list(outcomes)
        self.delay = delay
        self.calls = 0

    def settle_permissions(self, payment_required, access_token, max_amount=None,
                           agent_request_id=None):
        self.calls += 1
        if self.delay:
            import time
            time.sleep(self.delay)
        out = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(out, BaseException):
            raise out
        return out


def _service(facilitator):
    svc = nps.NeverminedPaymentService()
    client = SimpleNamespace(facilitator=facilitator, plans=SimpleNamespace())
    svc._get_payments_client = lambda *a, **k: client
    return svc


async def _settle(svc, *, token=None, redrive=False):
    return await svc.settle_payment(
        nvm_api_key="k", nvm_environment="sandbox", config=_config(),
        access_token=token or _token(), redrive=redrive,
    )


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(nps, "_FACILITATOR_GATES", type(nps._FACILITATOR_GATES)())
    monkeypatch.setattr(nps, "_PLAN_LOOKUP_GATES", type(nps._PLAN_LOOKUP_GATES)())
    monkeypatch.setattr(nps, "_PLAN_LOOKUP_INFLIGHT", type(nps._PLAN_LOOKUP_INFLIGHT)())
    nps.clear_plan_scheme_cache()
    yield
    nps.clear_plan_scheme_cache()


@pytest.fixture
def no_backoff(monkeypatch):
    """Skip the busy-gate backoff. Patched on the module's view of asyncio only
    for the tests that hit it: a global patch would stop `sleep(0)` yielding."""
    real = asyncio.sleep

    async def _sleep(seconds, *a, **k):
        return await real(0)
    monkeypatch.setattr(asyncio, "sleep", _sleep)


# ---------------------------------------------------------------------------
# settle_payment: classification, and no retry once the request may have landed
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestSettleOutcome:

    async def test_success_is_settled(self):
        r = await _settle(_service(_Facilitator(_reply(True))))
        assert r.success is True
        assert r.outcome == so.SETTLED

    async def test_a_settle_stage_refusal_is_failed(self):
        fac = _Facilitator(_reply(False))
        r = await _settle(_service(fac))
        assert r.success is False
        assert r.outcome == so.FAILED
        assert fac.calls == 1

    async def test_a_local_timeout_is_unknown_and_never_retried(self, monkeypatch):
        """The double-charge defect: the request keeps running in its thread."""
        monkeypatch.setattr(nps, "SETTLE_TIMEOUT_SECONDS", 0.05)
        fac = _Facilitator(_reply(True), delay=0.3)
        r = await _settle(_service(fac))
        assert r.outcome == so.UNKNOWN
        assert fac.calls == 1

    async def test_a_network_error_is_unknown_and_never_retried(self):
        fac = _Facilitator(PaymentsError("Network error during permission settlement",
                                         "network_error"))
        r = await _settle(_service(fac))
        assert r.outcome == so.UNKNOWN
        assert fac.calls == 1

    async def test_an_http_5xx_with_a_bck_envelope_is_unknown(self):
        fac = _Facilitator(_http_error(503, "BCK.PROTOCOL.0500"))
        r = await _settle(_service(fac))
        assert r.outcome == so.UNKNOWN
        assert fac.calls == 1

    async def test_an_http_4xx_validation_refusal_is_not_charged(self):
        fac = _Facilitator(_http_error(402, "BCK.X402.0013"))
        r = await _settle(_service(fac))
        assert r.outcome == so.NOT_CHARGED
        assert fac.calls == 1

    async def test_an_unrecognised_4xx_is_unknown(self):
        """Only a refusal sandbox showed leaves the token unspent is `not_charged`;
        any other 4xx may be a settle-stage refusal that charged."""
        fac = _Facilitator(_http_error(400, "BCK.X402.9999"))
        r = await _settle(_service(fac))
        assert r.outcome == so.UNKNOWN

    async def test_0059_on_a_fresh_claim_is_token_spent(self):
        fac = _Facilitator(_http_error(409, so.TOKEN_ALREADY_USED_CODE))
        r = await _settle(_service(fac), token=_token(single_use=True))
        assert r.outcome == so.TOKEN_SPENT
        assert fac.calls == 1

    async def test_0059_on_a_redrive_is_unknown(self):
        """The earlier settle either landed or failed after consuming the nonce."""
        fac = _Facilitator(_http_error(409, so.TOKEN_ALREADY_USED_CODE))
        r = await _settle(_service(fac), token=_token(single_use=True), redrive=True)
        assert r.outcome == so.UNKNOWN
        assert fac.calls == 1

    async def test_a_busy_gate_is_retried_because_nothing_was_sent(self, monkeypatch, no_backoff):
        attempts = []

        @contextlib.asynccontextmanager
        async def _slot():
            attempts.append(1)
            if len(attempts) == 1:
                raise nps.FacilitatorBusy()
            yield

        monkeypatch.setattr(nps, "facilitator_slot", _slot)
        fac = _Facilitator(_reply(True))
        r = await _settle(_service(fac))
        assert r.outcome == so.SETTLED
        assert len(attempts) == 2 and fac.calls == 1

    async def test_a_busy_gate_to_the_end_is_not_charged(self, monkeypatch, no_backoff):
        @contextlib.asynccontextmanager
        async def _slot():
            raise nps.FacilitatorBusy()
            yield  # pragma: no cover

        monkeypatch.setattr(nps, "facilitator_slot", _slot)
        fac = _Facilitator(_reply(True))
        r = await _settle(_service(fac))
        assert r.outcome == so.NOT_CHARGED
        assert fac.calls == 0


# ---------------------------------------------------------------------------
# The pure rules
# ---------------------------------------------------------------------------

class TestRules:

    def test_single_use_is_read_from_the_token(self):
        assert so.is_single_use_token(_token(single_use=True)) is True
        assert so.is_single_use_token(_token(single_use=False)) is False
        assert so.is_single_use_token("not-a-token") is False
        assert so.is_single_use_token(None) is False

    @pytest.mark.parametrize("outcome,single_use,allowed", [
        (None, False, True),            # snapshot written before #1408: today's behaviour
        (None, True, True),
        (so.NOT_CHARGED, False, True),
        (so.NOT_CHARGED, True, True),
        (so.FAILED, False, True),       # v2: a refused settle burned nothing
        (so.FAILED, True, False),       # v3: the refusal consumed the nonce
        (so.UNKNOWN, False, False),
        (so.UNKNOWN, True, False),
        (so.TOKEN_SPENT, True, False),
        (so.SETTLED, False, False),
    ])
    def test_redrive_allowed(self, outcome, single_use, allowed):
        assert so.redrive_allowed(outcome, _token(single_use=single_use)) is allowed

    def test_outcome_of_a_result_without_the_field_derives_from_success(self):
        assert so.outcome_of(SimpleNamespace(success=True)) == so.SETTLED
        assert so.outcome_of(SimpleNamespace(success=False)) == so.FAILED
        assert so.outcome_of(None) == so.NOT_CHARGED
        assert so.outcome_of(SimpleNamespace(success=False, outcome=so.UNKNOWN)) == so.UNKNOWN


# ---------------------------------------------------------------------------
# settle_payment_once: which outcomes keep the claim, and the operator alert
# ---------------------------------------------------------------------------

class _FakeGuards:
    """`idempotency_service` surface `settle_payment_once` uses: a clean exit
    completes the claim (replayable), an exception releases it, a held claim
    raises EffectInProgressError."""

    class EffectInProgressError(Exception):
        pass

    def __init__(self):
        self.completed = {}
        self.held = set()
        self.entered = []

    def effect_guard(self, effect_type, identifying_args, *, payment_request_id=None,
                     execution_id=None, **_kw):
        guards = self

        @contextlib.asynccontextmanager
        async def _cm():
            key = (effect_type, payment_request_id)
            guards.entered.append(key)
            state = SimpleNamespace(replay=False, snapshot=None, dedup_enabled=True)
            if key in guards.completed:
                state.replay, state.snapshot = True, guards.completed[key]
                yield state
                return
            if key in guards.held:
                raise guards.EffectInProgressError()
            guards.held.add(key)
            try:
                yield state
            except BaseException:
                guards.held.discard(key)
                raise
            guards.held.discard(key)
            guards.completed[key] = state.snapshot
        return _cm()


@pytest.fixture
def guards(monkeypatch):
    g = _FakeGuards()
    monkeypatch.setattr(nps, "idempotency_service", g)
    return g


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(nps, "_report_settle_unknown",
                        lambda config, execution_id: seen.append((config.agent_name, execution_id)))
    return seen


def _once_kwargs(**over):
    kw = dict(config=_config(), nvm_api_key="k", nvm_environment="sandbox",
              access_token=_token(), agent_request_id="areq-1", execution_id="exec-1")
    kw.update(over)
    return kw


def _scripted(*results):
    calls = []

    async def _fake(**kwargs):
        calls.append(kwargs)
        return results[min(len(calls), len(results)) - 1]
    return _fake, calls


@pytest.mark.asyncio
class TestSettleOnce:

    async def test_unknown_completes_the_claim_and_raises_the_alert(self, guards, alerts):
        svc = nps.NeverminedPaymentService()
        svc.settle_payment, calls = _scripted(
            nps.NeverminedPaymentResult(success=False, outcome=so.UNKNOWN, error="timed out"))
        r1 = await svc.settle_payment_once(**_once_kwargs())
        r2 = await svc.settle_payment_once(**_once_kwargs(execution_id="exec-2"))
        assert r1.outcome == r2.outcome == so.UNKNOWN
        assert len(calls) == 1                       # the claim held: no second settle
        assert alerts == [("agent-a", "exec-1")]

    async def test_not_charged_releases_the_claim(self, guards, alerts):
        svc = nps.NeverminedPaymentService()
        svc.settle_payment, calls = _scripted(
            nps.NeverminedPaymentResult(success=False, outcome=so.NOT_CHARGED),
            nps.NeverminedPaymentResult(success=True, outcome=so.SETTLED, tx_hash="0x1"))
        assert (await svc.settle_payment_once(**_once_kwargs())).outcome == so.NOT_CHARGED
        assert (await svc.settle_payment_once(**_once_kwargs())).outcome == so.SETTLED
        assert len(calls) == 2 and alerts == []

    async def test_a_v3_settle_stage_failure_keeps_the_claim(self, guards, alerts):
        svc = nps.NeverminedPaymentService()
        svc.settle_payment, calls = _scripted(
            nps.NeverminedPaymentResult(success=False, outcome=so.FAILED))
        token = _token(single_use=True)
        await svc.settle_payment_once(**_once_kwargs(access_token=token))
        r = await svc.settle_payment_once(**_once_kwargs(access_token=token))
        assert r.outcome == so.FAILED and len(calls) == 1 and alerts == []

    async def test_a_v2_settle_stage_failure_releases_the_claim(self, guards, alerts):
        svc = nps.NeverminedPaymentService()
        svc.settle_payment, calls = _scripted(
            nps.NeverminedPaymentResult(success=False, outcome=so.FAILED))
        await svc.settle_payment_once(**_once_kwargs())
        await svc.settle_payment_once(**_once_kwargs())
        assert len(calls) == 2

    async def test_the_redrive_flag_reaches_settle_payment(self, guards, alerts):
        svc = nps.NeverminedPaymentService()
        svc.settle_payment, calls = _scripted(
            nps.NeverminedPaymentResult(success=True, outcome=so.SETTLED))
        await svc.settle_payment_once(**_once_kwargs(redrive_key="trigger-key"))
        assert calls[0]["redrive"] is True

    async def test_two_concurrent_redrives_of_one_turn_settle_once(self, guards, alerts):
        """Each replay re-verifies and gets a fresh agent_request_id, so only a
        guard on the trigger key stops a v2 token settling twice."""
        svc = nps.NeverminedPaymentService()
        gate = asyncio.Event()
        calls = []

        async def _slow(**kwargs):
            calls.append(kwargs)
            await gate.wait()
            return nps.NeverminedPaymentResult(success=True, outcome=so.SETTLED, tx_hash="0x1")

        svc.settle_payment = _slow
        first = asyncio.ensure_future(svc.settle_payment_once(
            **_once_kwargs(agent_request_id="areq-1", redrive_key="trigger-key")))
        await asyncio.sleep(0)
        second = await svc.settle_payment_once(
            **_once_kwargs(agent_request_id="areq-2", redrive_key="trigger-key"))
        gate.set()
        r1 = await first
        assert r1.outcome == so.SETTLED
        assert second.success is False and second.error == "settlement already in progress"
        assert len(calls) == 1

    async def test_a_settled_snapshot_replays_with_its_outcome(self, guards, alerts):
        svc = nps.NeverminedPaymentService()
        svc.settle_payment, calls = _scripted(
            nps.NeverminedPaymentResult(success=True, outcome=so.SETTLED, tx_hash="0xabc"))
        await svc.settle_payment_once(**_once_kwargs())
        r = await svc.settle_payment_once(**_once_kwargs())
        assert r.success and r.outcome == so.SETTLED and r.tx_hash == "0xabc"
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# The operator alert: one pending row per agent, a reserved prefix
# ---------------------------------------------------------------------------

def test_settle_unknown_is_a_person_kind_under_a_reserved_prefix():
    from services import operator_queue_service as oqs
    from services import platform_alerts as pa
    kind = pa.KINDS["settle_unknown"]
    assert kind.clears == pa.CLEARS_PERSON and kind.lifetime is None
    assert any(kind.prefix.startswith(p) for p in oqs._RESERVED_ID_PREFIXES)
    # A person ending the row must not silence the next unknown settle: each
    # one names a new execution, which breaks the snooze.
    assert kind.material_keys == ("execution_id",)
