"""GCHAT-001 — the Pub/Sub pull transport: lease, handoff, ack (no network).

Covers `adapters/transports/google_chat_pubsub.py`:

- a message is acked only AFTER it was claimed in the idempotency store and
  handed to the router; a failure before the handoff leaves it un-acked so
  Pub/Sub redelivers it;
- poison data, filtered events and refusals are acked (redelivery would not
  change the answer) and refusals are audited with the sender's email;
- the same Chat message name is processed once, however often it arrives —
  against the real durable idempotency store as well as a stand-in;
- across workers only the per-binding Redis lease holder pulls; with Redis down
  every worker pulls (fail-open) and the claim still holds each message to one
  turn.
"""

import asyncio
import base64
import json
import secrets
from pathlib import Path
from types import SimpleNamespace

import fakeredis
import pytest

from adapters.google_chat_adapter import GoogleChatAdapter
from adapters.transports import google_chat_pubsub as gcp
from db_harness import db_backend  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "google_chat"
AGENT = "ops-agent"
SUB = "projects/example-project/subscriptions/chat-events"


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _received(payload, message_id="1", data=None):
    if data is None:
        data = base64.b64encode(json.dumps(payload).encode()).decode()
    return {"ackId": f"ack-{message_id}", "message": {"data": data, "messageId": message_id}}


BINDING = {
    "agent_name": AGENT,
    "allowed_spaces": ["spaces/AAAAalerts"],
    "allowed_emails": [],
    "allow_direct_messages": True,
    "enabled": True,
}


class Recorder:
    """Stand-ins for the transport's collaborators, recording call order."""

    def __init__(self, batches=None, claim_raises=False):
        self.order = []
        self.batches = list(batches or [])
        self.acked = []
        self.pulls = 0
        self.audits = []
        self.claimed = {}
        self.claim_raises = claim_raises
        self.completed = []
        self.handled = []

    async def token(self, agent_name):
        return "ya29.token"

    def credentials(self, agent_name):
        return {"subscription": SUB, "project_id": "example-project", "service_account_key": "{}"}

    async def pull(self, token, subscription, max_messages=10, client=None):
        assert subscription == SUB
        self.pulls += 1
        return self.batches.pop(0) if self.batches else []

    async def ack(self, token, subscription, ack_ids, client=None):
        self.order.append(("ack", tuple(ack_ids)))
        self.acked.extend(ack_ids)

    def claim(self, agent_name, message_name):
        if self.claim_raises:
            raise RuntimeError("store down")
        self.order.append(("claim", message_name))
        if message_name in self.claimed:
            return SimpleNamespace(replay=True, enabled=True)
        d = SimpleNamespace(replay=False, enabled=True, key=message_name)
        self.claimed[message_name] = d
        return d

    def complete(self, decision):
        self.completed.append(decision.key)

    async def audit(self, **kw):
        self.audits.append(kw)


class FakeRouter:
    def __init__(self, rec):
        self.rec = rec

    async def handle_message(self, adapter, message):
        self.rec.handled.append(message.metadata["message_name"])


def _transport(rec, redis_client=None, worker_id="w1", **over):
    kw = dict(
        bindings_fn=lambda: [BINDING],
        credentials_fn=rec.credentials,
        token_fn=rec.token,
        pull_fn=rec.pull,
        ack_fn=rec.ack,
        claim_fn=rec.claim,
        complete_fn=rec.complete,
        audit_fn=rec.audit,
        event_fn=lambda agent: None,
        error_fn=lambda agent, err: None,
        redis_fn=lambda: redis_client,
        worker_id=worker_id,
    )
    kw.update(over)

    class _Router(FakeRouter):
        async def handle_message(self, adapter, message):
            rec.order.append(("handoff", message.metadata["message_name"]))
            await super().handle_message(adapter, message)

    return gcp.GoogleChatPubSubTransport(GoogleChatAdapter(), _Router(rec), **kw)


