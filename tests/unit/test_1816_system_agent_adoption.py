"""#1816 — base-image adoption for ``trinity-system``, and the AC2 gate.

``ensure_deployed`` returned ``action: none`` the instant the container reported
``running``, without evaluating a single drift predicate. Combined with
``restart_policy: unless-stopped`` and a canonical upgrade path
(``build-base-image.sh`` → ``start.sh``) that never touches agent containers,
that made the platform orchestrator the most-stale agent in every fleet —
indefinitely, and silently.

The restart-policy half of #1816 was a **carry-forward**: the replacement
inherited the old container's policy. #2541 retired it for an unconditional bake
in the shared tail — faithful carry-forward carried ``no`` forward forever, and
the tail's other caller (the #1559 recovery rebuild) passed nothing at all. The
tests below therefore pin #1816's *intent* (``trinity-system`` never loses
``unless-stopped`` across a recreate) against the new mechanism, which is a
fleet-wide guarantee rather than a copy. Note the cost, since #1816 is now the
cautionary half of its own file: fleet-wide ``unless-stopped`` also means
involuntary reboots stop being a free cold-start boundary, so base-image
adoption gets rarer — ``POST /api/ops/fleet/restart`` (#1912) is the remedy.

The three boundaries asserted here:

* **running** → read-only. Report ``base_image_state``, WARN, and alarm on
  ``stale`` **only**. Never recreate: the orchestrator may be mid-execution and
  nothing an operator did caused the drift.
* **stopped** → delegate to ``start_agent_internal``, the cold boundary where
  the #1809 image gate fires and adoption happens.
* **``POST /api/agents/trinity-system/start`` on a running system agent** →
  the structural AC2 gate suppresses the recreate and says so.

The convergence half of #1816 lives in
``test_1816_system_agent_convergence.py``.

Deliberately driving the REAL modules with their module-level names patched,
rather than an importlib stub package: those harnesses register
``services.agent_service*`` in ``sys.modules`` for the rest of the session and
are a known cross-file contamination source (#762). The only ``sys.modules``
touch here is via ``monkeypatch.setitem``, which restores itself.

Not being a contaminator is not the same as being immune to one, so this file
also defends the other direction (see ``_real_modules_pinned``): five sibling
unit files replace ``services.agent_service`` / ``.helpers`` with ``Mock``
objects at COLLECTION time, i.e. before any test here runs. A leaked Mock is
silent rather than loud — ``is_system_agent_name`` becomes "no agent is the
system agent", so the AC2 gate never fires and the recreate it exists to
suppress happens while every assertion still *looks* meaningful. These tests
must therefore pin the real modules rather than inherit whichever ones import
order happened to leave behind.
"""

from __future__ import annotations

import ast
import asyncio
import re
import sys

import docker
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

# Imported here, at COLLECTION time, while `sys.modules` is still clean — the
# sibling harnesses that overwrite these names (test_start_agent_skip_inject,
# test_inject_assigned_credentials, test_monitoring_router_signatures,
# test_subscription_auto_switch_no_cred_import) all sort after this file, so
# collection reaches them second. Binding the real objects now is what makes
# the pinning below possible at all: by the time a fixture runs, an `import`
# would resolve to the Mock.
import services.agent_service as _real_agent_service  # noqa: E402
import services.agent_service.helpers as _real_helpers  # noqa: E402
import services.agent_service.lifecycle as _real_lifecycle  # noqa: E402
import services.system_agent_service as _real_system_agent_service  # noqa: E402

_REAL_MODULES = {
    "services.agent_service": _real_agent_service,
    "services.agent_service.helpers": _real_helpers,
    "services.agent_service.lifecycle": _real_lifecycle,
    "services.system_agent_service": _real_system_agent_service,
}


@pytest.fixture(autouse=True)
def _real_modules_pinned(monkeypatch):
    """Pin the real modules for the duration of every test in this file (#762).

    ``monkeypatch.setitem`` restores whatever the siblings left behind at
    teardown, so their own harnesses — which hold direct module references, not
    ``sys.modules`` lookups — are unaffected. Without this, running this file
    alongside ``test_start_agent_skip_inject.py`` fails 21 tests: the leaked
    ``helpers`` Mock returns ``False`` from ``is_system_agent_name`` and a
    ``Mock`` (never ``"unknown"``) from ``check_base_image_state``.
    """
    for name, module in _REAL_MODULES.items():
        monkeypatch.setitem(sys.modules, name, module)

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SYSTEM_AGENT_SERVICE = _BACKEND / "services" / "system_agent_service.py"


def _human_caller():
    """A JWT/user-scoped principal. `User.agent_name` is set only for
    scope="agent" keys, and `reject_agent_principal` keys off exactly that — so
    a bare MagicMock (truthy `.agent_name`) would read as an agent key and 403."""
    caller = MagicMock()
    caller.agent_name = None
    return caller


def _run(coro):
    """Run on a private loop AND cancel what the run spawned onto it.

    `ensure_deployed` ends/observes platform alerts (#3246), whose audit and
    broadcast hop onto the loop through `operator_resume_service.spawn_on_loop`
    and sit in its module-level `_inflight` set. Closing the loop with those
    tasks still pending leaves them there, bound to a dead loop, and the next
    test that gathers `_inflight` on ITS loop fails with "The future belongs to
    a different loop" (`test_ent329_operator_resume::test_spawn_keeps_a_strong_reference`).
    Cancelled, not awaited: a follow-up may wait on a transport this island
    never provides (the event-bus broadcast), so awaiting it would hang.
    """
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(coro)
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        # A task that finished in the run's LAST iteration has its done
        # callbacks (the `_inflight.discard`) still queued when `stop()` lands;
        # one more tick runs them, so nothing finished-but-registered survives.
        loop.run_until_complete(asyncio.sleep(0))
        return result
    finally:
        loop.close()


class _Container:
    def __init__(self, status="running", labels=None, host_config=None):
        self.status = status
        self.short_id = "cafe1234"
        self.attrs = {
            "Image": "sha256:old",
            "Config": {
                "Env": [],
                "Labels": (
                    labels if labels is not None else {"trinity.ssh-port": "2222"}
                ),
                "Image": "trinity-agent-base:latest",
            },
            "Mounts": [],
            "HostConfig": (
                host_config
                if host_config is not None
                else {"RestartPolicy": {"Name": "unless-stopped"}}
            ),
        }


# ===========================================================================
# T-C #1/#2/#3 — the running branch is read-only, and alarms honestly
# ===========================================================================


@pytest.fixture
def sas(monkeypatch):
    """The real ``system_agent_service`` with its Docker/DB surface patched to a
    DEPLOYED, RUNNING system agent. Each test overrides what it cares about."""
    import services.system_agent_service as mod

    container = _Container(status="running")
    monkeypatch.setattr(mod, "get_agent_container", lambda name: container)
    monkeypatch.setattr(mod, "container_reload", AsyncMock())
    monkeypatch.setattr(mod, "container_start", AsyncMock())
    monkeypatch.setattr(mod, "db", MagicMock())
    monkeypatch.setattr(mod, "network_get", AsyncMock())
    monkeypatch.setattr(mod, "is_port_available", lambda port: True)
    # Cooldown state is class-level and persists across tests by design; reset it
    # so each test observes the first-emission edge.
    monkeypatch.setattr(mod.SystemAgentService, "_last_base_image_alert_at", None)
    mod._container_under_test = container
    return mod


