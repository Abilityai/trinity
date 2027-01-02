"""
Unit test conftest — overrides the parent conftest's autouse fixtures.

These tests run without a backend connection (no Docker, no API).

WHERE DOES A NEW TEST GO? (#1895)
`tests/unit/` is the ONLY directory the per-PR CI unit job collects
(`backend-unit-test.yml` runs `pytest unit/`; this island is sealed by
`tests/unit/pytest.ini`'s `norecursedirs = ..`). So:
  * a test needing NO live backend (pure logic / tmp-SQLite; no api_client /
    created_agent / ws_ticket, no raw httpx/ws_connect) belongs HERE;
  * a MIXED file is split — the self-contained half here, the live half in the
    tests/ root;
  * a live-backend test stays in the tests/ root (add `# allow-root-live-test:`
    if it takes no live *fixture* parameter).
Async tests here MUST carry an explicit `@pytest.mark.asyncio` (function / class /
module `pytestmark`): this island runs pytest-asyncio in STRICT mode (no
`asyncio_mode`), so an unmarked `async def test_` does not run. Both rules are
enforced by `tests/lint_root_test_placement.py`; see `tests/README.md`
("Where does a new test go?").
"""
import contextlib
import importlib.util
import os
import sys
import types
from pathlib import Path

# #4439: pin httpcore before any test can snapshot sys.modules. httpx 0.28
# imports it lazily and caches its exception map on the first request; a
# `patch.dict(sys.modules, ...)` that first imported httpcore drops it on exit,
# the re-import is a second module, and its ConnectError then escapes every
# `except httpx.HTTPError` raw. Loaded here, it is in every snapshot and no
# restore can evict it. Guarded by test_4439_httpcore_pinned.py.
import httpcore  # noqa: F401
import pytest

# abilityai/trinity-enterprise#1130: refuse the run before anything below can
# reach a database, when TEST_POSTGRES_URL, TRINITY_TEST_PG_URL or a PostgreSQL
# DATABASE_URL names a database that is not marked for tests (the `import
# database` preload further down runs migrations on whatever DATABASE_URL
# names). Loaded by path, so sys.path order cannot shadow the helper.
_pg_target_spec = importlib.util.spec_from_file_location(
    "_pg_test_target_session", Path(__file__).resolve().parent.parent / "pg_test_target.py"
)
_pg_target = importlib.util.module_from_spec(_pg_target_spec)
_pg_target_spec.loader.exec_module(_pg_target)
_pg_target.check_session_environment()
# #4175: the unit tier runs on PostgreSQL only. This process gets its own boot
# database (DATABASE_URL, used by the `import database` preload below) and its
# own harness database (TEST_POSTGRES_URL), both dropped at exit.
try:
    _pg_target.setup_process_databases()
except RuntimeError as _missing:
    pytest.exit(str(_missing), returncode=4)

# Issue #589 + #645: backend/config.py raises at import if REDIS_URL lacks
# credentials. Unit tests don't share the parent conftest (the unit/pytest.ini
# sets `norecursedirs = ..`), so set a creds-bearing dummy here. Any test
# that wants to assert the fail-fast behavior (e.g. test_config_fail_fast.py)
# still uses monkeypatch to override.
os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
# #1159: every backend→agent HTTP call now derives a per-agent auth token, and
# the derivation is fail-closed (raises on an empty master). Give unit tests a
# deterministic master so any test exercising agent_client / helpers / the
# residual inline callers gets a token instead of a RuntimeError.
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
# #1103: tests that run `git commit` in temp repos (git-sync reset/pull paths)
# fail with "Author identity unknown" on a CI runner that has no global
# `git config user.email/name`. Provide a process-wide committer identity via
# the standard git env vars so those commits succeed without each throwaway
# repo (or the code under test) having to `git config`. Harmless for tests
# that never invoke git.
os.environ.setdefault("GIT_AUTHOR_NAME", "Trinity Test")
os.environ.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
os.environ.setdefault("GIT_COMMITTER_NAME", "Trinity Test")
os.environ.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
# #4971: the template catalog reads a registry from raw.githubusercontent.com,
# once per process, so whichever test first builds a catalog entry reached the
# network. The product's own kill switch takes every catalog read to its
# "registry off" floor; the registry's tests set their seams explicitly.
# Forced, not defaulted: an inherited `=true` must not turn the fetch back on.
os.environ["TEMPLATE_REGISTRY_ENABLED"] = "false"

