"""#5017 — the default skills source follows the bundled pin AND gets synced to it.

trinity-enterprise#529's boot follow moves the untouched seeded default source
to a newer `DEFAULT_SKILL_SOURCE_REF` and resets its sync bookkeeping, on the
promise that "the next sync fetches the new tag". Nothing made that next sync
happen: the scheduled auto-sync loop is default-OFF, so on an upgraded install
the row read `ref: v0.5.0` while the checkout on disk stayed at v0.2.0. Every
skill added in between was missing from the listing and could not be assigned,
and the source reported `never` beside a ref that looked current
(abilityai/trinity-enterprise#1543 was this).

What the tests pin, each over real git (a file:// upstream with two annotated
release tags, the second adding a skill):

* **An upgrade across a pin move** — boot follows, then the start-up check
  syncs the moved source, with auto-sync OFF: the skill that exists only at the
  new tag is listed and assignable (the assign route's library check).
* **An install already stranded** by an earlier follow is synced at its next
  start.
* **The usual fleet re-inject rules** — the sweep runs when the commit moved and
  automatic re-inject is on, and not otherwise.
* **A fresh install** (empty data directory, the seeded source never cloned,
  0 skills) is synced by the same start-up check, with auto-sync OFF.
* **No network at boot** — the failed start-up sync reads `failed` with
  `sync_pending: true` and is retried with backoff on its own task until the
  upstream is back; `busy` is not a failure.
* **Honest status** — a source with no commit for its row's current target
  (never synced, or a checkout still on an earlier target) reads `pending`
  with `sync_pending: true`, through the public projection too.
* **Wiring** — `main.py` runs the check after the follow and before the loop.
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit

BUILTIN_URL = "github.com/abilityai/trinity-skills"


# =============================================================================
# Fixtures (the ent#529 harness: real SQLite schema, real seed, real git)
# =============================================================================

@pytest.fixture(autouse=True)
def _real_modules_not_stubs(monkeypatch):
    """Evict another module's import-time `sys.modules` stubs (#1898, #762)."""
    import importlib

    names = (
        "database",
        "utils.url_validation",
        "services.platform_audit_service",
        "services.skill_service",
        "services.skills_sync_service",
    )
    for name in names:
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, "__file__", None) is None:
            monkeypatch.delitem(sys.modules, name, raising=False)
    for name in names:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 — a genuinely broken import fails in the test
            pass
    yield


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> Path:
    from db.schema import init_schema

    path = tmp_path / "trinity.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    conn = sqlite3.connect(path)
    init_schema(conn.cursor(), conn)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def ops(db_path):
    from db.skill_sources import SkillSourcesOperations

    return SkillSourcesOperations()


class _Facade:
    """The slice of the `db` facade skill_service and the audit service use."""

    def __init__(self, ops):
        self._ops = ops
        self.audit_entries = []

    def list_skill_sources(self, enabled_only=False):
        return self._ops.list_sources(enabled_only)

    def get_skill_source(self, source_id):
        return self._ops.get_source(source_id)

    def get_default_skill_source(self):
        return self._ops.get_default_source()

    def record_skill_source_sync(self, source_id, **kwargs):
        return self._ops.record_sync(source_id, **kwargs)

    def follow_skill_source_pin(self, source_id, **kwargs):
        return self._ops.follow_bundled_pin(source_id, **kwargs)

    def get_setting_value(self, key, default=None):
        return default

    def set_setting(self, key, value):
        return None

    def delete_setting(self, key):
        return True

    def create_audit_entry(self, entry):
        self.audit_entries.append(entry)

    def create_audit_entry_chained(self, entry, compute_hash):  # pragma: no cover
        self.audit_entries.append(entry)


@pytest.fixture
def facade(ops, monkeypatch):
    import services.platform_audit_service as pas
    import services.skill_service as ss

    f = _Facade(ops)
    monkeypatch.setattr(ss, "db", f)
    monkeypatch.setattr(pas, "db", f)
    return f