def test_running_with_drift_never_recreates_and_reports_stale(sas, monkeypatch):
    """THE AC2 test at the boot boundary."""
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="drift"))
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())
    emitted = []
    monkeypatch.setattr(
        sas.SystemAgentService,
        "_emit_base_image_stale_alert",
        lambda self: emitted.append(1),
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["action"] == "none"
    assert result["status"] == "running"
    assert result["base_image_state"] == "stale"
    assert "restart" in result["message"].lower()
    sas.start_agent_internal.assert_not_awaited()
    sas.container_start.assert_not_awaited()
    assert emitted == [1], "a stale running system agent must raise the alarm"


def test_running_with_unknown_reports_honestly_and_never_alarms(sas, monkeypatch):
    """A fail-open probe must not manufacture an alert. This is exactly the
    conflation the 3-state split exists to prevent: on the pre-#1816 boolean,
    'the check failed' was indistinguishable from 'the image is current'."""
    monkeypatch.setattr(
        sas, "check_base_image_state", AsyncMock(return_value="unknown")
    )
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())
    emitted = []
    monkeypatch.setattr(
        sas.SystemAgentService,
        "_emit_base_image_stale_alert",
        lambda self: emitted.append(1),
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["action"] == "none"
    assert result["base_image_state"] == "unknown"
    assert emitted == [], "an unreadable check must never raise an alarm"
    sas.start_agent_internal.assert_not_awaited()


def test_boot_reports_the_pull_state_of_a_running_system_agent(sas, monkeypatch):
    """#3814: a running system agent is never recreated, so boot is where a
    piloted orchestrator with no worker gets reported. Read-only like the rest
    of this branch."""
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="match"))
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())
    seen = []
    monkeypatch.setattr(
        sas.SystemAgentService, "_report_pull_mode", lambda self, c: seen.append(c)
    )

    _run(sas.SystemAgentService().ensure_deployed())

    assert seen == [sas._container_under_test]
    sas.start_agent_internal.assert_not_awaited()


def test_boot_reports_the_pull_state_before_a_fresh_create(sas, monkeypatch):
    """#3814 AC d on a fresh install: no container yet, the WARN still fires."""
    monkeypatch.setattr(sas, "get_agent_container", lambda name: None)
    monkeypatch.setattr(
        sas.SystemAgentService, "_create_system_agent", AsyncMock(return_value={})
    )
    seen = []
    monkeypatch.setattr(
        sas.SystemAgentService, "_report_pull_mode", lambda self, c: seen.append(c)
    )

    _run(sas.SystemAgentService().ensure_deployed())

    assert seen == [None]


def test_running_and_current_is_the_quiet_path(sas, monkeypatch):
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="match"))
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())
    emitted = []
    monkeypatch.setattr(
        sas.SystemAgentService,
        "_emit_base_image_stale_alert",
        lambda self: emitted.append(1),
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["base_image_state"] == "current"
    assert result["action"] == "none"
    assert emitted == []


def _record_observations(monkeypatch):
    """#3246: the alarms report through `platform_alerts.observe`; record each
    reading as the row it would file (agent_name / kind / priority / text)."""
    from services import platform_alerts
    created = []

    def observe(agent_name, kind, key=None, **kw):
        created.append({"agent_name": agent_name, "kind": kind, "key": key, **kw})
        return platform_alerts.OBSERVED_CREATED

    monkeypatch.setattr(platform_alerts, "observe", observe)
    return created


def test_stale_alarm_fires_once_then_is_suppressed_by_cooldown(sas, monkeypatch):
    """'running + stale' persists across every backend restart until an operator
    acts, and a restart resets the in-memory edge — so without a cooldown a
    restart loop files one queue item per boot."""
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="drift"))
    created = _record_observations(monkeypatch)

    svc = sas.SystemAgentService()
    _run(svc.ensure_deployed())
    _run(svc.ensure_deployed())

    assert len(created) == 1, "the second cycle must be suppressed by the cooldown"
    item = created[0]
    assert item["kind"] == "base_image_stale" and item["key"] == "trinity-system"
    assert item["priority"] == "high"
    assert item["agent_name"] == "trinity-system"


def test_stale_alarm_payload_carries_no_image_identifiers(sas, monkeypatch):
    """canary G-04's lesson: this row is durable and operator-visible, so it
    carries identifiers and instructions — never image ids or digests."""
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="drift"))
    created = _record_observations(monkeypatch)

    _run(sas.SystemAgentService().ensure_deployed())

    blob = repr(created[0])
    assert "sha256:" not in blob
    assert not re.search(r"\b[0-9a-f]{12,}\b", blob), "no image id/digest in the alarm"


def test_alarm_emit_failure_never_breaks_the_boot(sas, monkeypatch):
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="drift"))
    fake_db = MagicMock()
    fake_db.create_operator_queue_item.side_effect = RuntimeError("db down")
    monkeypatch.setattr(sas, "db", fake_db)

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["action"] == "none"
    assert result["base_image_state"] == "stale"


# ===========================================================================
# T-C #4 — the stopped branch delegates
# ===========================================================================


def test_stopped_delegates_to_start_agent_internal_and_surfaces_the_recreate(
    sas, monkeypatch
):
    sas._container_under_test.status = "exited"
    monkeypatch.setattr(
        sas,
        "start_agent_internal",
        AsyncMock(return_value={"recreated": True, "recreate_reason": "image_drift"}),
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    sas.start_agent_internal.assert_awaited_once_with("trinity-system")
    sas.container_start.assert_not_awaited(), "the bare start is superseded"
    assert result["action"] == "started"
    assert result["recreated"] is True
    assert result["recreate_reason"] == "image_drift"
    assert "adopted" in result["message"]


def test_stopped_without_drift_still_reports_a_message(sas, monkeypatch):
    sas._container_under_test.status = "exited"
    monkeypatch.setattr(
        sas,
        "start_agent_internal",
        AsyncMock(return_value={"recreated": False, "recreate_reason": None}),
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["action"] == "started"
    assert result["recreated"] is False
    assert result["message"] == "System agent started"


def test_delegated_start_failure_alarms_and_does_not_raise(sas, monkeypatch):
    """R1: a recreate removes the old container BEFORE running the replacement,
    so a run failure can leave the platform with no orchestrator — and nobody is
    watching a boot log."""
    sas._container_under_test.status = "exited"
    monkeypatch.setattr(
        sas, "start_agent_internal", AsyncMock(side_effect=RuntimeError("no network"))
    )
    created = _record_observations(monkeypatch)

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["action"] == "start_failed"
    assert result["status"] == "error"
    assert len(created) == 1
    assert created[0]["priority"] == "critical"


# ===========================================================================
# R1 pre-flight
# ===========================================================================


def test_preflight_missing_network_falls_back_to_a_plain_start(sas, monkeypatch):
    """Declining the adoption costs one stale boot (the pre-#1816 status quo);
    handing a stopped container to a path that removes it and then cannot run
    the replacement costs the orchestrator."""
    import docker

    sas._container_under_test.status = "exited"
    monkeypatch.setattr(
        sas, "network_get", AsyncMock(side_effect=docker.errors.NotFound("nope"))
    )
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())
    monkeypatch.setattr(sas, "db", MagicMock())

    result = _run(sas.SystemAgentService().ensure_deployed())

    sas.start_agent_internal.assert_not_awaited()
    sas.container_start.assert_awaited_once()
    assert result["action"] == "started"
    assert result["status"] == "running"
    assert "pre-flight" in result["message"]


def test_preflight_bound_ssh_port_falls_back_to_a_plain_start(sas, monkeypatch):
    sas._container_under_test.status = "exited"
    monkeypatch.setattr(sas, "is_port_available", lambda port: False)
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())
    monkeypatch.setattr(sas, "db", MagicMock())

    result = _run(sas.SystemAgentService().ensure_deployed())

    sas.start_agent_internal.assert_not_awaited()
    sas.container_start.assert_awaited_once()
    assert result["action"] == "started"