# database.py instantiates `db = DatabaseManager()` at import, which calls
# init_database() and tries to mkdir(/data). On the host that path is
# read-only, so any unit test importing backend services would fail unless
# an earlier test happens to set TRINITY_DB_PATH first. Pin a tmp path
# here so every unit test's import path is self-sufficient. Tests that
# need a real fixture DB still override via monkeypatch.setenv.
import tempfile as _tempfile  # noqa: E402

# Per-process tmp path so two concurrent `pytest unit/` invocations on the
# same dev machine don't race on the same SQLite file. The DB is initialized
# eagerly at conftest load (via the `import database` preload below), so the
# race window without this PID suffix would be measurable.
#
# #4051: per PROCESS, including each xdist worker. The xdist controller loads
# this conftest first, so a plain `setdefault` stamped the CONTROLLER's pid and
# every worker inherited it: under `-n auto` all workers shared one SQLite file.
# A value this conftest defaulted is recorded in `_DEFAULTED_ENV`, and any
# process that inherits it re-derives the value from its own pid. A value set
# from outside (a developer's own TRINITY_DB_PATH) is still left alone.
_DEFAULTED_ENV = "TRINITY_UNIT_TESTS_DEFAULTED_ENV"
_defaulted_by_us = set(filter(None, os.environ.get(_DEFAULTED_ENV, "").split(",")))


def _pin_per_process(name: str, value: str) -> None:
    if name in os.environ and name not in _defaulted_by_us:
        return
    os.environ[name] = value
    _defaulted_by_us.add(name)


_pin_per_process(
    "TRINITY_DB_PATH",
    str(Path(_tempfile.gettempdir()) / f"trinity-unit-tests-{os.getpid()}.db"),
)
# #2944: the agent server's retained-terminal store defaults to
# `~/.trinity/retained-results`; the `/api/task` and `/api/chat` handlers write
# there on every terminal, so a handler test would otherwise leave files in the
# developer's real home. Same per-process isolation as the DB path.
_pin_per_process(
    "TRINITY_RETAINED_RESULTS_DIR",
    str(Path(_tempfile.gettempdir()) / f"trinity-unit-retained-{os.getpid()}"),
)
# #2958: `reset_session()` and a successful chat turn write/clear the chat
# session keep-set marker (default `/home/developer/.trinity/chat-session.json`).
# Same per-process isolation; tests that assert on it point it at tmp_path.
_pin_per_process(
    "TRINITY_CHAT_SESSION_FILE",
    str(Path(_tempfile.gettempdir()) / f"trinity-unit-chat-session-{os.getpid()}.json"),
)
os.environ[_DEFAULTED_ENV] = ",".join(sorted(_defaulted_by_us))

# Ensure src/backend is importable before test modules are collected.
#
# BACKLOG-001: tests/unit/test_backlog.py does `from models import ...`, which
# in turn does `from utils.helpers import ...`. pytest auto-adds `tests/` to
# sys.path at position 0, and `tests/utils/__init__.py` exists as a test
# helpers package. Just adding `src/backend` to sys.path isn't enough because
# pytest's entry stays at position 0 — the shadow `utils` wins first.
#
# Fix: load `src/backend/utils/__init__.py` directly via importlib and
# install it under the name `utils` in sys.modules BEFORE any test imports
# backend code. After that, `from utils.helpers import ...` and
# `from testkit.api_client import ...` both hit the right place (backend's
# `utils` has `helpers.py`; tests' `utils` has `api_client.py`). Because
# we register under the name `utils`, test helpers must be imported
# via `from testkit import api_client` — the existing helpers use absolute
# `from testkit.api_client import TrinityApiClient` which still resolves via
# sys.path lookup on attribute access. To avoid breakage we also install
# the backend's `utils` submodules explicitly and leave the test helpers
# alone (unit tests don't use them).
_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
if _BACKEND_STR not in sys.path:
    sys.path.insert(0, _BACKEND_STR)