@pytest.fixture
def pin(monkeypatch):
    import config

    monkeypatch.setattr(config, "DEFAULT_SKILL_SOURCE_URL", BUILTIN_URL)

    def _set(ref, url=None):
        monkeypatch.setattr(config, "DEFAULT_SKILL_SOURCE_REF", ref)
        if url is not None:
            monkeypatch.setattr(config, "DEFAULT_SKILL_SOURCE_URL", url)

    return _set


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


@pytest.fixture
def upstream(tmp_path) -> Path:
    """The catalog: v0.2.0 ships `alpha`; v0.5.0 adds `update-status`."""
    repo = tmp_path / "upstream"
    skill = repo / ".claude" / "skills" / "alpha"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: a\n---\na\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "v0.2.0")
    _git(repo, "tag", "-a", "v0.2.0", "-m", "v0.2.0")
    skill = repo / ".claude" / "skills" / "update-status"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: update-status\ndescription: s\n---\ns\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "v0.5.0")
    _git(repo, "tag", "-a", "v0.5.0", "-m", "v0.5.0")
    return repo


def _new_service(tmp_path, monkeypatch):
    """A SkillService over the shared clone root — a fresh one is a restart."""
    import services.skill_service as ss

    svc = ss.SkillService()
    svc.library_root = tmp_path / "clones"
    svc.library_path = tmp_path / "clones"
    monkeypatch.setattr(svc, "_normalized_url", lambda url: url, raising=False)
    return svc


@pytest.fixture
def service(facade, tmp_path, monkeypatch):
    import services.skill_service as ss

    monkeypatch.setattr(ss, "validate_skills_library_url", lambda u: u)
    monkeypatch.setattr(ss, "get_skills_library_url", lambda: None)
    monkeypatch.setattr(ss, "get_skills_library_branch", lambda: "main")
    return _new_service(tmp_path, monkeypatch)


def _seed(db_path: Path, ref: str, url: str) -> str:
    """Seed the default source through the REAL fresh-install seed."""
    import config
    import database as D

    old_url, old_ref = config.DEFAULT_SKILL_SOURCE_URL, config.DEFAULT_SKILL_SOURCE_REF
    config.DEFAULT_SKILL_SOURCE_URL, config.DEFAULT_SKILL_SOURCE_REF = BUILTIN_URL, ref
    try:
        conn = sqlite3.connect(db_path)
        D._seed_fresh_install_skill_source(conn.cursor(), conn)
        conn.close()
    finally:
        config.DEFAULT_SKILL_SOURCE_URL, config.DEFAULT_SKILL_SOURCE_REF = old_url, old_ref
    conn = sqlite3.connect(db_path)
    sid = conn.execute("SELECT id FROM skill_sources WHERE is_default = 1").fetchone()[0]
    conn.execute("UPDATE skill_sources SET url = ? WHERE id = ?", (url, sid))
    conn.commit()
    conn.close()
    return sid


