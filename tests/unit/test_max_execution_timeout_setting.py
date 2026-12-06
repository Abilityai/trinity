"""Unit tests for the fleet-wide max execution timeout setting.

The getter is tested in isolation from the settings DB (`get_setting` is
monkeypatched), like the max_parallel_tasks ceiling tests.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def ss():
    from services import settings_service as _ss
    return _ss


def _patch_raw(monkeypatch, ss, value):
    monkeypatch.setattr(ss.settings_service, "get_setting", lambda *_a, **_kw: value)


class TestMaxExecutionTimeoutGetter:
    def test_absent_keeps_the_two_hour_default(self, ss, monkeypatch):
        _patch_raw(monkeypatch, ss, None)
        assert ss.get_max_execution_timeout() == 7200

    def test_raised_value_is_honoured(self, ss, monkeypatch):
        _patch_raw(monkeypatch, ss, "86400")
        assert ss.get_max_execution_timeout() == 86400

    def test_garbage_falls_back_to_default(self, ss, monkeypatch):
        _patch_raw(monkeypatch, ss, "soon")
        assert ss.get_max_execution_timeout() == ss.MAX_EXECUTION_TIMEOUT_DEFAULT

    def test_read_failure_falls_back_to_default(self, ss, monkeypatch):
        def _boom(*_a, **_kw):
            raise RuntimeError("db down")
        monkeypatch.setattr(ss.settings_service, "get_setting", _boom)
        assert ss.get_max_execution_timeout() == ss.MAX_EXECUTION_TIMEOUT_DEFAULT

    def test_below_min_clamps_to_min(self, ss, monkeypatch):
        _patch_raw(monkeypatch, ss, "0")
        assert ss.get_max_execution_timeout() == ss.MAX_EXECUTION_TIMEOUT_MIN

    def test_above_max_clamps_to_seven_days(self, ss, monkeypatch):
        _patch_raw(monkeypatch, ss, "99999999")
        assert ss.get_max_execution_timeout() == 604_800


def _user(username, role="user"):
    from models import User
    return User(id=0, username=username, role=role, email=f"{username}@example.com")


class TestSetExecutionTimeoutFloorOnly:
    """The DB layer keeps only the 60 s floor: the router enforces the ceiling,
    so a hard 7200 here would refuse a value an admin's raised ceiling allows."""

    def _agent(self):
        import uuid
        from database import db
        from db_models import UserCreate
        owner = f"owner-{uuid.uuid4().hex[:8]}"
        db.create_user(UserCreate(username=owner, role="user", email=f"{owner}@example.com", name="Owner"))
        agent = f"agent-{uuid.uuid4().hex[:8]}"
        assert db.register_agent_owner(agent, owner)
        return db, agent

    def test_a_value_above_two_hours_is_stored(self):
        db, agent = self._agent()
        assert db.set_execution_timeout(agent, 14400) is True
        assert db.get_execution_timeout(agent) == 14400

    def test_the_floor_still_refuses_under_a_minute(self):
        db, agent = self._agent()
        assert db.set_execution_timeout(agent, 59) is False


class TestInflightBoundCoversStoredTimeouts:
    """A lowered ceiling must not shrink the watchdog bound under a run whose
    stored per-agent timeout is still above it."""

    def _setup(self, monkeypatch, ceiling, stored):
        from services import agent_call_limiter as lim
        from services import settings_service as ss
        import database
        monkeypatch.setattr(ss, "get_max_execution_timeout", lambda: ceiling)
        monkeypatch.setattr(lim, "BACKEND_AGENT_CALL_QUEUE_TIMEOUT_S", 100)
        monkeypatch.setattr(database.db, "get_all_execution_timeouts", lambda: stored)
        return lim

    def test_stored_timeout_above_ceiling_widens_bound(self, monkeypatch):
        lim = self._setup(monkeypatch, 3600, {"a": 3600, "b": 14400})
        assert lim.inflight_max_age_seconds() == 100 + 14400 + 60 + lim.INFLIGHT_DEADLINE_SLACK_SECONDS

    def test_ceiling_wins_when_larger(self, monkeypatch):
        lim = self._setup(monkeypatch, 7200, {"a": 3600})
        assert lim.inflight_max_age_seconds() == 100 + 7200 + 60 + lim.INFLIGHT_DEADLINE_SLACK_SECONDS

    def test_db_read_failure_falls_back_to_ceiling(self, monkeypatch):
        lim = self._setup(monkeypatch, 7200, {})
        import database

        def _boom():
            raise RuntimeError("db down")
        monkeypatch.setattr(database.db, "get_all_execution_timeouts", _boom)
        assert lim.inflight_max_age_seconds() == 100 + 7200 + 60 + lim.INFLIGHT_DEADLINE_SLACK_SECONDS