def test_preflight_fails_open_on_an_unreadable_network(sas, monkeypatch):
    """An unexpected probe error must not block a start that would have worked."""
    sas._container_under_test.status = "exited"
    monkeypatch.setattr(
        sas, "network_get", AsyncMock(side_effect=RuntimeError("socket hiccup"))
    )
    monkeypatch.setattr(
        sas, "start_agent_internal", AsyncMock(return_value={"recreated": False})
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    sas.start_agent_internal.assert_awaited_once()
    assert result["action"] == "started"


# ===========================================================================
# T-C #7 — fail-closed creation when AGENT_AUTH_SECRET is unset
# ===========================================================================


def test_creation_without_agent_auth_secret_fails_closed_without_blocking_boot(
    sas, monkeypatch
):
    """Strictly more honest than creating a container the backend can never talk
    to: every backend→agent call already raises on an empty master, and
    `check_agent_auth_token_env_matches` already raises for every agent.

    `_create_system_agent` resolves its template through a CWD-RELATIVE fallback
    (`./config/agent-templates`, used whenever `/agent-configs/templates` is
    absent, i.e. off-container). Without pinning the CWD this test passes from
    the repo root and fails from `tests/` — which is exactly where verify-local
    runs pytest — because creation then dies on a missing template BEFORE it
    reaches the token derive, and the test would be asserting the wrong failure.
    """
    monkeypatch.chdir(_REPO_ROOT)
    monkeypatch.setattr(sas, "get_agent_container", lambda name: None)
    # #3633: the env is built in container_env, which binds its own db and
    # derive_agent_token.
    import services.agent_service.container_env as cenv
    cenv_db = MagicMock()
    cenv_db.get_agent_subscription_id.return_value = None
    cenv_db.get_use_platform_api_key.return_value = False
    cenv_db.get_guardrails_config.return_value = None
    monkeypatch.setattr(cenv, "db", cenv_db)
    # The builder type-checks every value; a MagicMock key is not a string.
    sas.db.create_agent_mcp_api_key.return_value.api_key = "trinity_mcp_x"
    monkeypatch.setattr(
        cenv,
        "derive_agent_token",
        MagicMock(side_effect=RuntimeError("AGENT_AUTH_SECRET")),
    )

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["action"] == "create_failed"
    assert result["status"] == "error"
    assert "AGENT_AUTH_SECRET" in result["message"]


def test_every_ensure_deployed_return_sets_action_and_message(sas, monkeypatch):
    """main.py's lifespan logs `result['action']` and `result['message']` by
    direct index — a branch that omits either raises KeyError INSIDE the boot
    log line, turning a cosmetic gap into a boot-path exception."""
    monkeypatch.setattr(sas, "check_base_image_state", AsyncMock(return_value="drift"))
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock(return_value={}))
    monkeypatch.setattr(sas, "db", MagicMock())

    svc = sas.SystemAgentService()
    scenarios = []

    # running + drift
    scenarios.append(_run(svc.ensure_deployed()))
    # stopped + delegated success
    sas._container_under_test.status = "exited"
    scenarios.append(_run(svc.ensure_deployed()))
    # stopped + delegated failure
    monkeypatch.setattr(
        sas, "start_agent_internal", AsyncMock(side_effect=RuntimeError("x"))
    )
    scenarios.append(_run(svc.ensure_deployed()))
    # no container + creation failure
    monkeypatch.setattr(sas, "get_agent_container", lambda name: None)
    monkeypatch.setattr(
        sas.SystemAgentService,
        "_create_system_agent",
        AsyncMock(side_effect=RuntimeError("y")),
    )
    scenarios.append(_run(svc.ensure_deployed()))

    for r in scenarios:
        assert r["action"] is not None, r
        assert r["message"] is not None, r


# ===========================================================================
# T-C #5/#6 — the AC2 structural gate in start_agent_internal
# ===========================================================================


@pytest.fixture
def lifecycle(monkeypatch):
    """The real ``lifecycle`` module with every side-effecting name patched."""
    import services.agent_service.lifecycle as mod

    container = _Container(status="running")
    monkeypatch.setattr(mod, "get_agent_container", lambda name: container)
    monkeypatch.setattr(mod, "container_reload", AsyncMock())
    monkeypatch.setattr(mod, "container_start", AsyncMock())
    monkeypatch.setattr(mod, "clear_agent_breakers", MagicMock())
    monkeypatch.setattr(mod, "recreate_container_with_updated_config", AsyncMock())
    monkeypatch.setattr(mod, "wait_for_agent_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(
        mod,
        "inject_assigned_credentials",
        AsyncMock(return_value={"status": "success"}),
    )
    monkeypatch.setattr(
        mod, "inject_assigned_skills", AsyncMock(return_value={"status": "success"})
    )
    monkeypatch.setattr(
        mod, "inject_read_only_hooks", AsyncMock(return_value={"success": True})
    )
    monkeypatch.setattr(
        mod, "remove_read_only_hooks", AsyncMock(return_value={"success": True})
    )
    # All eight config predicates satisfied by default; each test flips one.
    monkeypatch.setattr(
        mod, "check_shared_folder_mounts_match", AsyncMock(return_value=True)
    )
    for name in (
        "check_public_folder_mount_matches",
        "check_api_key_env_matches",
        "check_github_pat_env_matches",
        "check_resource_limits_match",
        "check_full_capabilities_match",
        "check_guardrails_env_matches",
        "check_agent_auth_token_env_matches",
    ):
        monkeypatch.setattr(mod, name, MagicMock(return_value=True))
    monkeypatch.setattr(mod, "check_base_image_matches", AsyncMock(return_value=True))

    fake_db = MagicMock()
    fake_db.get_agent_owner.return_value = {"owner_username": "admin"}
    fake_db.get_agent_ephemeral_info.return_value = None
    fake_db.get_read_only_mode.return_value = {"enabled": False}
    monkeypatch.setattr(mod, "db", fake_db)

    mod._container_under_test = container
    return mod