class TestAckAfterHandoff:
    async def test_claim_then_handoff_then_ack(self):
        rec = Recorder([[_received(_fixture("message_mention.json"), "1")]])
        t = _transport(rec)
        stats = await t.run_once(BINDING)
        await t.drain()
        name = "spaces/AAAAalerts/messages/msg-0001.msg-0001"
        assert stats == {"pulled": 1, "acked": 1, "dispatched": 1}
        assert rec.handled == [name]
        kinds = [k for k, _ in rec.order]
        assert kinds.index("claim") < kinds.index("ack")
        assert kinds.index("handoff") < kinds.index("ack")  # the task was running before the ack
        assert rec.acked == ["ack-1"]
        assert rec.completed == [name]

    async def test_a_failure_before_handoff_is_not_acked(self):
        rec = Recorder([[_received(_fixture("message_mention.json"), "1")]], claim_raises=True)
        t = _transport(rec)
        stats = await t.run_once(BINDING)
        await t.drain()
        assert rec.acked == [] and rec.handled == []
        assert stats["acked"] == 0

    async def test_evaluate_failure_is_not_acked(self, monkeypatch):
        rec = Recorder([[_received(_fixture("message_mention.json"), "1")]])
        t = _transport(rec)

        def boom(raw):
            raise RuntimeError("db down")

        monkeypatch.setattr(t.adapter, "evaluate", boom)
        await t.run_once(BINDING)
        assert rec.acked == []

    async def test_poison_is_acked_and_dropped(self):
        rec = Recorder([[_received(None, "9", data="%%%")]])
        t = _transport(rec)
        await t.run_once(BINDING)
        await t.drain()
        assert rec.acked == ["ack-9"] and rec.handled == []

    async def test_bot_message_is_acked_without_a_turn(self):
        rec = Recorder([[_received(_fixture("message_from_bot.json"), "2")]])
        t = _transport(rec)
        await t.run_once(BINDING)
        await t.drain()
        assert rec.acked == ["ack-2"] and rec.handled == [] and rec.audits == []

    async def test_refusal_is_acked_and_audited_with_the_sender_email(self):
        rec = Recorder([[_received(_fixture("message_mention.json"), "3")]])
        t = _transport(rec)
        await t.run_once(dict(BINDING, allowed_spaces=["spaces/OTHER"]))
        await t.drain()
        assert rec.acked == ["ack-3"] and rec.handled == []
        [a] = rec.audits
        assert a["event_action"] == "google_chat_inbound_refused"
        assert a["actor_email"] == "dana@example.com"
        assert a["details"]["verdict"] == "space_not_allowed"
        assert a["details"]["space"] == "spaces/AAAAalerts"

    async def test_accepted_inbound_is_audited_with_the_sender_email(self):
        rec = Recorder([[_received(_fixture("message_mention.json"), "1")]])
        t = _transport(rec)
        await t.run_once(BINDING)
        await t.drain()
        [a] = rec.audits
        assert a["event_action"] == "google_chat_inbound_accepted"
        assert a["actor_email"] == "dana@example.com"
        assert a["target_id"] == AGENT

    @pytest.mark.parametrize("name", ["added_to_space.json", "removed_from_space.json"])
    async def test_membership_events_are_acked_and_audited(self, name):
        rec = Recorder([[_received(_fixture(name), "4")]])
        t = _transport(rec)
        await t.run_once(BINDING)
        await t.drain()
        assert rec.acked == ["ack-4"] and rec.handled == []
        assert rec.audits[0]["event_action"] in ("google_chat_added_to_space", "google_chat_removed_from_space")