class TestCeilingEndpoints:
    """GET/PUT /api/settings/max-execution-timeout: admin only, range-checked,
    audited."""

    @pytest.fixture
    def defaults(self, monkeypatch):
        from unittest.mock import AsyncMock
        from routers.settings import agent_defaults as mod
        stored = {}
        monkeypatch.setattr(mod.db, "set_setting", lambda k, v: stored.__setitem__(k, v))
        monkeypatch.setattr(mod, "get_max_execution_timeout",
                            lambda: int(stored.get(mod.MAX_EXECUTION_TIMEOUT_KEY, 7200)))
        audit = AsyncMock()
        monkeypatch.setattr(mod.platform_audit_service, "log", audit)
        return mod, stored, audit

    @staticmethod
    def _request():
        from types import SimpleNamespace
        return SimpleNamespace(client=None, scope={"path": "/api/settings/max-execution-timeout"},
                               state=SimpleNamespace())

    def test_a_non_admin_can_neither_read_nor_set_it(self, defaults):
        import asyncio
        from fastapi import HTTPException
        from models import MaxExecutionTimeoutUpdate
        mod, stored, audit = defaults
        user = _user("plain")
        with pytest.raises(HTTPException) as get_err:
            asyncio.run(mod.get_max_execution_timeout_setting(self._request(), user))
        with pytest.raises(HTTPException) as put_err:
            asyncio.run(mod.update_max_execution_timeout_setting(
                MaxExecutionTimeoutUpdate(value=86400), self._request(), user))
        assert get_err.value.status_code == put_err.value.status_code == 403
        assert stored == {} and not audit.called

    @pytest.mark.parametrize("value", [59, 604_801, 0, -1])
    def test_an_out_of_range_value_is_a_400_and_nothing_is_stored(self, defaults, value):
        import asyncio
        from fastapi import HTTPException
        from models import MaxExecutionTimeoutUpdate
        mod, stored, audit = defaults
        with pytest.raises(HTTPException) as err:
            asyncio.run(mod.update_max_execution_timeout_setting(
                MaxExecutionTimeoutUpdate(value=value), self._request(), _user("root", "admin")))
        assert err.value.status_code == 400
        assert stored == {} and not audit.called

    def test_an_admin_sets_it_and_the_change_is_audited(self, defaults):
        import asyncio
        from models import MaxExecutionTimeoutUpdate
        mod, stored, audit = defaults
        body = asyncio.run(mod.update_max_execution_timeout_setting(
            MaxExecutionTimeoutUpdate(value=86400), self._request(), _user("root", "admin")))
        assert stored == {mod.MAX_EXECUTION_TIMEOUT_KEY: "86400"}
        assert body["value"] == 86400 and body["default"] == 7200 and body["max"] == 604_800
        assert audit.await_args.kwargs["details"]["value"] == 86400

    def test_the_generic_settings_put_refuses_the_key(self, monkeypatch):
        import asyncio
        from fastapi import HTTPException
        from routers.settings import generic
        from services.settings_service import MAX_EXECUTION_TIMEOUT_KEY
        from types import SimpleNamespace
        stored = {}
        monkeypatch.setattr(generic.db, "set_setting", lambda k, v: stored.__setitem__(k, v))
        with pytest.raises(HTTPException) as err:
            asyncio.run(generic.update_setting(
                key=MAX_EXECUTION_TIMEOUT_KEY,
                body=generic.SystemSettingUpdate(value="999999999"),
                request=SimpleNamespace(client=None, scope={"path": "/"}, state=SimpleNamespace()),
                current_user=_user("root", "admin"),
            ))
        assert stored == {}
        assert err.value.status_code == 422


class TestPerAgentTimeoutHonoursTheCeiling:
    """PUT /api/agents/{name}/timeout accepts up to the ceiling, not a fixed 7200."""

    @pytest.fixture
    def config(self, monkeypatch):
        from routers import agent_config as mod
        import services.settings_service as ss
        saved = {}
        monkeypatch.setattr(mod, "assert_agent_owner", lambda *a, **k: None)
        monkeypatch.setattr(mod, "get_agent_container", lambda name: object())
        monkeypatch.setattr(mod.db, "find_active_schedules_exceeding_timeout", lambda a, t: [])
        monkeypatch.setattr(mod.db, "set_execution_timeout",
                            lambda a, t: saved.__setitem__(a, t) or True)
        ceiling = {"value": 7200}
        monkeypatch.setattr(ss, "get_max_execution_timeout", lambda: ceiling["value"])
        return mod, saved, ceiling

    def _put(self, mod, seconds):
        import asyncio
        return asyncio.run(mod.set_agent_timeout(
            agent_name="a", body={"execution_timeout_seconds": seconds},
            current_user=_user("owner")))

    def test_over_the_default_ceiling_is_refused(self, config):
        from fastapi import HTTPException
        mod, saved, _ = config
        with pytest.raises(HTTPException) as err:
            self._put(mod, 14400)
        assert err.value.status_code == 400 and "7200" in str(err.value.detail)
        assert saved == {}

    def test_a_raised_ceiling_admits_a_longer_timeout(self, config):
        mod, saved, ceiling = config
        ceiling["value"] = 86400
        assert self._put(mod, 14400)["execution_timeout_seconds"] == 14400
        assert saved == {"a": 14400}

    @pytest.mark.parametrize("bad", [59, True, "3600", 3600.5])
    def test_a_bad_value_is_still_refused(self, config, bad):
        from fastapi import HTTPException
        mod, saved, ceiling = config
        ceiling["value"] = 86400
        with pytest.raises(HTTPException) as err:
            self._put(mod, bad)
        assert err.value.status_code == 400 and saved == {}
