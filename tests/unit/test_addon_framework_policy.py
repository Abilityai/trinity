"""ADDON-002 phase 3 — policy hooks: named sites, timeouts, failure modes, audit.

Requirement: docs/memory/requirements/infrastructure.md §8.15 (7). Feature
flow: docs/memory/feature-flows/addon-framework.md §e.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.unit


def _v2(hooks, addon_id="guard", host="guard-panel"):
    return {
        "manifest_version": 2,
        "id": addon_id,
        "name": addon_id.title(),
        "version": "0.3.0",
        "base_url": f"http://{host}:8790",
        "token_file": "guard.token",
        "policy_hooks": hooks,
    }


START = {"site": "agent.start", "path": "/hooks/agent-start", "timeout_ms": 500}
OUT = {"site": "channel.outbound", "path": "/hooks/outbound", "timeout_ms": 500, "failure_mode": "fail_open"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from services import addon_policy, addon_registry_state as st, addon_service as svc
    d = tmp_path / "addons.d"
    d.mkdir()
    monkeypatch.setenv("TRINITY_ADDONS_DIR", str(d))
    (d / "guard.token").write_text("tok")
    store = {"raw": None}
    monkeypatch.setattr(st, "_read_grants_raw", lambda: store["raw"])
    monkeypatch.setattr(st, "_write_grants_raw", lambda v: store.__setitem__("raw", v))
    monkeypatch.setattr(st, "running_version", lambda: "1.0.5")
    st.invalidate_cache()

    class Fake:
        def __init__(self):
            self.requests = []
            self.answers = {}  # (host, path) -> (status, body) | "timeout"

        def handler(self, request):
            self.requests.append(request)
            ans = self.answers.get((request.headers["host"].split(":")[0], request.url.path))
            if ans is None:
                return httpx.Response(404, json={"error": "nope"})
            if ans == "timeout":
                raise httpx.ReadTimeout("slow")
            return httpx.Response(ans[0], json=ans[1])

    fake = Fake()
    monkeypatch.setattr(svc, "_transport", lambda: httpx.MockTransport(fake.handler))

    async def resolve(host):
        return ["172.30.9.7"]
    monkeypatch.setattr(svc, "_resolve", resolve)
    audit = AsyncMock()
    monkeypatch.setattr(addon_policy.platform_audit_service, "log", audit)
    fake.audit = audit
    fake.dir = d

    def install(manifest, enable=True, modes=None):
        (d / f"{manifest['id']}.json").write_text(json.dumps(manifest))
        st.invalidate_cache()
        if enable:
            st.set_state(svc.load_registry().addons[manifest["id"]], enabled=True, actor="alice",
                         hook_failure_modes=modes)
    fake.install = install
    yield fake
    st.invalidate_cache()


@pytest.mark.asyncio
class TestEvaluate:
    async def test_no_subscriber_is_allow_without_io(self, env):
        from services import addon_policy
        d = await addon_policy.evaluate("agent.start", {"agent_name": "a1"})
        assert d.outcome == "allow" and env.requests == []

    async def test_a_site_that_is_not_wired_says_so(self, env):
        from services import addon_policy
        env.install(_v2([{"site": "credentials.inject", "path": "/h"}]))
        d = await addon_policy.evaluate("credentials.inject", {"agent_name": "a1"})
        assert d.outcome == "no_hook_site" and env.requests == []
        d = await addon_policy.evaluate("kernel.boot", {})
        assert d.outcome == "no_hook_site"

    async def test_a_pending_addon_is_not_asked(self, env):
        from services import addon_policy
        env.install(_v2([START]), enable=False)
        env.answers[("guard-panel", "/hooks/agent-start")] = (200, {"decision": "deny", "reason": "no"})
        assert (await addon_policy.evaluate("agent.start", {"agent_name": "a1"})).outcome == "allow"
        assert env.requests == []

    async def test_allow_is_sent_the_subject_and_audited_on_agent_start(self, env):
        from services import addon_policy
        env.install(_v2([START]))
        env.answers[("guard-panel", "/hooks/agent-start")] = (200, {"decision": "allow"})
        d = await addon_policy.evaluate("agent.start", {"agent_name": "a1", "image": "img:1"})
        assert d.outcome == "allow"
        body = json.loads(env.requests[0].content)
        assert body["version"] == 1 and body["site"] == "agent.start"
        assert body["subject"] == {"agent_name": "a1", "image": "img:1"} and body["request_id"]
        kw = env.audit.await_args.kwargs
        assert kw["event_action"] == "addon_policy_decision" and kw["details"]["decision"] == "allow"
        assert kw["actor_external_id"] == "addon:guard"

    async def test_deny_wins_and_stops_the_chain(self, env):
        from services import addon_policy
        env.install(_v2([START], addon_id="aaa", host="aaa-panel"))
        env.install(_v2([START], addon_id="bbb", host="bbb-panel"))
        env.answers[("aaa-panel", "/hooks/agent-start")] = (200, {"decision": "deny", "reason": "image not allowed"})
        env.answers[("bbb-panel", "/hooks/agent-start")] = (200, {"decision": "allow"})
        d = await addon_policy.evaluate("agent.start", {"agent_name": "a1"})
        assert d.outcome == "deny" and d.addon_id == "aaa" and d.reason == "image not allowed"
        assert [r.headers["host"] for r in env.requests] == ["aaa-panel:8790"]

    async def test_annotate_allows_and_records_annotations(self, env):
        from services import addon_policy
        env.install(_v2([OUT]))
        env.answers[("guard-panel", "/hooks/outbound")] = (200, {"decision": "annotate", "annotations": {"note": "external domain"}})
        d = await addon_policy.evaluate("channel.outbound", {"agent_name": "a1"})
        assert d.outcome == "allow"
        assert env.audit.await_args.kwargs["details"]["annotations"] == {"note": "external domain"}

    async def test_a_channel_outbound_allow_is_not_audited(self, env):
        from services import addon_policy
        env.install(_v2([OUT]))
        env.answers[("guard-panel", "/hooks/outbound")] = (200, {"decision": "allow"})
        await addon_policy.evaluate("channel.outbound", {"agent_name": "a1"})
        env.audit.assert_not_awaited()

    @pytest.mark.parametrize("answer", ["timeout", (500, {"error": "boom"}), (200, {"decision": "maybe"}), (200, {"nope": 1})])
    async def test_a_failing_security_hook_fails_closed_even_if_the_manifest_says_open(self, env, answer):
        from services import addon_policy
        env.install(_v2([{**START, "failure_mode": "fail_open"}]))
        env.answers[("guard-panel", "/hooks/agent-start")] = answer
        d = await addon_policy.evaluate("agent.start", {"agent_name": "a1"})
        assert d.outcome == "deny" and d.addon_id == "guard" and "did not give a decision" in d.reason
        details = env.audit.await_args.kwargs["details"]
        assert details["decision"] == "error" and details["failure_mode"] == "fail_closed"

    async def test_an_admin_fail_open_override_lets_it_through_and_audits(self, env):
        from services import addon_policy
        env.install(_v2([START]), modes={"agent.start": "fail_open"})
        env.answers[("guard-panel", "/hooks/agent-start")] = "timeout"
        d = await addon_policy.evaluate("agent.start", {"agent_name": "a1"})
        assert d.outcome == "allow"
        assert env.audit.await_args.kwargs["details"]["failure_mode"] == "fail_open"

    async def test_the_hook_timeout_is_the_declared_one(self, env, monkeypatch):
        from services import addon_policy, addon_service
        seen = {}
        real = addon_service._call

        async def spy(*a, **kw):
            seen["timeout"] = kw.get("timeout")
            return await real(*a, **kw)
        monkeypatch.setattr(addon_service, "_call", spy)
        env.install(_v2([START]))
        env.answers[("guard-panel", "/hooks/agent-start")] = (200, {"decision": "allow"})
        await addon_policy.evaluate("agent.start", {"agent_name": "a1"})
        assert seen["timeout"] == 0.5

    async def test_the_hook_timeout_bounds_the_whole_call(self, env, monkeypatch):
        # httpx timeouts are per phase: a slow-dripping add-on could hold a start
        # far past timeout_ms. evaluate bounds the whole call (GitLab Duo review).
        import asyncio
        import time
        from services import addon_policy, addon_service

        async def slow(*a, **kw):
            await asyncio.sleep(5)
        monkeypatch.setattr(addon_service, "_call", slow)
        env.install(_v2([START]))
        t0 = time.monotonic()
        d = await addon_policy.evaluate("agent.start", {"agent_name": "a1"})
        assert time.monotonic() - t0 < 2
        assert d.outcome == "deny" and "no answer within 500 ms" in d.reason

    async def test_the_catalogue_marks_the_two_wired_sites(self):
        from services import addon_catalogue
        assert [s for s, v in addon_catalogue.HOOK_SITES.items() if v["wired"]] == ["agent.start", "channel.outbound"]


# ---------------------------------------------------------------------------
# The wired sites
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAgentStartSite:
    async def test_a_deny_refuses_the_start_before_any_side_effect(self, monkeypatch):
        from fastapi import HTTPException
        from services import addon_policy
        from services.agent_service import lifecycle
        container = SimpleNamespace(status="exited", attrs={"Config": {"Image": "trinity-agent:custom"}}, image=None)
        monkeypatch.setattr(lifecycle, "get_agent_container", lambda name: container)
        monkeypatch.setattr(addon_policy, "has_hooks", lambda site: True)
        seen = {}

        async def evaluate(site, subject):
            seen["site"], seen["subject"] = site, subject
            return addon_policy.Decision(outcome="deny", addon_id="guard", reason="image not in a profile")
        monkeypatch.setattr(addon_policy, "evaluate", evaluate)
        reload = AsyncMock(side_effect=AssertionError("must not get this far"))
        monkeypatch.setattr(lifecycle, "container_reload", reload)
        with pytest.raises(HTTPException) as exc:
            await lifecycle.start_agent_internal("a1")
        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "addon_policy_denied" and exc.value.detail["addon"] == "guard"
        assert seen["site"] == "agent.start"
        assert seen["subject"]["agent_name"] == "a1" and seen["subject"]["image"] == "trinity-agent:custom"
        assert seen["subject"]["container_exists"] is True

    async def test_a_running_container_is_not_asked(self, monkeypatch):
        from services import addon_policy
        from services.agent_service import lifecycle
        container = SimpleNamespace(status="running", attrs={}, image=None)
        monkeypatch.setattr(lifecycle, "get_agent_container", lambda name: container)
        monkeypatch.setattr(addon_policy, "has_hooks", lambda site: True)
        ev = AsyncMock()
        monkeypatch.setattr(addon_policy, "evaluate", ev)
        sentinel = RuntimeError("past the gate")
        monkeypatch.setattr(lifecycle, "container_reload", AsyncMock(side_effect=sentinel))
        with pytest.raises(RuntimeError):
            await lifecycle.start_agent_internal("a1")
        ev.assert_not_awaited()


@pytest.mark.asyncio
class TestChannelOutboundSite:
    async def test_a_deny_sends_nothing(self, monkeypatch):
        from services import addon_policy
        from services import proactive_message_service as pms
        monkeypatch.setattr(addon_policy, "has_hooks", lambda site: True)
        seen = {}

        async def evaluate(site, subject):
            seen.update(subject)
            return addon_policy.Decision(outcome="deny", addon_id="guard", reason="off-hours")
        monkeypatch.setattr(addon_policy, "evaluate", evaluate)
        svc = pms.ProactiveMessageService.__new__(pms.ProactiveMessageService)
        inner = AsyncMock(side_effect=AssertionError("must not send"))
        monkeypatch.setattr(svc, "_send_message_inner", inner, raising=False)
        r = await svc.send_message("a1", "Person@Example.com", "hello there", channel="slack")
        assert r.success is False and "guard" in r.error and "off-hours" in r.error
        assert seen == {"agent_name": "a1", "channel": "slack", "recipient_domain": "example.com", "text_length": 11}