class TestIdempotency:
    async def test_the_same_message_name_is_processed_once(self):
        ev = _fixture("message_mention.json")
        rec = Recorder([[_received(ev, "1")], [_received(ev, "2")]])  # redelivered under a new ackId
        t = _transport(rec)
        await t.run_once(BINDING)
        await t.run_once(BINDING)
        await t.drain()
        assert rec.handled == ["spaces/AAAAalerts/messages/msg-0001.msg-0001"]
        assert rec.acked == ["ack-1", "ack-2"]

    async def test_real_idempotency_store_dedups(self, db_backend, monkeypatch):
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
        ev = _fixture("message_mention.json")
        rec = Recorder([[_received(ev, "1")], [_received(ev, "2")]])
        t = _transport(rec, claim_fn=gcp.claim_message, complete_fn=gcp.complete_message)
        await t.run_once(BINDING)
        await t.drain()
        await t.run_once(BINDING)
        await t.drain()
        assert rec.handled == ["spaces/AAAAalerts/messages/msg-0001.msg-0001"]
        assert rec.acked == ["ack-1", "ack-2"]


class TestLeaderLease:
    async def test_only_the_lease_holder_pulls(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        rec = Recorder([[_received(_fixture("message_mention.json"), "1")]])
        a = _transport(rec, redis_client=r, worker_id="worker-a")
        b = _transport(rec, redis_client=r, worker_id="worker-b")
        got_a, got_b = await asyncio.gather(a.run_once(BINDING), b.run_once(BINDING))
        await a.drain()
        await b.drain()
        assert sorted([got_a is None, got_b is None]) == [False, True]
        assert rec.pulls == 1
        assert rec.handled == ["spaces/AAAAalerts/messages/msg-0001.msg-0001"]
        assert r.get(gcp.lease_key(AGENT)) in ("worker-a", "worker-b")

    async def test_the_holder_keeps_and_refreshes_its_lease(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        rec = Recorder()
        a = _transport(rec, redis_client=r, worker_id="worker-a")
        b = _transport(rec, redis_client=r, worker_id="worker-b")
        assert a.try_acquire_lease(AGENT)
        assert not b.try_acquire_lease(AGENT)
        assert a.try_acquire_lease(AGENT)  # own lease → refresh
        assert r.ttl(gcp.lease_key(AGENT)) > 0

    async def test_release_hands_over(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        rec = Recorder()
        a = _transport(rec, redis_client=r, worker_id="worker-a")
        b = _transport(rec, redis_client=r, worker_id="worker-b")
        assert a.try_acquire_lease(AGENT)
        b.release_lease(AGENT)  # not its lease: a no-op
        assert not b.try_acquire_lease(AGENT)
        a.release_lease(AGENT)
        assert b.try_acquire_lease(AGENT)

    async def test_leases_are_per_binding(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        rec = Recorder()
        a = _transport(rec, redis_client=r, worker_id="worker-a")
        b = _transport(rec, redis_client=r, worker_id="worker-b")
        assert a.try_acquire_lease("agent-one")
        assert b.try_acquire_lease("agent-two")

    async def test_redis_down_fails_open_and_the_claim_still_dedups(self):
        ev = _fixture("message_mention.json")
        rec = Recorder([[_received(ev, "1")], [_received(ev, "2")]])
        a = _transport(rec, redis_client=None, worker_id="worker-a")
        b = _transport(rec, redis_client=None, worker_id="worker-b")
        assert a.try_acquire_lease(AGENT) and b.try_acquire_lease(AGENT)
        await asyncio.gather(a.run_once(BINDING), b.run_once(BINDING))
        await a.drain()
        await b.drain()
        assert rec.pulls == 2
        assert rec.handled == ["spaces/AAAAalerts/messages/msg-0001.msg-0001"]


class TestSupervisor:
    async def test_reconcile_starts_and_stops_binding_loops(self):
        rec = Recorder()
        current = [dict(BINDING)]
        t = _transport(rec, bindings_fn=lambda: list(current))
        t._running = True
        started = []

        async def fake_loop(agent_name):
            started.append(agent_name)
            await asyncio.sleep(3600)

        t._binding_loop = fake_loop
        await t.reconcile()
        await asyncio.sleep(0)
        assert set(t._loops) == {AGENT} and started == [AGENT]
        current.clear()
        await t.reconcile()
        assert t._loops == {}
        await t.stop()