def test_running_system_agent_start_defers_the_recreate(lifecycle, monkeypatch):
    """T-C #5 — the AC2 gate. A config predicate fires, but the container is a
    RUNNING trinity-system, so nothing is replaced and the caller is told why."""
    monkeypatch.setattr(
        lifecycle, "check_api_key_env_matches", MagicMock(return_value=False)
    )

    result = _run(lifecycle.start_agent_internal("trinity-system"))

    lifecycle.recreate_container_with_updated_config.assert_not_awaited()
    assert result["recreated"] is False
    assert result["recreate_reason"] is None
    assert result["recreate_deferred"] == "system_agent_running"


def test_the_gate_covers_every_predicate_not_just_the_image_one(lifecycle, monkeypatch):
    """The recreate resolves the image from the container's own Config.Image
    TAG, so ANY predicate that fires is also an image adoption. Gating only the
    image predicate would leave AC2 open through the other eight."""
    for name in (
        "check_public_folder_mount_matches",
        "check_api_key_env_matches",
        "check_github_pat_env_matches",
        "check_resource_limits_match",
        "check_full_capabilities_match",
        "check_guardrails_env_matches",
        "check_agent_auth_token_env_matches",
    ):
        mod_backup = getattr(lifecycle, name)
        monkeypatch.setattr(lifecycle, name, MagicMock(return_value=False))
        lifecycle.recreate_container_with_updated_config.reset_mock()

        result = _run(lifecycle.start_agent_internal("trinity-system"))

        lifecycle.recreate_container_with_updated_config.assert_not_awaited()
        assert result["recreate_deferred"] == "system_agent_running", name
        monkeypatch.setattr(lifecycle, name, mod_backup)


def test_stopped_system_agent_start_recreates_normally(lifecycle, monkeypatch):
    """T-C #6 — the gate is about RUNNING, not about being the system agent.
    A cold start is the boundary where adoption is supposed to happen."""
    lifecycle._container_under_test.status = "exited"
    monkeypatch.setattr(
        lifecycle, "check_base_image_matches", AsyncMock(return_value=False)
    )

    result = _run(lifecycle.start_agent_internal("trinity-system"))

    lifecycle.recreate_container_with_updated_config.assert_awaited_once()
    assert result["recreated"] is True
    assert result["recreate_reason"] == "image_drift"
    assert result["recreate_deferred"] is None


def test_running_regular_agent_still_recreates_on_config_drift(lifecycle, monkeypatch):
    """The gate must not leak to the fleet: config drift on a regular running
    agent is an owner-INTENTIONAL change and still applies immediately."""
    monkeypatch.setattr(
        lifecycle, "check_api_key_env_matches", MagicMock(return_value=False)
    )

    result = _run(lifecycle.start_agent_internal("some-regular-agent"))

    lifecycle.recreate_container_with_updated_config.assert_awaited_once()
    assert result["recreated"] is True
    assert result["recreate_reason"] == "config_drift"
    assert result["recreate_deferred"] is None


def test_deferred_recreate_does_not_reset_the_breaker(lifecycle, monkeypatch):
    """#1560's guard: a no-op start of an already-running agent must not clear a
    breaker protecting a wedged agent. The gate turns this into a no-op start,
    so the clear must not fire either."""
    monkeypatch.setattr(
        lifecycle, "check_api_key_env_matches", MagicMock(return_value=False)
    )

    _run(lifecycle.start_agent_internal("trinity-system"))

    lifecycle.clear_agent_breakers.assert_not_called()


# ===========================================================================
# T-C #10/#11 — restart policy carry-forward + capabilities override
# ===========================================================================


@pytest.fixture
def provision_capture(monkeypatch):
    """Capture the kwargs ``_provision_folders_and_run_agent_container`` hands to
    ``containers_run``."""
    import services.agent_service.lifecycle as mod

    captured = {}

    async def _fake_run(image, **kwargs):
        captured["image"] = image
        captured.update(kwargs)
        return _Container()

    monkeypatch.setattr(mod, "containers_run", _fake_run)
    fake_db = MagicMock()
    fake_db.get_shared_folder_config.return_value = None
    fake_db.get_file_sharing_enabled.return_value = False
    monkeypatch.setattr(mod, "db", fake_db)
    return mod, captured


def test_the_shared_tail_always_bakes_unless_stopped(provision_capture):
    """#2541 replaced #1816's carry-forward with an unconditional bake.

    #1816 forwarded the OLD container's policy and omitted the kwarg when there
    was nothing to carry. Faithful — and therefore sticky: it carried `no`
    forward forever, which is why the 2026-09-04 power-off left 8 of 19 agents
    Exited for ~42 hours. There is no longer a `restart_policy` parameter to
    forward: every caller of this tail gets `unless-stopped`, like every other
    property it re-bakes (cap_drop, tmpfs, log_config, network, mem_limit...).
    """
    mod, captured = provision_capture

    _run(
        mod._provision_folders_and_run_agent_container(
            "a",
            image="trinity-agent-base:latest",
            env_vars={},
            labels={},
            base_volumes={},
            ssh_port=2222,
            cpu="2",
            memory="4g",
            full_capabilities=False,
        )
    )

    assert captured["restart_policy"] == {"Name": "unless-stopped"}


def test_the_tail_no_longer_accepts_a_caller_supplied_policy():
    """The carry-forward parameter is gone, not merely ignored (#2541).

    An ignored keyword would let a future caller believe it still controls the
    policy. Deleting it turns that into a TypeError at the call site.
    """
    import inspect
    import services.agent_service.lifecycle as mod

    params = inspect.signature(
        mod._provision_folders_and_run_agent_container
    ).parameters
    assert "restart_policy" not in params, (
        "#2541 deleted the carry-forward keyword; a re-added one would let a "
        "caller reintroduce `no`."
    )


