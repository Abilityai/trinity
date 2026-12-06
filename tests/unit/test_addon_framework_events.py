"""ADDON-002 phase 2 — event subscriptions: signed, bounded, retried, never blocking.

Requirement: docs/memory/requirements/infrastructure.md §8.15 (6). Feature
flow: docs/memory/feature-flows/addon-framework.md §d.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest

pytestmark = pytest.mark.unit

TOKEN = "guard-secret-token"


def _v2(**over):
    m = {
        "manifest_version": 2,
        "id": "guard",
        "name": "Guard",
        "version": "0.3.0",
        "base_url": "http://guard-panel:8790",
        "token_file": "guard.token",
        "events": {"path": "/events", "types": ["audit.recorded", "agent.started", "execution.finished"]},
    }
    m.update(over)
    return m


@pytest.fixture
def env(tmp_path, monkeypatch):
    from services import addon_events, addon_registry_state as st, addon_service as svc
    d = tmp_path / "addons.d"
    d.mkdir()
    monkeypatch.setenv("TRINITY_ADDONS_DIR", str(d))
    (d / "guard.token").write_text(TOKEN)
    (d / "guard.json").write_text(json.dumps(_v2()))
    store = {"raw": None}
    monkeypatch.setattr(st, "_read_grants_raw", lambda: store["raw"])
    monkeypatch.setattr(st, "_write_grants_raw", lambda v: store.__setitem__("raw", v))
    monkeypatch.setattr(st, "running_version", lambda: "1.0.5")
    st.invalidate_cache()

    class Fake:
        def __init__(self):
            self.requests = []
            self.statuses = []  # popped per request; default 200

        def handler(self, request):
            self.requests.append(request)
            status = self.statuses.pop(0) if self.statuses else 200
            if status == "timeout":
                raise httpx.ReadTimeout("slow")
            return httpx.Response(status, json={"ok": status < 400})

    fake = Fake()
    monkeypatch.setattr(svc, "_transport", lambda: httpx.MockTransport(fake.handler))

    async def resolve(host):
        return ["172.30.9.7"]
    monkeypatch.setattr(svc, "_resolve", resolve)
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(addon_events, "_sleep", no_sleep)
    addon_events.reset()
    fake.sleeps = sleeps
    fake.dir = d
    fake.enable = lambda: st.set_state(svc.load_registry().addons["guard"], enabled=True, actor="alice")
    yield fake
    addon_events.reset()
    st.invalidate_cache()


async def _drain():
    from services import addon_events
    await addon_events.drain(timeout=5)


@pytest.mark.asyncio
class TestPublish:
    async def test_nothing_is_sent_to_an_addon_that_is_not_enabled(self, env):
        from services import addon_events
        assert addon_events.publish("audit.recorded", {"x": 1}) == 0
        await _drain()
        assert env.requests == []

    async def test_an_enabled_subscriber_gets_a_signed_event(self, env):
        from services import addon_events
        env.enable()
        assert addon_events.publish("agent.started", {"agent_name": "a1"}) == 1
        await _drain()
        req = env.requests[0]
        assert req.method == "POST" and req.url.path == "/events"
        body = req.content
        envelope = json.loads(body)
        assert envelope["version"] == 1 and envelope["type"] == "agent.started"
        assert envelope["data"] == {"agent_name": "a1"}
        assert req.headers["x-trinity-event"] == "agent.started"
        assert req.headers["x-trinity-delivery"] == envelope["id"]
        ts = req.headers["x-trinity-timestamp"]
        key = hmac.new(TOKEN.encode(), b"trinity-addon-events-v1", hashlib.sha256).hexdigest()
        want = "v1=" + hmac.new(key.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        assert req.headers["x-trinity-signature"] == want
        assert addon_events.stats("guard")["delivered"] == 1

    async def test_an_unsubscribed_type_is_not_sent(self, env):
        from services import addon_events
        env.dir.joinpath("guard.json").write_text(json.dumps(_v2(events={"path": "/events", "types": ["agent.started"]})))
        env.enable()
        assert addon_events.publish("audit.recorded", {}) == 0

    async def test_publish_never_raises_and_works_without_a_loop(self, env, monkeypatch):
        from services import addon_events, addon_registry_state as st
        env.enable()

        def boom():
            raise RuntimeError("registry exploded")
        monkeypatch.setattr(st, "enabled_addons", boom)
        assert addon_events.publish("audit.recorded", {}) == 0

    async def test_order_is_kept_per_addon(self, env):
        from services import addon_events
        env.enable()
        for i in range(5):
            addon_events.publish("agent.started", {"i": i})
        await _drain()
        assert [json.loads(r.content)["data"]["i"] for r in env.requests] == [0, 1, 2, 3, 4]


@pytest.mark.asyncio
class TestDelivery:
    async def test_a_5xx_is_retried_with_backoff_then_delivered(self, env):
        from services import addon_events
        env.enable()
        env.statuses = [503, "timeout", 200]
        addon_events.publish("agent.started", {})
        await _drain()
        assert len(env.requests) == 3
        assert env.sleeps == list(addon_events.RETRY_DELAYS[:2])
        s = addon_events.stats("guard")
        assert s["delivered"] == 1 and s["failed"] == 0

    async def test_after_the_last_retry_the_event_is_dropped_and_counted(self, env):
        from services import addon_events
        env.enable()
        env.statuses = [500] * 10
        addon_events.publish("agent.started", {})
        await _drain()
        assert len(env.requests) == 1 + len(addon_events.RETRY_DELAYS)
        s = addon_events.stats("guard")
        assert s["failed"] == 1 and s["delivered"] == 0 and s["last_error"]

    async def test_a_4xx_is_not_retried_but_429_is(self, env):
        from services import addon_events
        env.enable()
        env.statuses = [400]
        addon_events.publish("agent.started", {})
        await _drain()
        assert len(env.requests) == 1
        env.requests.clear()
        env.statuses = [429, 200]
        addon_events.publish("agent.started", {})
        await _drain()
        assert len(env.requests) == 2

    async def test_the_queue_is_bounded_and_drops_the_oldest(self, env, monkeypatch):
        from services import addon_events
        env.enable()
        monkeypatch.setattr(addon_events, "QUEUE_MAX", 3)
        # No running worker yet: publish synchronously fills the queue first.
        monkeypatch.setattr(addon_events, "_ensure_worker", lambda addon_id: None)
        for i in range(5):
            addon_events.publish("agent.started", {"i": i})
        assert addon_events.stats("guard")["dropped"] == 2
        assert [e["data"]["i"] for e in addon_events._queues["guard"]] == [2, 3, 4]


class TestManifestRule:
    def test_events_need_a_token_file_to_sign_with(self, tmp_path, monkeypatch):
        from services import addon_service
        d = tmp_path / "a"
        d.mkdir()
        monkeypatch.setenv("TRINITY_ADDONS_DIR", str(d))
        m = _v2()
        m.pop("token_file")
        (d / "guard.json").write_text(json.dumps(m))
        reg = addon_service.load_registry()
        assert reg.addons == {} and "token_file" in reg.errors[0].error


@pytest.mark.asyncio
class TestProducers:
    async def test_audit_rows_are_published_without_email_or_ip(self, env, monkeypatch):
        from services import addon_events
        from services import platform_audit_service as pas
        published = []
        monkeypatch.setattr(addon_events, "publish", lambda t, d: published.append((t, d)) or 1)
        monkeypatch.setattr(pas.db, "create_audit_entry", lambda entry: None)
        monkeypatch.setattr(pas.db, "create_audit_entry_chained", lambda entry, h: None)
        monkeypatch.setattr(type(pas.platform_audit_service), "hash_chain_enabled", property(lambda self: False))
        await pas.platform_audit_service.log(
            pas.AuditEventType.AGENT_LIFECYCLE, "stop", "api",
            actor_email="person@example.com", actor_ip="10.1.2.3",
            target_type="agent", target_id="a1", details={"reason": "manual"})
        assert len(published) == 1
        t, d = published[0]
        assert t == "audit.recorded"
        assert d["event_action"] == "stop" and d["target_id"] == "a1" and d["details"] == {"reason": "manual"}
        text = json.dumps(d)
        assert "person@example.com" not in text and "10.1.2.3" not in text

    async def test_a_failed_audit_write_publishes_nothing(self, env, monkeypatch):
        from services import addon_events
        from services import platform_audit_service as pas
        published = []
        monkeypatch.setattr(addon_events, "publish", lambda t, d: published.append(t) or 1)

        def boom(entry):
            raise RuntimeError("db down")
        monkeypatch.setattr(pas.db, "create_audit_entry", boom)
        monkeypatch.setattr(type(pas.platform_audit_service), "hash_chain_enabled", property(lambda self: False))
        await pas.platform_audit_service.log(pas.AuditEventType.SYSTEM, "x", "api")
        assert published == []

    async def test_execution_finished_reads_the_row_only_when_someone_listens(self, env, monkeypatch):
        from services import addon_events
        from types import SimpleNamespace
        reads = []

        def get_execution(eid):
            reads.append(eid)
            return SimpleNamespace(id=eid, agent_name="a1", status="success", triggered_by="schedule", duration_ms=1200)
        monkeypatch.setattr(addon_events, "_get_execution", get_execution)
        await addon_events.publish_execution_finished("e1")
        assert reads == []                       # not enabled: no subscriber, no DB read
        env.enable()
        await addon_events.publish_execution_finished("e1")
        await _drain()
        assert reads == ["e1"]
        data = json.loads(env.requests[0].content)["data"]
        assert data == {"execution_id": "e1", "agent_name": "a1", "status": "success",
                        "triggered_by": "schedule", "duration_ms": 1200}

    async def test_the_catalogue_says_these_three_are_wired(self):
        from services import addon_catalogue
        assert [t for t, w in addon_catalogue.EVENT_TYPES.items() if w] == [
            "audit.recorded", "agent.started", "execution.finished"]
