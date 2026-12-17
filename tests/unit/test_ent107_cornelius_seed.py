"""
Unit tests for the Cornelius first-run seeder (ent#107).

Covers the orchestration invariants surfaced by the autoplan review:
  * first-run gating via the durable `cornelius_seeded` flag (a deleted Cornelius
    is never resurrected)
  * fresh-install scoping (an established fleet with existing agents is skipped +
    flag-converged, never surprised by a heavy container on upgrade)
  * owner-must-exist deferral (pre-setup boot: skip WITHOUT burning the flag)
  * Docker-unavailable skip
  * Brain Orb flag defaulted ON, existence-guarded (never clobbers an admin OFF)
  * 409-on-exists convergence (race backstop) vs. generic-failure retry, and
    (#1790) the distinction between a 409 that means "the agent is there" and a
    409 that means "creation was blocked" — only the former may burn the flag
  * the `--workers 2` Redis SETNX provisioning lock (held → skip; Redis down →
    fail-open)
  * `_provision` builds a `github:Abilityai/cornelius` create with request=None,
    source_mode left at its default True (#1656 — the tokenless public-clone path
    of trinity-enterprise#123 rejects a non-source-mode request)
  * a real-DB smoke of `db.count_non_system_agents()` — defends the facade-
    delegation pitfall (learnings 2026-07-04) that a wholesale-mocked test misses

True unit tests: no Docker, no running backend. `create_agent_internal` and the
`db`/redis/docker seams are patched.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.cornelius_agent_service as cas
from services.cornelius_agent_service import cornelius_agent_service as svc

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent695_lua`
import _ent695_lua as lua  # noqa: E402


class _FakeSettings:
    """In-memory stand-in for the system_settings KV store."""

    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def get(self, key, default=None):
        return self.store.get(key, default)

    def set(self, key, value):
        self.store[key] = value


@pytest.fixture
def env(monkeypatch):
    """Default: a fresh, set-up install — Docker up, admin present, zero agents,
    Redis down (lock fail-open), and `_provision` stubbed to a no-op success.
    Individual tests override handles as needed."""
    settings = _FakeSettings()
    monkeypatch.setattr(cas.db, "get_setting_value", settings.get)
    monkeypatch.setattr(cas.db, "set_setting", settings.set)
    monkeypatch.setattr(cas.db, "count_non_system_agents", lambda: 0)
    monkeypatch.setattr(
        cas.db, "get_user_by_username",
        lambda u: {"id": 1, "username": "admin", "email": "a@example.com", "role": "admin"},
    )
    monkeypatch.setattr("services.docker_service.get_docker_client", lambda _c=object(): _c)        # Docker available
    monkeypatch.setattr(cas, "get_breaker_redis", lambda: None)  # lock fail-open
    provision = AsyncMock()
    monkeypatch.setattr(svc, "_provision", provision)
    return types.SimpleNamespace(settings=settings, provision=provision, monkeypatch=monkeypatch)


def _run():
    return asyncio.run(svc.ensure_seeded())


def test_seeds_on_fresh_install(env):
    result = _run()
    env.provision.assert_awaited_once()
    assert env.settings.get("cornelius_seeded") == "true"
    assert env.settings.get("brain_orb_enabled") == "true"   # defaulted ON
    assert result["action"] == "created"


def test_noop_when_already_seeded(env):
    env.settings.set("cornelius_seeded", "true")
    result = _run()
    env.provision.assert_not_awaited()
    assert result["action"] == "none"


def test_skip_when_existing_agents_and_converge_flag(env):
    """An established fleet (non-system agents present) is NOT provisioned, and the
    flag is set so we stop re-checking every boot — but the orb flag is left alone."""
    env.monkeypatch.setattr(cas.db, "count_non_system_agents", lambda: 3)
    result = _run()
    env.provision.assert_not_awaited()
    assert env.settings.get("cornelius_seeded") == "true"
    assert env.settings.get("brain_orb_enabled") is None      # not enabled on an established fleet
    assert result["action"] == "skipped_not_fresh"


def test_defer_when_no_admin_does_not_burn_flag(env):
    """Pre-setup boot: admin row absent. Must skip WITHOUT setting the flag so a
    later trigger/boot retries."""
    env.monkeypatch.setattr(cas.db, "get_user_by_username", lambda u: None)
    result = _run()
    env.provision.assert_not_awaited()
    assert env.settings.get("cornelius_seeded") is None       # flag NOT burned
    assert result["action"] == "deferred"


def test_skip_when_docker_unavailable(env):
    env.monkeypatch.setattr("services.docker_service.get_docker_client", lambda _c=None: _c)
    result = _run()
    env.provision.assert_not_awaited()
    assert env.settings.get("cornelius_seeded") is None
    assert result["action"] == "docker_unavailable"


def test_brain_orb_flag_not_clobbered_when_admin_disabled(env):
    """A fresh install where an admin has explicitly set brain_orb_enabled=false
    (e.g. via env-seeded settings) must NOT be overridden by the seed."""
    env.settings.set("brain_orb_enabled", "false")
    _run()
    env.provision.assert_awaited_once()
    assert env.settings.get("brain_orb_enabled") == "false"    # preserved
    assert env.settings.get("cornelius_seeded") == "true"


def _conflict(status_code=409):
    exc = type("FakeHTTPException", (Exception,), {})()
    exc.status_code = status_code
    return exc


def _set_presence(env, present):
    """Patch the create path's own claim predicate — the seam the seeder probes
    to tell a real "already exists" 409 from a blocked-creation 409 (#1790)."""
    import services.agent_service.crud as crud

    env.monkeypatch.setattr(crud, "agent_name_is_taken", lambda name: present)


def test_409_on_exists_is_treated_as_seeded(env):
    """A concurrent worker (or prior partial run) already created the agent →
    create raises 409 AND the name is claimed → converge the flag instead of
    erroring/retrying forever."""
    _set_presence(env, True)
    env.provision.side_effect = _conflict()
    result = _run()
    assert env.settings.get("cornelius_seeded") == "true"
    assert env.settings.get("brain_orb_enabled") == "true"
    assert result["action"] == "already_exists"


def test_409_with_no_agent_does_not_burn_flag(env):
    """#1790 regression. The create path raises 409 for conditions where nothing
    was created — the classic one being a leftover unclaimed
    `agent-cornelius-workspace` after `docker compose down -v` (#1667). Marking
    seeded there is unrecoverable: the flag suppresses every later attempt, so the
    install stays Cornelius-less forever while reporting success. The flag must
    stay unset so the next boot retries."""
    _set_presence(env, False)
    env.provision.side_effect = _conflict()
    result = _run()
    assert env.settings.get("cornelius_seeded") is None       # flag NOT burned
    assert env.settings.get("brain_orb_enabled") is None      # nothing converged
    assert result["action"] == "create_blocked"
    assert result["status"] == "error"


def test_409_presence_probe_failure_fails_toward_retry(env):
    """The probe itself blowing up must not converge the flag. The two errors are
    not symmetric: a wrong "absent" costs one redundant create attempt, a wrong
    "present" is unrecoverable without hand-editing system_settings."""
    import services.agent_service.crud as crud

    def _boom(name):
        raise RuntimeError("db down")

    env.monkeypatch.setattr(crud, "agent_name_is_taken", _boom)
    env.provision.side_effect = _conflict()
    result = _run()
    assert env.settings.get("cornelius_seeded") is None
    assert result["action"] == "create_blocked"


def test_presence_probe_reads_every_claim_source(monkeypatch):
    """The seeder must not re-derive its own notion of "exists" — it reuses the
    create path's predicate, so a claim source added there (live row, soft-deleted
    row, container-only leftover) is honoured here for free."""
    import services.agent_service.crud as crud

    sources = ["get_agent_by_name", "get_agent_owner", "is_agent_name_reserved"]
    for claimed_by in sources:
        monkeypatch.setattr(crud, "get_agent_by_name", lambda n: None)
        monkeypatch.setattr(crud.db, "get_agent_owner", lambda n: None)
        monkeypatch.setattr(crud.db, "is_agent_name_reserved", lambda n: False)
        target = crud if claimed_by == "get_agent_by_name" else crud.db
        monkeypatch.setattr(target, claimed_by, lambda n: {"agent_name": "cornelius"})
        assert crud.agent_name_is_taken("cornelius") is True, claimed_by

    # Nothing claims it → free.
    monkeypatch.setattr(crud, "get_agent_by_name", lambda n: None)
    monkeypatch.setattr(crud.db, "get_agent_owner", lambda n: None)
    monkeypatch.setattr(crud.db, "is_agent_name_reserved", lambda n: False)
    assert crud.agent_name_is_taken("cornelius") is False


def test_generic_provision_failure_does_not_burn_flag(env):
    """A real provisioning failure must leave the flag unset so the next trigger
    retries — and must never raise out of ensure_seeded."""
    env.provision.side_effect = RuntimeError("docker boom")
    result = _run()
    assert env.settings.get("cornelius_seeded") is None
    assert result["action"] == "create_failed"
    assert result["status"] == "error"


def _store_backed_redis():
    """A MagicMock Redis honouring SETNX + GET + DELETE against a real dict
    so the #1920 compare-and-delete release (SingleFlightLock.release_if_owned)
    can match the internally-minted token. A bare MagicMock returns a fresh
    MagicMock on GET (never == the token), which would wrongly read as 'not our
    lock' and skip the DELETE."""
    redis = MagicMock()
    store = {}

    def _set(key, val, nx=None, ex=None):
        if nx and key in store:
            return None  # SETNX loses on an already-held key
        store[key] = val
        return True

    redis.set.side_effect = _set
    redis.get.side_effect = lambda key: store.get(key)
    redis.delete.side_effect = lambda key: store.pop(key, None)
    redis.store = store
    # trinity#4028: the lock renews/releases through a Lua script; this one
    # EXECUTES the production script text against the same dict.
    redis.scripts = []
    redis.register_script.side_effect = lua.dict_register_script(store, log=redis.scripts)
    return redis


def test_provision_lock_held_skips(env):
    """Another worker holds the SETNX lock (set(nx=True) → falsy) → skip, no
    provision, flag untouched."""
    redis = MagicMock()
    redis.set.return_value = None      # nx failed — lock already held
    env.monkeypatch.setattr(cas, "get_breaker_redis", lambda: redis)
    result = _run()
    env.provision.assert_not_awaited()
    assert env.settings.get("cornelius_seeded") is None
    assert result["action"] == "skipped_locked"


def test_provision_lock_acquired_and_released(env):
    """#1920: lock winner provisions and releases via an ownership-checked
    compare-and-delete against the minted token, not a tokenless delete."""
    redis = _store_backed_redis()
    env.monkeypatch.setattr(cas, "get_breaker_redis", lambda: redis)
    result = _run()
    env.provision.assert_awaited_once()
    redis.set.assert_called_once()
    _, kwargs = redis.set.call_args
    assert kwargs.get("nx") is True and kwargs.get("ex")  # SETNX with a TTL
    # The SETNX stored a real uuid token; the release script matched it and deleted.
    assert redis.scripts == [("release", cas._PROVISION_LOCK_KEY)]
    assert redis.store.get(cas._PROVISION_LOCK_KEY) is None  # lock free again
    assert result["action"] == "created"


def test_provision_release_never_deletes_a_successor_lock(env):
    """THE #1920 property for cornelius (a verbatim twin of system_seed's bug):
    worker A's TTL lapses, worker B acquires a FRESH lock, A finishes and
    releases -- A's compare-and-delete must leave B's live lock intact. The
    pre-#1920 tokenless delete removed it."""
    redis = _store_backed_redis()
    env.monkeypatch.setattr(cas, "get_breaker_redis", lambda: redis)

    # A acquires (via the real _acquire_lock, minting A's token).
    lock_a = svc._acquire_lock()
    assert lock_a is not None

    # A's lease TTL-expires and worker B SETNX-acquires a fresh token.
    redis.store[cas._PROVISION_LOCK_KEY] = "worker-B-token"

    # A finishes and releases -- must NOT touch B's live lock.
    svc._release_lock(lock_a)
    redis.delete.assert_not_called()
    assert redis.store[cas._PROVISION_LOCK_KEY] == "worker-B-token"


def test_provision_lock_fails_open_when_redis_down(env):
    """Redis unreachable (client None) -> the lock fails open (sole worker) and
    the provision still runs; release is a safe no-op."""
    env.monkeypatch.setattr(cas, "get_breaker_redis", lambda: None)
    result = _run()
    env.provision.assert_awaited_once()
    assert result["action"] == "created"


def test_provision_builds_local_template_config(monkeypatch):
    """_provision must create from the bundled LOCAL template with request=None
    (no PAT / network path)."""
    captured = {}

    async def fake_create(
        config, current_user, request=None, allow_unforked_pull_only=False,
        memory_ceiling=None,
    ):
        captured["memory_ceiling"] = memory_ceiling
        captured["config"] = config
        captured["request"] = request
        captured["user"] = current_user
        captured["allow_unforked_pull_only"] = allow_unforked_pull_only
        return MagicMock()

    # The ROUTERS facade, not the service module: that is the door the seeder
    # takes, and the reason it takes it is that the facade injects `ws_manager`.
    # Patching the service module here would pass while the seeder quietly
    # stopped broadcasting.
    fake_router = types.ModuleType("routers.agents")
    fake_router.create_agent_internal = fake_create
    monkeypatch.setitem(sys.modules, "routers.agents", fake_router)

    admin = cas.User(id=1, username="admin", email="a@example.com", role="admin")
    asyncio.run(svc._provision(admin))

    assert captured["config"].template == "github:Abilityai/cornelius"
    assert captured["config"].name == "cornelius"
    # #1656: the tokenless public-repo clone (trinity-enterprise#123) is source-mode
    # only — `_gate_tokenless_request` 400s a non-source-mode request. The seeder
    # relies on the AgentConfig default rather than setting it, so pin the default.
    assert captured["config"].source_mode is True
    # The template declares `fork_to_own: required`, so the clone path 400s any
    # caller that does not fork — which the seeder, running at first boot with no
    # user and no token, structurally cannot. The door is pinned to the pull-only
    # shape above; pin the flag too, so removing it fails here rather than at a
    # fresh install nobody is watching.
    assert captured["allow_unforked_pull_only"] is True
    assert captured["request"] is None
    # ent#1416: the Brain keeps its template's 4g (a PDF intake peaked at 3.19 GB).
    assert captured["memory_ceiling"] == "4g"
    assert captured["user"].username == "admin"


def test_count_non_system_agents_real_db_facade():
    """Smoke the REAL db accessor through the DatabaseManager facade against the
    unit temp DB. Defends the facade-delegation pitfall (learnings 2026-07-04):
    a wholesale-mocked test would pass even if the facade delegation were missing.
    """
    from database import db as real_db
    n = real_db.count_non_system_agents()
    assert isinstance(n, int)
    assert n >= 0


# --- precomputed freshness verdict (trinity-enterprise#124) --------------------

def test_injected_fresh_true_skips_own_count(env):
    """The ent#124 orchestrator's verdict replaces the live count — sibling-
    seeded agents (the starter fleet) must not flip a fresh install to
    'not fresh' on a retry pass."""
    env.monkeypatch.setattr(
        cas.db, "count_non_system_agents",
        lambda: (_ for _ in ()).throw(AssertionError("must not count when verdict injected")),
    )

    result = asyncio.run(svc.ensure_seeded(fresh=True))

    env.provision.assert_awaited_once()
    assert result["action"] == "created"


def test_injected_fresh_false_converges_flag_without_provisioning(env):
    env.monkeypatch.setattr(cas.db, "count_non_system_agents", lambda: 0)

    result = asyncio.run(svc.ensure_seeded(fresh=False))

    env.provision.assert_not_awaited()
    assert env.settings.get("cornelius_seeded") == "true"
    assert result["action"] == "skipped_not_fresh"


def test_fresh_none_preserves_legacy_count_path(env):
    env.monkeypatch.setattr(cas.db, "count_non_system_agents", lambda: 3)

    result = asyncio.run(svc.ensure_seeded(fresh=None))

    env.provision.assert_not_awaited()
    assert env.settings.get("cornelius_seeded") == "true"
    assert result["action"] == "skipped_not_fresh"


def test_provision_goes_through_the_broadcasting_facade(monkeypatch):
    """The seeder must take the routers facade, which injects `ws_manager`.

    `crud._broadcast_agent_created` is a no-op without one, so the service door
    creates the agent and tells nobody — an already-open browser never learns
    Cornelius exists and the dashboard stays empty until something else refetches.
    `system_service._default_create_agent_fn` documents the same choice for the
    fleet seeder. Assert the door, not just the outcome: a test that patched the
    service module would pass while the broadcast silently stopped.
    """
    import inspect

    src = inspect.getsource(type(svc)._provision)
    assert "from routers.agents import create_agent_internal" in src
    assert "from services.agent_service.crud import create_agent_internal" not in src

    from routers.agents import create_agent_internal as facade

    # The facade must accept the seeder's door, or the call raises TypeError at
    # first boot — the one place nobody is watching.
    assert "allow_unforked_pull_only" in inspect.signature(facade).parameters