def _stub_recreate_dependencies(mod, monkeypatch):
    """Everything ``recreate_container_with_updated_config`` reaches for besides
    the container run itself. Shared by the two fixtures below, which differ only
    in WHERE they intercept — at the shared tail, or at ``containers_run``.
    """
    monkeypatch.setattr(mod, "container_stop", AsyncMock())
    monkeypatch.setattr(mod, "container_remove", AsyncMock())
    monkeypatch.setattr(mod, "validate_base_image", MagicMock())
    monkeypatch.setattr(mod, "image_get", AsyncMock(return_value=MagicMock(labels={})))
    monkeypatch.setattr(mod, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(
        mod, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"}
    )
    # #3633: the env is built in container_env, which binds its own db, key
    # resolver and token derivation.
    import services.agent_service.container_env as cenv
    monkeypatch.setattr(cenv, "get_anthropic_api_key", lambda: "sk-test")
    monkeypatch.setattr(cenv, "derive_agent_token", lambda name: f"tok-{name}")

    fake_db = MagicMock()
    fake_db.get_agent_subscription_id.return_value = None
    fake_db.get_use_platform_api_key.return_value = True
    fake_db.get_agent_github_pat.return_value = None
    fake_db.get_git_config.return_value = None
    fake_db.get_guardrails_config.return_value = None
    fake_db.get_resource_limits.return_value = None
    fake_db.get_public_mount_path.return_value = "/home/developer/public"
    # Only reached when the real tail runs (recreate_run_capture).
    fake_db.get_shared_folder_config.return_value = None
    fake_db.get_file_sharing_enabled.return_value = False
    monkeypatch.setattr(mod, "db", fake_db)
    monkeypatch.setattr(cenv, "db", fake_db)
    return fake_db


@pytest.fixture
def recreate_capture(monkeypatch):
    """Drive ``recreate_container_with_updated_config`` and capture what it hands
    to the shared run tail."""
    import services.agent_service.lifecycle as mod

    captured = {}

    async def _fake_provision(agent_name, **kwargs):
        captured["agent_name"] = agent_name
        captured.update(kwargs)
        return _Container()

    monkeypatch.setattr(
        mod, "_provision_folders_and_run_agent_container", _fake_provision
    )
    _stub_recreate_dependencies(mod, monkeypatch)
    return mod, captured


@pytest.fixture
def recreate_run_capture(monkeypatch):
    """Same, but with the REAL shared tail and ``containers_run`` faked instead.

    #2541 moved the restart policy out of the caller and into the tail, so the
    property "an old container on `no` yields a new one on `unless-stopped`" is
    only observable end-to-end — a fixture that intercepts at the tail boundary
    can no longer see it at all.
    """
    import services.agent_service.lifecycle as mod

    captured = {}

    async def _fake_run(image, **kwargs):
        captured["image"] = image
        captured.update(kwargs)
        return _Container()

    monkeypatch.setattr(mod, "containers_run", _fake_run)
    _stub_recreate_dependencies(mod, monkeypatch)
    return mod, captured


@pytest.mark.parametrize(
    "old_host_config",
    [
        {"RestartPolicy": {"Name": "no"}},        # born pre-#2541 — the fleet
        {"RestartPolicy": {"Name": "unless-stopped"}},
        {"RestartPolicy": {"Name": "always"}},    # out-of-band `docker update`
        {"RestartPolicy": {"Name": ""}},          # Docker's "no policy"
        {"RestartPolicy": None},                  # Docker does emit an explicit null
        {},                                       # no policy key at all
    ],
    ids=["no", "unless-stopped", "always", "empty-name", "null", "absent"],
)
def test_recreate_normalizes_whatever_the_old_container_had(
    recreate_run_capture, old_host_config
):
    """#2541 — a recreate NORMALIZES the restart policy; it does not preserve it.

    #1816's carry-forward is what this replaces, and the parametrization is the
    argument: the only values worth preserving are `always` (explicitly wrong —
    RESTART-002: a deliberately stopped agent must stay stopped across a reboot)
    and a weaker `on-failure`. Everything else is either `no` — the fleet this
    issue exists to heal, which a faithful carry-forward would carry forever —
    or drift a recreate exists to normalize.

    The null cases are kept from #1816 for a different reason now: the old
    HostConfig is no longer read at all, so a container whose policy Docker
    reports as an explicit `null` can no longer abort a recreate AFTER the old
    container has been removed.
    """
    mod, captured = recreate_run_capture
    old = _Container(host_config=old_host_config)

    _run(mod.recreate_container_with_updated_config("a", old, "system"))

    assert captured["restart_policy"] == {"Name": "unless-stopped"}


def test_system_agent_keeps_unless_stopped_across_a_recreate(recreate_run_capture):
    """#1816's intent, served by construction rather than by carry-forward.

    The orchestrator must not be downgraded to "stays down after a crash or a
    host reboot" by a config recreate. It no longer depends on the old
    container's HostConfig being readable and correct.
    """
    mod, captured = recreate_run_capture
    old = _Container(host_config={"RestartPolicy": {"Name": "unless-stopped"}})

    _run(mod.recreate_container_with_updated_config("trinity-system", old, "system"))

    assert captured["restart_policy"] == {"Name": "unless-stopped"}


def test_recreate_preserves_full_capabilities_for_the_system_agent(recreate_capture):
    """T-C #11 — the fleet setting is False, but trinity-system's
    FULL_CAPABILITIES are contractual. Without this the orchestrator silently
    loses the ability to install packages on its first adoption."""
    mod, captured = recreate_capture
    old = _Container()

    _run(mod.recreate_container_with_updated_config("trinity-system", old, "system"))

    assert captured["full_capabilities"] is True
    assert captured["labels"]["trinity.full-capabilities"] == "true"


def test_recreate_follows_the_fleet_setting_for_a_regular_agent(recreate_capture):
    mod, captured = recreate_capture
    old = _Container()

    _run(mod.recreate_container_with_updated_config("regular", old, "system"))

    assert captured["full_capabilities"] is False
    assert captured["labels"]["trinity.full-capabilities"] == "false"


def test_recreate_honours_an_explicit_full_capabilities_override(recreate_capture):
    mod, captured = recreate_capture
    old = _Container()

    _run(
        mod.recreate_container_with_updated_config(
            "regular", old, "system", full_capabilities=True
        )
    )

    assert captured["full_capabilities"] is True


def test_recreate_does_not_arm_the_system_agents_heartbeat(recreate_capture, monkeypatch):
    """TRINITY_BACKEND_URL gates the agent-side heartbeat loop, and whether the
    orchestrator belongs in fleet health is #1816 §10's open question. Off unless
    it is a pull pilot (#3814). #1816 makes this recreate a ROUTINE path for it."""
    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", "")
    mod, captured = recreate_capture
    old = _Container()

    _run(mod.recreate_container_with_updated_config("trinity-system", old, "system"))

    assert "TRINITY_BACKEND_URL" not in captured["env_vars"]


def test_recreate_arms_a_piloted_system_agents_pull_worker(recreate_capture, monkeypatch):
    """#3814: a piloted system agent's worker polls TRINITY_BACKEND_URL with its
    own system-scoped key; without the URL the pool never starts while the
    backend routes its turns to the durable queue."""
    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", "trinity-system")
    mod, captured = recreate_capture
    old = _Container()

    _run(mod.recreate_container_with_updated_config("trinity-system", old, "system"))

    assert captured["env_vars"].get("TRINITY_PULL_MODE") == "true"
    assert captured["env_vars"].get("TRINITY_BACKEND_URL")


def test_recreate_still_arms_a_regular_agents_backend_url(recreate_capture):
    mod, captured = recreate_capture
    old = _Container()

    _run(mod.recreate_container_with_updated_config("regular", old, "system"))

    assert captured["env_vars"].get("TRINITY_BACKEND_URL")


# ===========================================================================
# T-C #12 — wrapper parity
# ===========================================================================


@pytest.mark.parametrize(
    "state,expected",
    [("match", True), ("unknown", True), ("drift", False)],
)
def test_boolean_wrapper_is_state_is_not_drift(monkeypatch, state, expected):
    """#1809's consumer must be byte-identical: fail-open exits and a match both
    mean 'do not recreate'."""
    from services.agent_service import helpers

    monkeypatch.setattr(
        helpers, "check_base_image_state", AsyncMock(return_value=state)
    )
    assert _run(helpers.check_base_image_matches(object(), "a")) is expected


# ===========================================================================
# T-C #12b — the 3-state itself: `unknown` must never be reported as `match`
#
# Everything above that asserts the alarm's core safety property ("never alarm
# on a check that could not run") MOCKS `check_base_image_state` outright, and
# every #1809 test asserts the BOOLEAN wrapper — where `match` and `unknown`
# are indistinguishable by construction (both return True). So nothing else in
# the suite pins what the real function returns.
#
# Without these, a refactor returning "match" on an unreadable probe keeps the
# whole suite green while `ensure_deployed` logs "running on a current base
# image" and `GET /api/system-agent/status` tells an admin `current` about a
# comparison that never happened — the #1809 symptom (an unreadable check
# indistinguishable from no-drift) rebuilt one layer up, which is the entire
# reason the 3-state split exists.
# ===========================================================================


_RUNNING_ID = "sha256:" + "b" * 64
_REBUILT_ID = "sha256:" + "a" * 64


class _StateContainer:
    """Minimal docker-SDK stand-in: the probe reads only ``.attrs``."""

    def __init__(self, attrs):
        self.attrs = attrs


def _image_get(result):
    async def _fake(_ref):
        if isinstance(result, Exception):
            raise result
        return MagicMock(id=result)

    return _fake


def _patch_image_get(monkeypatch, fn, result):
    """Patch the name in the globals of the function actually under test.

    Not ``setattr(helpers, ...)``: another file re-importing the module leaves
    ``helpers`` and ``fn.__globals__`` as different dicts, and the patch would
    land on the one nobody calls (the module-identity gotcha). ``setitem``
    restores itself.
    """
    monkeypatch.setitem(fn.__globals__, "image_get", _image_get(result))


def test_state_match_when_the_reference_resolves_to_the_running_id(monkeypatch):
    from services.agent_service import helpers

    _patch_image_get(monkeypatch, helpers.check_base_image_state, _RUNNING_ID)
    c = _StateContainer({"Image": _RUNNING_ID, "Config": {"Image": "b:latest"}})
    assert _run(helpers.check_base_image_state(c, "a")) == "match"


def test_state_drift_when_the_tag_resolves_elsewhere(monkeypatch):
    from services.agent_service import helpers

    _patch_image_get(monkeypatch, helpers.check_base_image_state, _REBUILT_ID)
    c = _StateContainer({"Image": _RUNNING_ID, "Config": {"Image": "b:latest"}})
    assert _run(helpers.check_base_image_state(c, "a")) == "drift"


@pytest.mark.parametrize(
    "attrs",
    [
        pytest.param({"Config": {"Image": "b:latest"}}, id="no_running_image_id"),
        pytest.param({"Image": _RUNNING_ID, "Config": {"Image": ""}}, id="empty_ref"),
        pytest.param({"Image": _RUNNING_ID, "Config": {}}, id="no_reference"),
        pytest.param({"Image": _RUNNING_ID}, id="no_config_section"),
        pytest.param({}, id="empty_attrs"),
    ],
)
def test_state_unknown_when_the_container_attrs_are_unreadable(monkeypatch, attrs):
    """Never ``match``: the comparison never happened."""
    from services.agent_service import helpers

    _patch_image_get(monkeypatch, helpers.check_base_image_state, _RUNNING_ID)
    assert _run(helpers.check_base_image_state(_StateContainer(attrs), "a")) == "unknown"


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(docker.errors.ImageNotFound("gone"), id="image_not_found"),
        pytest.param(docker.errors.APIError("boom"), id="docker_api_error"),
        pytest.param(RuntimeError("boom"), id="unexpected_error"),
    ],
)
def test_state_unknown_when_the_reference_cannot_be_resolved(monkeypatch, exc):
    """Never ``match``: an unresolvable reference is an unrun check, not a clean
    bill of health."""
    from services.agent_service import helpers

    _patch_image_get(monkeypatch, helpers.check_base_image_state, exc)
    c = _StateContainer({"Image": _RUNNING_ID, "Config": {"Image": "b:latest"}})
    assert _run(helpers.check_base_image_state(c, "a")) == "unknown"