def _row(db_path: Path, source_id: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    r = conn.execute("SELECT * FROM skill_sources WHERE id = ?", (source_id,)).fetchone()
    conn.close()
    return dict(r) if r else {}


def _tag_commit(upstream: Path, tag: str) -> str:
    return _git(upstream, "rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip()


def _names(svc) -> list:
    return sorted(s["name"] for s in svc.list_skills())


@pytest.fixture
def installed_on_old_pin(db_path, pin, service, upstream):
    """An install born on v0.2.0 and synced there — the long-lived test box."""
    url = f"file://{upstream}"
    sid = _seed(db_path, "v0.2.0", url)
    pin("v0.2.0", url=url)
    first = service.sync_library()
    assert first["success"] is True, first
    assert _names(service) == ["alpha"]
    return sid


def _follow():
    import services.skill_service as ss

    return asyncio.run(ss.follow_bundled_pin())


@pytest.fixture
def boot_check(service, monkeypatch):
    """The start-up check as `main.py` calls it, on this test's service, with
    the scheduled auto-sync OFF (the default) and re-inject switchable."""
    import services.skills_sync_service as sss

    cycle = sss.SkillsLibrarySyncService()
    monkeypatch.setattr(sss, "skill_service", service)
    monkeypatch.setattr(sss, "is_skills_auto_sync_enabled", lambda: False)
    state = {"reinject": False}
    monkeypatch.setattr(sss, "is_skills_auto_reinject_enabled", lambda: state["reinject"])
    monkeypatch.setattr(cycle, "_audit_sync", AsyncMock())
    sweep = AsyncMock(return_value={"agents_total": 0})
    monkeypatch.setattr(cycle, "run_fleet_reinject", sweep)

    def run(reinject=False):
        state["reinject"] = reinject
        return asyncio.run(cycle.sync_sources_behind())

    run.sweep = sweep
    run.cycle = cycle
    return run


# =============================================================================
# AC1 + AC3 — an upgrade across a pin move ends with the new tag's skills
# =============================================================================

class TestUpgradeAcrossAPinMove:
    def test_a_skill_only_at_the_new_tag_is_listed_and_assignable(
        self, db_path, pin, service, upstream, installed_on_old_pin, boot_check
    ):
        sid = installed_on_old_pin
        pin("v0.5.0")
        assert _follow() is not None

        boot_check()

        assert _names(service) == ["alpha", "update-status"]
        # The assign route's library check (`routers/skills.py`, 404 otherwise).
        assert service.get_skill("update-status") is not None
        row = _row(db_path, sid)
        assert row["ref"] == "v0.5.0"
        assert row["last_sync_status"] == "success"
        assert _tag_commit(upstream, "v0.5.0").startswith(row["last_commit_sha"])

    def test_an_install_stranded_by_an_earlier_follow_is_synced_at_its_next_start(
        self, db_path, pin, service, upstream, installed_on_old_pin, boot_check,
        tmp_path, monkeypatch,
    ):
        """The reported box: followed five weeks ago, never synced since."""
        sid = installed_on_old_pin
        pin("v0.5.0")
        _follow()
        stale = _new_service(tmp_path, monkeypatch)    # a restart, nothing synced
        assert _names(stale) == ["alpha"]
        assert service.get_skill("update-status") is None

        _follow()                                      # next boot: already on the pin
        boot_check()

        assert _names(_new_service(tmp_path, monkeypatch)) == ["alpha", "update-status"]
        assert _row(db_path, sid)["last_sync_status"] == "success"

    def test_the_fleet_is_reinjected_when_automatic_reinject_is_on(
        self, pin, upstream, installed_on_old_pin, boot_check
    ):
        pin("v0.5.0")
        _follow()

        boot_check(reinject=True)

        boot_check.sweep.assert_awaited_once()
        sha = boot_check.sweep.await_args.kwargs["commit_sha"]
        assert _tag_commit(upstream, "v0.5.0").startswith(sha)

    def test_no_sweep_when_automatic_reinject_is_off(
        self, pin, installed_on_old_pin, boot_check
    ):
        pin("v0.5.0")
        _follow()

        boot_check(reinject=False)

        boot_check.sweep.assert_not_awaited()

    def test_a_source_already_at_its_target_is_not_synced_again(
        self, service, installed_on_old_pin, boot_check, monkeypatch
    ):
        calls = []
        real = service.sync_library
        monkeypatch.setattr(service, "sync_library",
                            lambda *a, **k: calls.append(a) or real(*a, **k))

        boot_check(reinject=True)

        assert calls == []
        boot_check.sweep.assert_not_awaited()

    def test_never_raises(self, service, installed_on_old_pin, boot_check, monkeypatch):
        """It runs at boot in front of the auto-sync loop's start."""
        def boom(*a, **k):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(service, "sources_behind", boom)
        assert boot_check() == []


# =============================================================================
# AC2 — a checkout behind its row's ref is reported as such
# =============================================================================

class TestStatusSaysBehind:
    def _entry(self, service, sid):
        status = service.get_library_status()
        return next(s for s in status["sources"] if s["id"] == sid), status

    def test_a_followed_unsynced_source_reads_pending_not_never(
        self, pin, service, installed_on_old_pin
    ):
        sid = installed_on_old_pin
        pin("v0.5.0")
        _follow()

        entry, status = self._entry(service, sid)

        assert entry["ref"] == "v0.5.0"
        assert entry["sync_pending"] is True
        assert entry["last_sync_status"] == "pending"
        # The public projection (`GET /skills/library/status`) keeps the flag.
        from models import SkillsLibraryStatus

        public = SkillsLibraryStatus(**status).model_dump()
        src = next(s for s in public["sources"] if s["id"] == sid)
        assert (src["sync_pending"], src["last_sync_status"]) == (True, "pending")

    def test_after_the_sync_it_is_no_longer_pending(
        self, pin, service, installed_on_old_pin, boot_check
    ):
        sid = installed_on_old_pin
        pin("v0.5.0")
        _follow()
        boot_check()

        entry, _ = self._entry(service, sid)
        assert entry["sync_pending"] is False
        assert entry["last_sync_status"] == "success"

    def test_a_never_cloned_source_reads_pending_not_never(self, db_path, pin, service, upstream):
        """A fresh install's seeded source: nothing on disk, nothing synced, and
        the library lists no skills — that is a sync owed, not a resting state
        (the 2026-12-06 comment on #5017)."""
        sid = _seed(db_path, "v0.5.0", f"file://{upstream}")

        entry, _ = self._entry(service, sid)
        assert entry["cloned"] is False
        assert entry["sync_pending"] is True
        assert entry["last_sync_status"] == "pending"


# =============================================================================
# The fresh-install half — a source never synced is owed its first sync
# =============================================================================

class TestNeverSyncedSourceIsBehind:
    def test_the_seeded_default_on_a_fresh_install_is_behind(
        self, db_path, service, upstream
    ):
        sid = _seed(db_path, "v0.5.0", f"file://{upstream}")
        assert not (service.library_root / sid).exists()

        assert service.sources_behind() == [sid]

    def test_an_admin_added_source_never_synced_is_behind(
        self, ops, service, upstream, installed_on_old_pin
    ):
        added = ops.create_source(
            name="custom", url=f"file://{upstream}", ref="main", ref_type="branch",
        )

        assert service.sources_behind() == [added.id]

    def test_a_disabled_source_is_not_behind(self, db_path, service, upstream):
        sid = _seed(db_path, "v0.5.0", f"file://{upstream}")
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE skill_sources SET enabled = 0 WHERE id = ?", (sid,))
        conn.commit()
        conn.close()

        assert service.sources_behind() == []


# =============================================================================
# A fresh install: empty data directory, seeded source never cloned
# =============================================================================

class TestFreshInstall:
    def test_the_boot_check_syncs_the_seed_with_auto_sync_off(
        self, db_path, pin, service, upstream, boot_check, tmp_path
    ):
        """The second engineer's read: booted from an empty data directory, the
        library held 0 skills and nothing ran the first sync."""
        assert not (tmp_path / "clones").exists()     # nothing on disk yet
        url = f"file://{upstream}"
        sid = _seed(db_path, "v0.5.0", url)           # the real fresh-install seed
        pin("v0.5.0", url=url)
        assert _names(service) == []

        assert _follow() is None                      # already on the pin: no move
        boot_check()

        # `update-status` exists at the pinned tag (it was added there).
        assert _names(service) == ["alpha", "update-status"]
        assert service.get_skill("update-status") is not None
        entry = next(
            s for s in service.get_library_status()["sources"] if s["id"] == sid
        )
        assert (entry["last_sync_status"], entry["sync_pending"]) == ("success", False)
        assert boot_check.cycle._startup_retry_task is None


# =============================================================================
# A start-up sync that fails (no network at boot) is retried in the process
# =============================================================================

class TestStartupRetry:
    @pytest.fixture
    def offline(self, db_path, pin, upstream, tmp_path):
        """A fresh install whose upstream cannot be reached at boot.

        The catalog is moved aside; `restore()` brings it back, as the
        network coming up would.
        """
        url = f"file://{upstream}"
        sid = _seed(db_path, "v0.5.0", url)
        pin("v0.5.0", url=url)
        aside = tmp_path / "upstream-offline"
        upstream.rename(aside)

        def restore():
            aside.rename(upstream)

        return sid, restore

    @pytest.fixture
    def no_wait(self, boot_check):
        """Record each backoff delay instead of sleeping through it."""
        delays = []

        async def fake_sleep(seconds):
            delays.append(seconds)

        boot_check.cycle._sleep = fake_sleep
        return delays

    def _entry(self, service, sid):
        return next(
            s for s in service.get_library_status()["sources"] if s["id"] == sid
        )

    def test_failed_then_retried_once_the_upstream_is_back(
        self, db_path, service, boot_check, offline, no_wait
    ):
        sid, restore = offline
        cycle = boot_check.cycle

        async def scenario():
            await cycle.sync_sources_behind()

            # Between attempts: failed, and still owed a sync.
            entry = self._entry(service, sid)
            assert (entry["last_sync_status"], entry["sync_pending"]) == ("failed", True)
            assert _names(service) == []
            task = cycle._startup_retry_task
            assert task is not None and not task.done()

            restore()
            await asyncio.wait_for(task, timeout=120)

        asyncio.run(scenario())

        assert no_wait[0] == 60                   # first retry about a minute out
        assert _names(service) == ["alpha", "update-status"]
        assert service.get_skill("update-status") is not None
        entry = self._entry(service, sid)
        assert (entry["last_sync_status"], entry["sync_pending"]) == ("success", False)

    def test_backoff_is_one_five_fifteen_sixty_minutes_then_capped(
        self, service, boot_check, offline, no_wait, monkeypatch
    ):
        sid, restore = offline
        cycle = boot_check.cycle
        real = service.sync_library
        attempts = []

        def counted(*a, **k):
            attempts.append(a)
            if len(attempts) == 7:            # boot + six retries, then back up
                restore()
            return real(*a, **k)

        monkeypatch.setattr(service, "sync_library", counted)

        async def scenario():
            await cycle.sync_sources_behind()
            await asyncio.wait_for(cycle._startup_retry_task, timeout=120)

        asyncio.run(scenario())

        assert no_wait == [60, 300, 900, 3600, 3600, 3600]
        assert len(attempts) == 7
        assert self._entry(service, sid)["last_sync_status"] == "success"

    def test_busy_is_not_a_failure(self, db_path, service, boot_check, upstream,
                                   pin, monkeypatch):
        """Another worker holds the sync lock: it is syncing, nothing to retry."""
        _seed(db_path, "v0.5.0", f"file://{upstream}")
        monkeypatch.setattr(service, "sync_library", lambda *a, **k: {
            "success": False, "busy": True, "error": "already running",
        })

        boot_check()

        assert boot_check.cycle._startup_retry_task is None

    def test_a_successful_start_up_sync_schedules_no_retry(
        self, db_path, service, boot_check, upstream, pin
    ):
        _seed(db_path, "v0.5.0", f"file://{upstream}")
        pin("v0.5.0", url=f"file://{upstream}")

        boot_check()

        assert boot_check.cycle._startup_retry_task is None

    def test_the_retry_does_not_hold_back_the_loop_and_stop_cancels_it(
        self, service, boot_check, offline, monkeypatch
    ):
        """The boot coroutine returns while the retry waits; `stop()` ends it."""
        cycle = boot_check.cycle
        import services.skills_sync_service as sss

        monkeypatch.setattr(sss, "get_breaker_redis", lambda: None)

        async def scenario():
            await asyncio.wait_for(cycle.sync_sources_behind(), timeout=60)
            task = cycle._startup_retry_task
            assert task is not None and not task.done()   # waiting ~1 minute
            cycle.stop()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())


# =============================================================================
# Two workers: the second reads the row again under the lock
# =============================================================================

class TestSecondWorkerRereadsUnderTheLock:
    def test_a_sync_admitted_on_a_stale_row_does_not_report_a_move_again(
        self, db_path, pin, service, upstream, facade, boot_check,
        tmp_path, monkeypatch,
    ):
        """Worker B read the rows (no commit yet) before taking the lock;
        worker A then synced. B must compare against A's commit, not the stale
        None — otherwise it reports the library moved a second time, which
        means a second audit row and a second fleet sweep."""
        url = f"file://{upstream}"
        sid = _seed(db_path, "v0.5.0", url)
        pin("v0.5.0", url=url)
        stale = facade.list_skill_sources(enabled_only=True)
        assert stale[0].last_commit_sha is None

        first = service.sync_library(sid)                       # worker A
        assert first["sources"][0]["commit_changed"] is True
        sha = _row(db_path, sid)["last_commit_sha"]

        # Worker B: its pre-lock read returns the stale rows.
        real = facade.list_skill_sources
        reads = []

        def pre_lock_read(enabled_only=False):
            reads.append(enabled_only)
            return stale if len(reads) == 1 else real(enabled_only)

        monkeypatch.setattr(facade, "list_skill_sources", pre_lock_read)
        worker_b = _new_service(tmp_path, monkeypatch)
        import services.skills_sync_service as sss

        monkeypatch.setattr(sss, "skill_service", worker_b)
        second = asyncio.run(boot_check.cycle.run_cycle(source_id=sid))

        assert second == {"synced": True, "commit_changed": False, "fleet": None}
        boot_check.sweep.assert_not_awaited()
        assert _row(db_path, sid)["last_commit_sha"] == sha


# =============================================================================
# Wiring
# =============================================================================

def test_boot_runs_the_check_after_the_follow_and_before_the_loop():
    """Delete either call from the helper, or the helper's call from
    `_start_skills_sync_delayed`, and this goes red.

    AST over main.py rather than importing it (the whole backend), the choice
    test_ent529_follow_bundled_pin.py makes for the follow itself.
    """
    tree = ast.parse((_BACKEND / "main.py").read_text())
    fns = {
        n.name: n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef)
        and n.name in ("_start_skills_sync_delayed", "_skills_library_boot_catch_up")
    }
    # The follow and the check live in one helper, awaited once from the
    # delayed start; its calls are ordered as if inlined at that await.
    order = []
    for node in ast.walk(fns["_start_skills_sync_delayed"]):
        if (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "_skills_library_boot_catch_up"):
            for inner in ast.walk(fns["_skills_library_boot_catch_up"]):
                if isinstance(inner, ast.Await) and isinstance(inner.value, ast.Call):
                    f = inner.value.func
                    if isinstance(f, ast.Attribute) and f.attr == "follow_bundled_pin":
                        order.append(("follow", (node.lineno, inner.lineno)))
                    if (isinstance(f, ast.Attribute) and f.attr == "sync_sources_behind"
                            and isinstance(f.value, ast.Name)
                            and f.value.id == "skills_sync_service"):
                        order.append(("check", (node.lineno, inner.lineno)))
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr == "start"
                    and isinstance(f.value, ast.Name) and f.value.id == "skills_sync_service"):
                order.append(("start", (node.lineno, 0)))
    order.sort(key=lambda x: x[1])
    assert [name for name, _ in order] == ["follow", "check", "start"], order