_AGENT_SERVER_DIR = (
    Path(__file__).resolve().parent.parent.parent / "docker" / "base-image" / "agent_server"
)
_BASE_IMAGE_DIR = _AGENT_SERVER_DIR.parent
_BASE_IMAGE_STR = str(_BASE_IMAGE_DIR)
if _BASE_IMAGE_STR not in sys.path:
    sys.path.insert(0, _BASE_IMAGE_STR)

# #4052: unit files share `tests/conftest.py` helpers through a bare
# `from conftest import ensure_schema_tables` / `stubbed_modules`, which
# resolves by sys.path order. ~60 unit files insert `tests/unit` at
# `sys.path[0]` (for `_route_census`, `_gate_world`, ...), and once one of
# them runs first, `conftest` resolved to THIS file: it was executed a second
# time as a top-level module (signal guard, sys.modules baselines and all) and
# the import failed. Pin the name to `tests/conftest.py` by path instead. The
# loader is lazy, so the file still runs only on first use, as before; a run
# where pytest already loaded `tests/conftest.py` as `conftest` keeps it.
if "conftest" not in sys.modules:
    _parent_conftest_spec = importlib.util.spec_from_file_location(
        "conftest", Path(__file__).resolve().parent.parent / "conftest.py"
    )
    _parent_conftest_spec.loader = importlib.util.LazyLoader(_parent_conftest_spec.loader)
    sys.modules["conftest"] = importlib.util.module_from_spec(_parent_conftest_spec)
    _parent_conftest_spec.loader.exec_module(sys.modules["conftest"])