def test_unknown_never_reaches_the_operator_as_current(sas, monkeypatch):
    """End-to-end with the predicate UNMOCKED — the property the mocked running
    -branch tests above assume but cannot prove. A container whose image
    reference no longer resolves must surface `unknown`, never `current`, and
    must raise no alarm."""
    _patch_image_get(
        monkeypatch,
        sas.check_base_image_state,
        docker.errors.ImageNotFound("gone"),
    )
    monkeypatch.setattr(sas, "start_agent_internal", AsyncMock())

    result = _run(sas.SystemAgentService().ensure_deployed())

    assert result["base_image_state"] == "unknown"
    assert result["action"] == "none"
    sas.db.create_operator_queue_item.assert_not_called()


# ===========================================================================
# T-C #8/#9 — the admin router
# ===========================================================================


@pytest.fixture
def rsa(monkeypatch):
    """The real ``routers.system_agent`` with its auth + Docker surface patched."""
    import routers.system_agent as mod

    monkeypatch.setattr(mod, "assert_admin", lambda user, **kw: None)
    # `reject_agent_principal` is deliberately NOT stubbed — the #1816 human-only
    # gate should be exercised for real. Callers pass `_human_caller()`.
    monkeypatch.setattr(mod, "container_reload", AsyncMock())
    monkeypatch.setattr(mod, "container_stop", AsyncMock())
    monkeypatch.setattr(mod, "container_start", AsyncMock())
    monkeypatch.setattr(mod, "db", MagicMock())
    return mod


def test_restart_delegates_and_reads_a_FRESH_container_for_the_response(
    rsa, monkeypatch
):
    """T-C #8. A recreate REPLACES the container, so the local handle points at a
    removed one — reporting its `.status` would describe the corpse."""
    old = _Container(status="running")
    replacement = _Container(status="running")
    replacement.short_id = "new00000"
    handles = [old, replacement]
    monkeypatch.setattr(rsa, "get_agent_container", lambda name: handles[-1])
    monkeypatch.setattr(
        rsa,
        "start_agent_internal",
        AsyncMock(return_value={"recreated": True, "recreate_reason": "image_drift"}),
    )

    # The endpoint resolves its own container first; feed it the old handle.
    handles.pop()
    result = _run(rsa.restart_system_agent(MagicMock(), _human_caller()))
    handles.append(replacement)

    rsa.start_agent_internal.assert_awaited_once_with("trinity-system")
    rsa.container_stop.assert_awaited_once()
    rsa.container_start.assert_not_awaited(), "the bare start is superseded"
    assert result["success"] is True
    assert result["recreated"] is True
    assert result["recreate_reason"] == "image_drift"


def test_restart_re_reports_the_pull_state_of_the_new_container(rsa, monkeypatch):
    """#3814: restart is the remedy the pull-drift alert names, so it re-reads
    the REPLACEMENT container and the alert ends here, not at the next boot."""
    replacement = _Container(status="running")
    monkeypatch.setattr(rsa, "get_agent_container", lambda name: replacement)
    monkeypatch.setattr(rsa, "start_agent_internal", AsyncMock(return_value={}))
    seen = []
    monkeypatch.setattr(
        type(rsa.system_agent_service), "_report_pull_mode", lambda self, c: seen.append(c)
    )

    _run(rsa.restart_system_agent(MagicMock(), _human_caller()))

    assert seen == [replacement]