def _preload_backend_utils():
    """Install src/backend/utils as the canonical `utils` package for unit
    tests. Uses importlib's file-based loader so sys.path ordering can't
    shadow it later.
    """
    utils_init = _BACKEND / "utils" / "__init__.py"
    if not utils_init.exists():
        return
    spec = importlib.util.spec_from_file_location(
        "utils", str(utils_init), submodule_search_locations=[str(_BACKEND / "utils")]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["utils"] = module
    spec.loader.exec_module(module)
    # Preload helpers so `from utils.helpers import X` resolves without
    # triggering sys.path-based lookup.
    helpers_spec = importlib.util.spec_from_file_location(
        "utils.helpers", str(_BACKEND / "utils" / "helpers.py")
    )
    helpers_mod = importlib.util.module_from_spec(helpers_spec)
    sys.modules["utils.helpers"] = helpers_mod
    helpers_spec.loader.exec_module(helpers_mod)
    module.helpers = helpers_mod  # type: ignore[attr-defined]


def _preload_real_agent_server():
    """Install docker/base-image/agent_server as the canonical `agent_server`
    package for unit tests.

    When running the full test suite, pytest collects tests/agent_server/ first
    and registers it as the `agent_server` package in sys.modules (pointing to
    the tests helper package, not the base-image implementation). Unit tests
    that do `from agent_server.models import ExecutionMetadata` then fail with
    ModuleNotFoundError because tests/agent_server/ has no models.py.

    Fix: evict any stale tests/agent_server registration and replace it with a
    namespace-package shim whose __path__ points to docker/base-image/agent_server.
    This matches the shim each individual unit test file already installs via
    `if "agent_server" not in sys.modules` — we just do it earlier so the guard
    fires correctly even when the tests/agent_server package was pre-loaded.
    """
    if not _AGENT_SERVER_DIR.exists():
        return

    # Evict any previously-registered agent_server (and submodules) that point
    # to tests/agent_server/ rather than docker/base-image/agent_server/.
    for _mod in list(sys.modules):
        if _mod == "agent_server" or _mod.startswith("agent_server."):
            existing = sys.modules[_mod]
            existing_path = getattr(existing, "__path__", None)
            if existing_path and not any(
                str(_AGENT_SERVER_DIR) in p for p in existing_path
            ):
                sys.modules.pop(_mod, None)

    # Register the real agent_server as a namespace package so that
    # `from agent_server.models import X` resolves via __path__ (the file
    # system), without executing agent_server/__init__.py (which boots FastAPI).
    if "agent_server" not in sys.modules:
        _stub = types.ModuleType("agent_server")
        _stub.__path__ = [str(_AGENT_SERVER_DIR)]  # type: ignore[attr-defined]
        _stub.__package__ = "agent_server"
        sys.modules["agent_server"] = _stub


def _preload_backend_routers_namespace():
    """Pre-register src/backend/routers/ as the `routers` namespace package.

    Migrated from tests/conftest.py (#1895): test_inter_agent_timeout_unit.py
    installs a PLAIN `routers` module stub at collection time
    (``sys.modules["routers"] = types.ModuleType("routers")`` — no __path__).
    A plain module breaks a later ``import routers.public`` in
    test_ip_rate_limit_fix.py's unit half ("routers is not a package"). The root
    conftest defused this, but the unit island (norecursedirs = ..) never loaded
    it. Registering a real namespace package here — before collection — makes the
    ``if "routers" not in sys.modules`` guard fire so the plain stub is never
    installed, and upgrades any already-installed plain module to a package.
    """
    routers_dir = _BACKEND / "routers"
    if not routers_dir.exists():
        return
    existing = sys.modules.get("routers")
    if existing is not None:
        if not getattr(existing, "__path__", None):
            existing.__path__ = [str(routers_dir)]  # type: ignore[attr-defined]
            existing.__package__ = "routers"
        return
    pkg = types.ModuleType("routers")
    pkg.__path__ = [str(routers_dir)]  # type: ignore[attr-defined]
    pkg.__package__ = "routers"
    sys.modules["routers"] = pkg


# Evict any shadow `utils` that parent conftest already cached, then preload
# backend's utils package.
for _mod in list(sys.modules):
    if _mod == "utils" or _mod.startswith("utils."):
        sys.modules.pop(_mod, None)
_preload_backend_utils()

# Evict any tests/agent_server shadow and register the real base-image package.
_preload_real_agent_server()

# Register src/backend/routers as a proper namespace package before collection so a
# plain-module `routers` stub (test_inter_agent_timeout_unit) can't shadow it (#1895).
_preload_backend_routers_namespace()

# Pre-load services.agent_client so CircuitState is in sys.modules before
# test_fleet_status_resilience.py / test_voice_tools.py install partial stubs
# at module-collection time. The autouse restore below then replaces any such
# stub with the real module before each test runs (#762 followup).
try:
    import services.agent_client  # noqa: F401
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Issue #762 followup: cross-file sys.modules pollution for unit tier.
#
# test_fleet_status_resilience.py (module-collection scope) does
#   sys.modules.setdefault("services.agent_client", types.SimpleNamespace(...))
# with a stub missing CircuitState. test_voice_tools.py also installs partial
# stubs (its per-test fixture only protects its own class). Both leak across
# files and break `from services.agent_client import CircuitState` in
# task_execution_service.py, cascading into test_file_upload.py and
# test_session_persistence_flag.py.
#
# Mirror the parent conftest's baseline+autouse mechanism (tests/conftest.py:
# 186-281) for the unit tier, which uses its own rootdir (norecursedirs = ..).
# ---------------------------------------------------------------------------
_SYS_MODULES_INVARIANT_KEYS = (
    "services",
    "services.agent_client",
)

_SYS_MODULES_BASELINE = {
    k: sys.modules.get(k) for k in _SYS_MODULES_INVARIANT_KEYS
}


def _restore_invariant_sys_modules() -> None:
    """Restore invariant keys whose baseline value was a real module object.
    Keys that had no baseline (None) are left untouched — they may be
    deliberate stubs installed by individual test files for their own use."""
    for k, baseline in _SYS_MODULES_BASELINE.items():
        if baseline is not None:
            sys.modules[k] = baseline


# ---------------------------------------------------------------------------
# Cross-test sys.modules baseline-restore (PR #797 follow-up).
#
# Unit tests run with `tests/unit/` as the pytest rootdir because
# `tests/unit/pytest.ini` exists with `norecursedirs = ..`. As a result,
# `tests/conftest.py`'s autouse `_restore_sys_modules_baseline_762`
# fixture is NEVER loaded for the unit suite — the unit suite was the
# blind spot. Without an autouse restore here, any collection-time
# `sys.modules[name] = stub` in one test file leaks for the rest of the
# pytest-randomly session, producing order-dependent failures (e.g. PR
# #797's three `test_voice_auth` regressions, traced to `database` and
# `config` stubs from other files reaching the voice handler).
#
# Mirrors `tests/conftest.py`'s pattern with two improvements:
#  1. Explicit baseline `_VALUES` rather than `_INVARIANT_KEYS` — captures
#     the real module objects so restore is unambiguous.
#  2. Snapshot-and-pop: keys present at baseline are restored to their
#     baseline value; keys absent from baseline but matching a documented
#     `_POP_PREFIXES` are removed. Parent's "skip if baseline is None"
#     rule leaves new stubs in place; we close that hole.
# ---------------------------------------------------------------------------

# Force-load `config` and `database` so they are part of the baseline.
# Test files that stub these (test_voice_tools, test_config_fail_fast,
# test_cleanup_unreachable_orphan) need a real-module baseline value to
# restore against between tests. Both are safe to import here: REDIS_URL
# and TRINITY_DB_PATH are pinned above (lines 19-34) before any backend
# code runs.
import config as _real_config  # noqa: E402,F401
import database as _real_database  # noqa: E402,F401

# #4175: tests seed explicit small ids (`users.id = 1`) on the boot database too.
# A PostgreSQL sequence does not see explicit ids, so start every sequence high
# (the same rule `db_harness` applies to its template).
def _raise_boot_sequences() -> None:
    from sqlalchemy import text as _text

    from db.engine import get_engine as _get_engine

    with _get_engine().begin() as _conn:
        for (_seq,) in _conn.execute(_text(
                "SELECT quote_ident(sequence_schema) || '.' || quote_ident(sequence_name) "
                "FROM information_schema.sequences WHERE sequence_schema = 'public'")):
            _conn.execute(_text("SELECT setval(:s, 100000, false)"), {"s": _seq})


_raise_boot_sequences()

_SYS_MODULES_BASELINE_KEYS = frozenset(sys.modules)
_SYS_MODULES_BASELINE_VALUES = {
    k: sys.modules[k]
    for k in (
        "utils",
        "utils.helpers",
        "models",
        "database",
        "config",
        # NOTE: `agent_server` is intentionally NOT in this list. Several
        # unit tests (test_agent_server_auto_sync.py, test_git_status_dual_ahead_behind.py)
        # force-reload `agent_server` at module collection with importlib,
        # producing a different module object than the conftest's preload
        # stub. Restoring our stub between tests then misaligns with
        # references those test files captured at collection time. The
        # per-file preload guards (`if "agent_server" not in sys.modules`)
        # handle the cross-file case adequately.
    )
    if k in sys.modules
}

# Prefix policy for popping non-baseline keys after each test. Narrow on
# purpose — aggressive popping (e.g. asyncio/httpx submodules loaded
# transitively) churns the cache and slows the suite without buying
# correctness. Widen this list when a specific cross-file leak is
# observed.
_POP_PREFIXES: tuple[str, ...] = (
    "docker",
    "services.docker_service",
    "services.template_service",
    "services.gemini_voice",
    "services.platform_audit_service",
    "services.task_execution_service",
    "services.cleanup_service",
    "dependencies",
    "passlib",
)


def _restore_unit_sys_modules() -> None:
    for _k, _v in _SYS_MODULES_BASELINE_VALUES.items():
        if _v is not None:
            sys.modules[_k] = _v
    for _k in list(sys.modules):
        if _k in _SYS_MODULES_BASELINE_KEYS:
            continue
        if any(_k == p or _k.startswith(p + ".") for p in _POP_PREFIXES):
            sys.modules.pop(_k, None)
            _drop_stale_binding(_k)


def _drop_stale_binding(name: str) -> None:
    """#3390: after the pop above, `from services import X` would keep handing out
    the popped copy while `from services.X import y` imports a fresh one. Only the
    backend's own packages: a third-party package keeps its bindings."""
    parent = sys.modules.get(name.rpartition(".")[0])
    if str(getattr(parent, "__file__", "")).startswith(_BACKEND_STR):
        _module_split_guard.unbind(name)


# ---------------------------------------------------------------------------
# trinity-enterprise#620: no unit test may signal a process outside the test
# session. Installed at conftest import so it also covers collection time
# and fixture teardown; see tests/signal_guard.py for the why.
# ---------------------------------------------------------------------------
_sg_spec = importlib.util.spec_from_file_location(
    "signal_guard", Path(__file__).resolve().parent.parent / "signal_guard.py"
)
_signal_guard = importlib.util.module_from_spec(_sg_spec)
_sg_spec.loader.exec_module(_signal_guard)
sys.modules.setdefault("signal_guard", _signal_guard)  # one instance for the test below

_SIGNAL_GUARD_ACTIVE = _signal_guard.install()


@pytest.fixture(autouse=True)
def _no_foreign_process_signals(request):
    """Fail the test that reached the real process killer, even if the caller
    swallowed `ForeignProcessSignal` (the production drain catches Exception)."""
    _signal_guard.consume_violations()
    yield
    refused = _signal_guard.consume_violations()
    if refused:
        pytest.fail(
            f"{request.node.nodeid} signalled a process outside the test session:\n"
            + "\n".join(refused)
        )


@pytest.fixture
def no_orphan_sweep(monkeypatch):
    """#5297: a test that drives a whole turn (claude_code, headless_executor,
    gemini_runtime) reaches the real `kill_cgroup_orphans` when the turn ends.
    Inside an agent container the sweep is live and targets every process the
    session does not know, the sibling executions included. The signal guard
    refuses those kills; this keeps such a test from attempting them at all,
    by answering "not an agent container" on every loaded copy of the module
    (the package and the flat import are two copies, #728 class)."""
    # Patched through each bound function's own globals: a caller such as
    # gemini_runtime may hold a function whose module copy has since been
    # evicted from sys.modules, and only its __globals__ still reaches it.
    seen = set()
    for mod in list(sys.modules.values()):
        fn = getattr(mod, "kill_cgroup_orphans", None)
        g = getattr(fn, "__globals__", None)
        if g is not None and id(g) not in seen and "is_agent_container" in g:
            seen.add(id(g))
            monkeypatch.setitem(g, "is_agent_container", lambda: False)
    yield


# ---------------------------------------------------------------------------
# #4971: no unit test may reach the network. tests/network_guard.py refuses the
# call inside the socket layer before any packet leaves (the code under test
# sees an ordinary OSError) and records it; the hooks below fail the test that
# made it, in setup, call or any fixture teardown, even when the code swallowed
# the error. Installed at conftest import, so collection is covered too.
# TRINITY_NETWORK_GUARD=off disables it.
# ---------------------------------------------------------------------------
_ng_spec = importlib.util.spec_from_file_location(
    "network_guard", Path(__file__).resolve().parent.parent / "network_guard.py"
)
_network_guard = importlib.util.module_from_spec(_ng_spec)
_ng_spec.loader.exec_module(_network_guard)
sys.modules.setdefault("network_guard", _network_guard)  # one instance for the tests

_NETWORK_GUARD_ACTIVE = _network_guard.install()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    _network_guard.current = item.nodeid
    try:
        return (yield)
    finally:
        _network_guard.current = f"<after {item.nodeid}>"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """At the item's teardown report, after its last fixture teardown (module
    and session fixtures included): anything refused since the previous report
    turns it into an ERROR naming the guard."""
    report = yield
    if call.when == "teardown":
        refused = _network_guard.consume_violations()
        if refused:
            report.outcome = "failed"
            report.longrepr = f"{item.nodeid}: " + _network_guard.report(refused)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    _network_guard.current = f"<collecting {collector.nodeid or 'the session'}>"
    report = yield
    refused = _network_guard.consume_violations()
    if refused:
        report.outcome = "failed"
        report.longrepr = _network_guard.report(refused, "collection")
    return report


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """pytest-xdist, on the controller: a worker's session-end records (see
    pytest_sessionfinish) arrive in its workeroutput; xdist ignores a worker's
    exit status, so the controller reports them."""
    refused = getattr(node, "workeroutput", None) or {}
    for record in refused.get("network_guard_refused", ()):
        with _network_guard._lock:
            _network_guard.violations.append(f"[{getattr(getattr(node, 'gateway', None), 'id', 'worker')}] {record}")


@pytest.hookimpl(tryfirst=True)  # before junitxml writes its file
def pytest_sessionfinish(session, exitstatus):
    """Records made after the last teardown report (a session-scoped hook, a
    background thread outliving the last test). On an xdist worker they go to
    the controller; elsewhere they become one ERROR entry, so the JUnit diff CI
    runs sees them, and the exit status is failed."""
    _network_guard.current = "<session end>"
    refused = _network_guard.consume_violations()
    if not refused:
        return
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["network_guard_refused"] = refused
        return
    text = _network_guard.report(refused, "session end")
    sys.stderr.write("\n" + text + "\n")
    session.config.hook.pytest_runtest_logreport(report=pytest.TestReport(
        nodeid="network_guard.py::session_end", location=("network_guard.py", None, "session_end"),
        keywords={}, outcome="failed", longrepr=text, when="teardown",
    ))
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


# ---------------------------------------------------------------------------
# trinity-enterprise#1549: a run-context admitter is per test FILE. `import main`
# runs the edition's register(), which hands the shared
# services.dispatch_admission_service module the workflow runner's admitter; it
# then refused every later file's agent-to-agent dispatch with run_lookup_failed
# (test_3274_gate_replay, test_3526_held_chat_trace after
# test_ent443_rooms_oss_core). Most such imports happen at COLLECTION time, which
# for a whole run precedes every test, so the slot is cleared before a file's
# first test as well as after its last. Production code is untouched.
# ---------------------------------------------------------------------------
def _clear_run_context_admitter() -> None:
    dispatch = sys.modules.get("services.dispatch_admission_service")
    if dispatch is not None:
        dispatch.clear_run_context_admitter()


def _clear_admitter_before_first_test(item) -> None:
    module = item.getparent(pytest.Module)
    if module is not None and not getattr(module, "_ent1549_admitter_cleared", False):
        module._ent1549_admitter_cleared = True
        _clear_run_context_admitter()


# ---------------------------------------------------------------------------
# #3390: no test may leave a package attribute and its sys.modules entry on two
# different copies of one module (tests/module_split_guard.py has the why).
# Hooks rather than an autouse fixture: the teardown hook runs after the item's
# LAST teardown, class and module fixtures included, which a fixture would miss
# and which the alphabetical autouse order would make fragile.
# TRINITY_SPLIT_GUARD=off disables it (the guard's own test uses that as its
# control run).
# ---------------------------------------------------------------------------
_msg_spec = importlib.util.spec_from_file_location(
    "module_split_guard", Path(__file__).resolve().parent.parent / "module_split_guard.py"
)
_module_split_guard = importlib.util.module_from_spec(_msg_spec)
_msg_spec.loader.exec_module(_module_split_guard)
sys.modules.setdefault("module_split_guard", _module_split_guard)  # one instance for the tests

_SPLIT_GUARD = (
    None if os.environ.get("TRINITY_SPLIT_GUARD", "").strip().lower() == "off"
    else _module_split_guard.Guard()
)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    _clear_admitter_before_first_test(item)
    if _SPLIT_GUARD is not None:
        _SPLIT_GUARD.before_test()
    return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    module = item.getparent(pytest.Module)
    last_in_module = nextitem is None or nextitem.getparent(pytest.Module) is not module
    if _SPLIT_GUARD is None:
        try:
            return (yield)
        finally:
            if last_in_module:
                _clear_run_context_admitter()
    try:
        result = yield
    finally:
        if last_in_module:
            _clear_run_context_admitter()
        _, unrepairable = _SPLIT_GUARD.after_test(last_in_module=last_in_module)
    if unrepairable:
        pytest.fail(
            f"{module.nodeid if module else item.nodeid} left {', '.join(unrepairable)} on two "
            "copies once its tests and fixtures finished (#3390): the package attribute "
            "holds one module object and sys.modules another, and the sys.modules entry is "
            "not the one that was there before, so the guard cannot tell which copy to keep. "
            "Put back what the test or a fixture put into sys.modules: "
            "monkeypatch.setitem(sys.modules, ...) and "
            "module_split_guard.evict(monkeypatch, ...) restore both halves at teardown.",
            pytrace=False,
        )
    return result


@pytest.fixture(autouse=True)
def _restore_sys_modules_baseline_unit():
    """Restore the pristine post-preload sys.modules baseline before AND
    after every test. Defends against cross-file pollution from test
    files that install stubs at module-collection time. Mirror of the
    parent #762 fixture, which never runs for the unit suite."""
    _restore_unit_sys_modules()
    yield
    _restore_unit_sys_modules()


@pytest.fixture(autouse=True)
def _clear_rate_limiter_buckets():
    """Empty the rate limiter's in-process buckets before every test.

    They are module-global, so hits from one test count in the next. Channel
    /login requests are capped per sender (ent#1253), and several files send
    /login from the same fake sender, so without this the result depends on
    test order. Looked up in sys.modules only: never imports the limiter."""
    rl = sys.modules.get("services.rate_limiter")
    if rl is not None:
        rl.clear_inprocess()
    yield


@pytest.fixture(autouse=True)
def cleanup_after_test():
    """Override parent's cleanup_after_test that requires api_client.

    Also restores the post-preload sys.modules baseline before AND after every
    test to defend against cross-file pollution (#762 followup)."""
    _restore_invariant_sys_modules()
    yield
    _restore_invariant_sys_modules()


# ---------------------------------------------------------------------------
# #1895: collection-time restore of the STATELESS shared modules.
#
# The autouse per-test restores above run only once collection has finished, so a
# module that stubs a shared module at COLLECTION (e.g. test_voice_tools installs a
# `config` stub with a fixed SECRET_KEY) leaks into a LATER file's collection-time
# capture. test_voice_auth binds `from config import SECRET_KEY` at import and signs
# JWTs with it, while routers.voice re-reads config.SECRET_KEY at request time — a
# collection-time config divergence makes every signed token decode as "Invalid
# token" (WS close 4001) order-dependently.
#
# This hook restores ONLY the modules already captured in the baseline above
# (config, models, database, utils*), each a stateless module (constants /
# functions / classes) whose object identity a test may capture but whose VALUE is
# fixed. It deliberately does NOT touch services.settings_service or any other
# singleton-holding module — those are reloaded by their tests and are confined at
# the source instead (test_platform_default_model's autouse fixture), because
# restoring a fresh singleton to a stale baseline is the divergence documented for
# `agent_server` above.
# ---------------------------------------------------------------------------
_COLLECT_RESTORE_KEYS = (
    "utils",
    "utils.helpers",
    "models",
    "database",
    "config",
)


def pytest_collectstart(collector):
    if isinstance(collector, pytest.Module):
        for _k in _COLLECT_RESTORE_KEYS:
            _v = _SYS_MODULES_BASELINE_VALUES.get(_k)
            if _v is not None:
                sys.modules[_k] = _v


# ---------------------------------------------------------------------------
# #2891: a silently randomized run refuses to start; an opted-in one announces
# its seed. Both conftests call the same policy (`testkit/randomly_guard.py`),
# because this island never loads the parent conftest (`norecursedirs = ..`).
# ---------------------------------------------------------------------------
from testkit import randomly_guard as _randomly_guard_2891  # noqa: E402


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    _randomly_guard_2891.enforce(config)


def pytest_sessionstart(session):
    _randomly_guard_2891.announce(session)