def test_restart_reports_the_skill_delivery_of_the_start(rsa, monkeypatch):
    """#2991: the same pair the agent start endpoint returns — a conflict on the
    system agent is reported, and only as names/statuses/codes."""
    monkeypatch.setattr(rsa, "get_agent_container", lambda name: _Container(status="running"))
    monkeypatch.setattr(rsa, "start_agent_internal", AsyncMock(return_value={
        "recreated": False, "skills_injection": "success",
        "skills_result": {"status": "success", "conflicts": ["ops"],
                          "results": {"ops": {"status": "conflict", "error": "name_conflict: /home/developer/x"}}},
    }))
    result = _run(rsa.restart_system_agent(MagicMock(), _human_caller()))
    assert result["skills_injection"] == "success"
    assert result["skills_result"]["conflicts"] == ["ops"]
    assert result["skills_result"]["skills"] == {"ops": {"status": "conflict", "code": "name_conflict"}}
    assert "/home/developer" not in str(result)


def test_restart_reports_unknown_rather_than_crashing_if_the_container_vanished(
    rsa, monkeypatch
):
    """Belt for the R1 window: if the replacement did not come up, the response
    must still return rather than AttributeError on a None handle."""
    calls = {"n": 0}

    def _get(name):
        calls["n"] += 1
        return _Container(status="running") if calls["n"] == 1 else None

    monkeypatch.setattr(rsa, "get_agent_container", _get)
    monkeypatch.setattr(
        rsa, "start_agent_internal", AsyncMock(return_value={"recreated": True})
    )

    result = _run(rsa.restart_system_agent(MagicMock(), _human_caller()))

    assert result["status"] == "unknown"


@pytest.mark.parametrize(
    "state,label", [("match", "current"), ("drift", "stale"), ("unknown", "unknown")]
)
def test_status_reports_the_three_state_base_image(rsa, monkeypatch, state, label):
    """T-C #9. An ENUM only — never image ids or digests (the `/health
    clone_status` contract, #1439)."""
    monkeypatch.setattr(rsa, "get_agent_container", lambda name: _Container("running"))
    monkeypatch.setattr(rsa, "check_base_image_state", AsyncMock(return_value=state))
    monkeypatch.setattr(rsa, "agent_httpx_client", MagicMock(side_effect=RuntimeError()))

    result = _run(rsa.get_system_agent_status(MagicMock(), MagicMock()))

    assert result["base_image_state"] == label
    assert "sha256:" not in repr(result)


def test_status_omits_base_image_state_when_the_container_is_stopped(rsa, monkeypatch):
    """A stopped container adopts on its next start, so reporting staleness for
    it would be advice about a state that is about to be fixed."""
    monkeypatch.setattr(rsa, "get_agent_container", lambda name: _Container("exited"))
    monkeypatch.setattr(rsa, "check_base_image_state", AsyncMock(return_value="drift"))

    result = _run(rsa.get_system_agent_status(MagicMock(), MagicMock()))

    assert "base_image_state" not in result
    rsa.check_base_image_state.assert_not_awaited()


def test_reinitialize_deliberately_does_not_adopt():
    """Documented non-goal: /reinitialize is already an explicit stop and carries
    zero incremental AC coverage; its four-site handle rebinding was the
    highest-risk edit considered and was cut."""
    src = (_BACKEND / "routers" / "system_agent.py").read_text()
    tree = ast.parse(src)
    fn = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "reinitialize_system_agent"
    )
    body = ast.get_source_segment(src, fn)
    assert "start_agent_internal" not in body


# ===========================================================================
# T-D — source pins
# ===========================================================================


def _ensure_deployed_source() -> str:
    """The source of ``ensure_deployed`` ONLY — AST-sliced, so a match elsewhere
    in the module cannot satisfy a guard meant to pin this function."""
    text = _SYSTEM_AGENT_SERVICE.read_text()
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "ensure_deployed"
        ):
            return ast.get_source_segment(text, node)
    pytest.fail("ensure_deployed not found")


def _running_branch_source() -> str:
    """The RUNNING branch of ``ensure_deployed``, sliced between two named
    anchors rather than searched as a substring: a bare whole-function search
    passes on any refactor that merely relocates the call."""
    src = _ensure_deployed_source()
    start = src.index('if container.status == "running":')
    end = src.index("# #1816 — STOPPED", start)
    return src[start:end]


def test_the_running_branch_contains_no_recreate_or_removal(monkeypatch):
    """AC2 as a source invariant. The read-only branch must never grow a
    container-replacing call."""
    branch = _running_branch_source()
    for forbidden in (
        "recreate_container_with_updated_config",
        "start_agent_internal(",
        "container_remove",
        "container_stop",
        "containers_run",
    ):
        assert forbidden not in branch, (
            f"{forbidden} appeared in ensure_deployed's READ-ONLY running branch "
            "— a running trinity-system must never be replaced (#1816 AC2)"
        )


def test_the_running_branch_evaluates_the_shared_predicate():
    assert "check_base_image_state(" in _running_branch_source()


def test_no_hand_rolled_image_comparison_in_the_system_agent_service():
    """AC3: the adoption path REUSES the #1809 predicate. One comparison, one
    place — a forked compare is exactly how the two paths drift apart again."""
    src = _SYSTEM_AGENT_SERVICE.read_text()
    assert "from services.agent_service.helpers import check_base_image_state" in src
    assert "image_get(" not in src, "no direct image lookup — use the shared predicate"
    assert '.attrs.get("Image")' not in src
    assert ".attrs.get('Image')" not in src


def test_the_stopped_branch_delegates_to_the_shared_lifecycle():
    src = _ensure_deployed_source()
    stopped = src[src.index("# #1816 — STOPPED") :]
    assert "start_agent_internal(SYSTEM_AGENT_NAME)" in stopped


def test_the_alert_prefix_is_registered_in_the_reserved_guard():
    """#1632: an unregistered prefix lets an agent pre-create — and, via
    create_item's on_conflict_do_nothing, silently suppress — the alarm raised
    about it."""
    import services.operator_queue_service as oq
    import services.system_agent_service as sas

    assert sas.BASE_IMAGE_STALE_ALERT_PREFIX in oq._RESERVED_ID_PREFIXES


def test_the_router_surfaces_recreate_deferred():
    """#1809's own learning: `start_agent_endpoint` rebuilds a fresh dict from a
    whitelist, so a field added to `start_agent_internal`'s return value alone
    dies at the router."""
    src = (_BACKEND / "routers" / "agents.py").read_text()
    assert '"recreate_deferred": result.get("recreate_deferred")' in src


# ---------------------------------------------------------------------------
# Review follow-ups: the orchestrator must not be rebuilt by the generic
# recovery path, and the start-failure alarm must not carry raw secrets.
# ---------------------------------------------------------------------------


def test_recovery_rebuild_refuses_the_system_agent(lifecycle):
    """`recreate_missing_container` reconstructs a REGULAR agent: it deactivates
    the existing **system-scoped** MCP key and mints an *agent-scoped* one in its
    place (plaintext unrecoverable ⇒ irreversible), drops `trinity.is-system` and
    the `/template` bind, and arms the scope-403 `TRINITY_BACKEND_URL` heartbeat.
    (#2541 removed `unless-stopped` from that list — the rebuild shares the tail
    that now bakes it. Every other reason stands, so the fence does not move.)

    #1816 newly exposed it: both `ensure_deployed`'s stopped branch and
    `POST /api/system-agent/restart` now delegate to `start_agent_internal`,
    whose container lookup can come back None while a concurrent `--workers N`
    boot is mid-recreate. Fail closed — `ensure_deployed`'s create branch is the
    correct rebuild path.
    """
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _run(lifecycle.recreate_missing_container("trinity-system"))
    assert exc.value.status_code == 409
    assert "ensure_deployed" in exc.value.detail


def test_recovery_rebuild_gets_unless_stopped_too(monkeypatch):
    """#2541 — the third broken path, closed for free by the unconditional bake.

    `recreate_missing_container` (#1559 soft-delete recovery) passed NO restart
    policy to the shared tail, so every recovery rebuild produced `restart=no` —
    even for an agent that had `unless-stopped`. Nothing pinned that, because
    #1816 only ever looked at the config-recreate caller.
    """
    import services.agent_service.lifecycle as mod

    captured = {}

    async def _fake_run(image, **kwargs):
        captured["image"] = image
        captured.update(kwargs)
        return _Container()

    monkeypatch.setattr(mod, "containers_run", _fake_run)
    fake_db = MagicMock()
    fake_db.get_shared_folder_config.return_value = None
    fake_db.get_file_sharing_enabled.return_value = False
    monkeypatch.setattr(mod, "db", fake_db)

    _run(
        mod._provision_folders_and_run_agent_container(
            "recovered",
            image="trinity-agent-base:latest",
            env_vars={},
            labels={},
            base_volumes={},
            ssh_port=2222,
            cpu="2",
            memory="4g",
            full_capabilities=False,
        )
    )

    assert captured["restart_policy"] == {"Name": "unless-stopped"}


def test_the_recovery_rebuild_passes_no_restart_policy_of_its_own():
    """...and it must stay that way: the tail owns the policy now (#2541).

    Structural, because the caller-side omission is the point — a re-added
    `restart_policy=` argument there would be a second authority over the same
    property, which is the shape #2541 deleted. Checked over the AST rather than
    the source text so the function's own docstring, which explains what #2541
    removed from the fence's reason list, cannot trip it.
    """
    import ast
    import inspect
    import textwrap
    import services.agent_service.lifecycle as mod

    tree = ast.parse(
        textwrap.dedent(inspect.getsource(mod.recreate_missing_container))
    )
    passed = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "restart_policy"
    ]
    assert not passed, (
        "recreate_missing_container must not pass a restart policy — the shared "
        f"tail bakes AGENT_RESTART_POLICY for every caller (#2541). Lines: {passed}"
    )


def test_start_of_a_container_less_system_agent_never_downgrades_it(lifecycle, monkeypatch):
    """End-to-end shape of the guard: the refusal propagates out of
    `start_agent_internal` instead of silently provisioning a degraded
    orchestrator."""
    from fastapi import HTTPException

    monkeypatch.setattr(lifecycle, "get_agent_container", lambda name: None)
    monkeypatch.setattr(lifecycle.db, "get_agent_owner", lambda name: {"owner_username": "admin"})

    with pytest.raises(HTTPException) as exc:
        _run(lifecycle.start_agent_internal("trinity-system"))
    assert exc.value.status_code == 409


def test_start_failure_alarm_sanitizes_the_interpolated_reason(sas, monkeypatch):
    """`reason` is an arbitrary exception string and lands in
    `operator_queue.question` — durable, operator-visible state. Canary G-04's
    rule: the emit chokepoint sanitizes."""
    created = _record_observations(monkeypatch)

    sas.SystemAgentService()._emit_start_failed_alert(
        "docker refused: token=sk-ant-api03-DEADBEEFDEADBEEFDEADBEEFDEADBEEF"
    )

    assert len(created) == 1
    blob = created[0]["question"] + str(created[0]["context"])
    assert "sk-ant-api03-DEADBEEFDEADBEEFDEADBEEFDEADBEEF" not in blob
    assert "docker refused" in created[0]["question"], "sanitizing must not eat the diagnosis"


def test_the_alarm_cooldown_uses_a_monotonic_clock(sas):
    """A wall-clock cursor (`datetime.utcnow()`) lets an NTP step skip or extend
    the cooldown, and `utcnow()` is deprecated. `time.monotonic()` is the right
    primitive for an elapsed-time gate."""
    src = _SYSTEM_AGENT_SERVICE.read_text()
    assert "time.monotonic()" in src
    assert "datetime.utcnow(" not in src
    assert "from datetime import" not in src


def test_the_destructive_system_agent_endpoints_are_human_only():
    """`assert_admin` rejects CONNECTOR principals, not AGENT ones, and
    `get_current_user` hands an agent-scoped MCP key its owner's role — so on a
    default admin-owned install any non-ephemeral agent's TRINITY_MCP_API_KEY
    passes it. #1816 turns `/restart` into a container REPLACEMENT, so the gate
    has to be human-only (trinity-ops-agent#232 precedent)."""
    src = (_BACKEND / "routers" / "system_agent.py").read_text()
    tree = ast.parse(src)
    guarded = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and "reject_agent_principal" in ast.dump(node)
    }
    assert {"restart_system_agent", "reinitialize_system_agent"} <= guarded


def test_start_failure_alarm_is_deduped_across_processes(sas, monkeypatch):
    """A per-process cursor cannot bound this alarm: a crash-looping backend
    re-emits from a FRESH process every time. #3246: the platform alert seam
    keys it by subject, so every process's reading lands on the ONE pending
    row (the bucketed id it replaced only collapsed a burst within a bucket).
    """
    from database import db as real_db
    from services import operator_resume_service
    monkeypatch.setattr(operator_resume_service, "spawn_on_loop", lambda factory: None)
    for row in real_db.list_operator_queue_items(agent_name="trinity-system", status="pending"):
        real_db.end_operator_queue_items_by_platform([row["id"]], reason="superseded")

    # Two emissions from two distinct service instances — the cross-process case.
    sas.SystemAgentService()._emit_start_failed_alert("network missing")
    sas.SystemAgentService()._emit_start_failed_alert("network missing")

    rows = [r for r in real_db.list_operator_queue_items(agent_name="trinity-system", status="pending")
            if r["subject"] == "system_agent_start_failed:trinity-system"]
    assert len(rows) == 1, "both readings land on one pending row"
    assert rows[0]["context"]["seen_count"] == 2
    assert rows[0]["request_id"].startswith(sas.BASE_IMAGE_STALE_ALERT_PREFIX + "start-")


def test_start_failure_alarm_bucket_re_arms():
    """Deliberately a bucket, not a fixed id: a fixed id wedges shut forever once
    Clear All flips the row to `cancelled` (the conflict target ignores status,
    #1644)."""
    import services.system_agent_service as mod

    assert mod.START_FAILED_ALERT_BUCKET_SECONDS > 0
    assert mod.START_FAILED_ALERT_BUCKET_SECONDS <= 6 * 60 * 60
