"""A PostgreSQL test touches only a database named for tests (abilityai/trinity-enterprise#1130).

The PostgreSQL suites drop schemas and truncate tables. Four of them used to
fall back to ``postgresql://trinity:trinity@localhost:5432/trinity`` when
``TEST_POSTGRES_URL`` was unset, and ran against whatever answered there; an
explicitly set URL was used with no check on what it named; and an exported
``DATABASE_URL`` sent the unit conftest's migrations at its database.

What these tests hold:

* the name rule (``test``/``tests``/``pytest``/``ci`` as the last word);
* each former fallback suite, imported for real with a recording
  ``create_engine``: unset -> skipped with no connection; an unmarked or
  overridden URL -> refused with no connection; a marked but unreachable URL ->
  failed, not skipped;
* both conftests refuse the run at import (subprocess runs, one under xdist);
* ``db_harness`` refuses before its schema drop, not only at session start;
* CI's own database names pass the rule;
* no test file reintroduces a fallback URL.

Messages are checked to carry neither the password nor a query credential.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.unit

_TESTS = Path(__file__).resolve().parents[1]
_REPO = _TESTS.parent
_HELPER = _TESTS / "pg_test_target.py"

#: The four public suites that carried the fallback URL.
_FALLBACK_SUITES = [
    _TESTS / "unit" / "test_users_db_dual_backend.py",
    _TESTS / "unit" / "test_schema_postgres.py",
    _TESTS / "integration" / "test_postgres_backend.py",
    _TESTS / "integration" / "test_alembic_postgres.py",
]
#: The one that keeps its SQLite leg and skips only the PostgreSQL param.
_PARAM_SUITE = _TESTS / "unit" / "test_users_db_dual_backend.py"

_PG_VARS = ("TEST_POSTGRES_URL", "TRINITY_TEST_PG_URL", "DATABASE_URL")
SENTINEL_PW = "pw-SENTINEL-1130"
QUERY_PW = "sp-SENTINEL-1130"
_RULE_FRAGMENT = "ends in the word test, tests, pytest or ci"

#: Same table in the enterprise copy of these tests; keep them identical.
TEST_NAMES = [
    "trinity_ci",  # schema-parity.yml, pg-migrations.yml
    "trinity_test",  # tests/run-full.sh
    "test",
    "ent1130_test",
    "x_test",
    "x-ci",
    "TRINITY-CI",
    "trinity_tests",
    "my_pytest",
]
NOT_TEST_NAMES = [
    "trinity",
    "postgres",
    "prod",
    "trinity_prod",
    "special",
    "municipal",
    "trinityci",
    "testdb",
    "customer_contest",
    "production_latest",
    # the marker must be the LAST word, not any word
    "prod_ci_backup",
    "ci-prod",
    "test_production",
    "tests_prod",
    "pytest_scratch",
    "trinity_test_copy",
    "my-ci-db",
    # ASCII only: a dotless i must not fold to "i"
    "trinity_c\u0131",
    "trinity_test\n",
    "",
    None,
]


def _helper():
    """The helper, loaded by path (it is not importable on a tree without it)."""
    spec = importlib.util.spec_from_file_location("_pg_test_target_under_test", _HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _url(database: str, query: str = "") -> str:
    return f"postgresql://u:{SENTINEL_PW}@127.0.0.1:1/{database}{query}"


@pytest.fixture
def clean_env(monkeypatch):
    for var in _PG_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


class _Recorder:
    """Stands in for ``sqlalchemy.create_engine``; records every call, connects nowhere."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, *args, **kwargs):
        self.calls.append((str(url), kwargs))
        return _UnreachableEngine(str(url))


class _UnreachableEngine:
    def __init__(self, url):
        self.url = url

    def connect(self):
        # The real driver's message quotes the host; make it quote everything.
        raise sqlalchemy.exc.OperationalError(
            "SELECT 1", {}, Exception(f"cannot reach {self.url}")
        )

    def dispose(self):
        pass


@pytest.fixture
def recorder(clean_env):
    rec = _Recorder()
    clean_env.setattr(sqlalchemy, "create_engine", rec)
    return rec


def _import_outcome(path: Path):
    """Import a suite module for real and say how its import ended.

    Only pytest's own outcomes are classified; any other exception (an
    ImportError included) propagates and fails the calling test.
    """
    spec = importlib.util.spec_from_file_location(f"_ent1130_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except pytest.skip.Exception as exc:
        return "skipped", exc
    except pytest.UsageError as exc:
        return "refused", exc
    except pytest.fail.Exception as exc:
        return "failed", exc
    return "imported", mod


def _assert_no_secret(text: str):
    assert SENTINEL_PW not in text
    assert QUERY_PW not in text


# ---------------------------------------------------------------------------
# 1. The rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", TEST_NAMES)
def test_a_name_with_a_test_word_is_a_test_database(name):
    assert _helper().is_test_database_name(name) is True


@pytest.mark.parametrize("name", NOT_TEST_NAMES)
def test_a_name_without_a_test_word_is_not(name):
    assert _helper().is_test_database_name(name) is False


@pytest.mark.parametrize(
    "value, problem",
    [
        ("   ", "is blank"),
        ("not a url at all", "can be parsed"),
        (f"mysql://u:{SENTINEL_PW}@h/trinity_test", "is not a PostgreSQL URL"),
        (f"sqlite:///tmp/{SENTINEL_PW}_test.db", "is not a PostgreSQL URL"),
        (f"postgresql://u:{SENTINEL_PW}@h", "names no database"),
        (f"postgresql://u:{SENTINEL_PW}@h/", "names no database"),
        (
            _url("trinity", f"?sslpassword={QUERY_PW}"),
            "'trinity', which is not marked",
        ),
        (
            _url("trinity_test", f"?dbname=trinity&sslpassword={QUERY_PW}"),
            "sets dbname",
        ),
        (_url("trinity_test", "?database=trinity"), "sets database"),
        (_url("trinity_test", "?service=prod"), "sets service"),
    ],
)
def test_the_resolver_refuses_and_never_prints_the_url(clean_env, value, problem):
    helper = _helper()
    clean_env.setenv("TEST_POSTGRES_URL", value)
    with pytest.raises(pytest.UsageError) as exc:
        helper.postgres_test_url("TEST_POSTGRES_URL")
    message = str(exc.value)
    assert problem in message
    assert "TEST_POSTGRES_URL" in message and _RULE_FRAGMENT in message
    _assert_no_secret(message)
    # No chained exception: the parser's and the driver's messages quote the URL.
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None or exc.value.__suppress_context__ is True


@pytest.mark.parametrize("query", ["?DBNAME=trinity", "?Database=trinity", "?SERVICE=prod"])
def test_the_query_override_check_ignores_case(clean_env, query):
    clean_env.setenv("TEST_POSTGRES_URL", _url("trinity_test", query))
    with pytest.raises(pytest.UsageError) as exc:
        _helper().postgres_test_url("TEST_POSTGRES_URL")
    assert "in its query string" in str(exc.value)


def test_the_resolver_returns_none_only_when_unset_or_empty(clean_env):
    helper = _helper()
    assert helper.postgres_test_url("TEST_POSTGRES_URL") is None
    clean_env.setenv("TEST_POSTGRES_URL", "")
    assert helper.postgres_test_url("TEST_POSTGRES_URL") is None
    marked = _url("ent1130_test", "?sslmode=disable")
    clean_env.setenv("TEST_POSTGRES_URL", marked)
    assert helper.postgres_test_url("TEST_POSTGRES_URL") == marked


@pytest.mark.parametrize(
    "env, refused",
    [
        ({"TEST_POSTGRES_URL": _url("trinity")}, "TEST_POSTGRES_URL"),
        ({"TRINITY_TEST_PG_URL": _url("postgres")}, "TRINITY_TEST_PG_URL"),
        ({"DATABASE_URL": _url("trinity")}, "DATABASE_URL"),
        (
            {"DATABASE_URL": f"  postgresql+psycopg2://u:{SENTINEL_PW}@h/trinity  "},
            "DATABASE_URL",
        ),
        ({"DATABASE_URL": _url("trinity_test", "?dbname=trinity")}, "DATABASE_URL"),
        ({"DATABASE_URL": "sqlite:////tmp/x.db"}, None),
        ({"DATABASE_URL": "   "}, None),
        ({"DATABASE_URL": "not a url"}, None),
        (
            {
                "DATABASE_URL": _url("trinity_test"),
                "TEST_POSTGRES_URL": _url("trinity_ci"),
            },
            None,
        ),
        ({}, None),
    ],
)
def test_the_session_check_covers_every_variable(env, refused):
    helper = _helper()
    if refused is None:
        helper.check_session_environment(env)
        return
    with pytest.raises(pytest.UsageError) as exc:
        helper.check_session_environment(env)
    assert str(exc.value).startswith(refused + " ")
    _assert_no_secret(str(exc.value))


# ---------------------------------------------------------------------------
# 2-4. The former fallback suites, imported for real
# ---------------------------------------------------------------------------


def test_the_suite_list_is_not_empty():
    assert len(_FALLBACK_SUITES) == 4 and all(p.exists() for p in _FALLBACK_SUITES)


@pytest.mark.parametrize("path", _FALLBACK_SUITES, ids=lambda p: p.name)
def test_unset_skips_without_a_connection(recorder, path):
    kind, value = _import_outcome(path)
    if path == _PARAM_SUITE:
        assert kind == "imported"
        params = {p.id: p for p in value._backend_params()}
        assert recorder.calls == []
        assert params["sqlite"].marks == ()
        (mark,) = params["postgres"].marks
        assert (
            mark.name == "skip"
            and "TEST_POSTGRES_URL is not set" in mark.kwargs["reason"]
        )
        return
    assert recorder.calls == []
    assert kind == "skipped"
    assert "TEST_POSTGRES_URL is not set" in str(value)


@pytest.mark.parametrize(
    "value, problem",
    [
        (
            _url("trinity", f"?sslpassword={QUERY_PW}"),
            "not marked as a test database",
        ),
        (
            _url("trinity_test", f"?dbname=trinity&sslpassword={QUERY_PW}"),
            "sets dbname",
        ),
        (f"mysql://u:{SENTINEL_PW}@127.0.0.1:1/trinity_test", "is not a PostgreSQL URL"),
        ("   ", "is blank"),
    ],
    ids=["unmarked", "dbname-override", "not-postgres", "blank"],
)
@pytest.mark.parametrize("path", _FALLBACK_SUITES, ids=lambda p: p.name)
def test_an_unmarked_url_is_refused_without_a_connection(
    clean_env, recorder, path, value, problem
):
    clean_env.setenv("TEST_POSTGRES_URL", value)
    kind, outcome = _import_outcome(path)
    assert recorder.calls == []
    assert kind == "refused", (kind, outcome)
    assert problem in str(outcome) and "TEST_POSTGRES_URL" in str(outcome)
    _assert_no_secret(str(outcome))


@pytest.mark.parametrize("path", _FALLBACK_SUITES, ids=lambda p: p.name)
def test_a_marked_but_unreachable_url_fails_rather_than_skips(
    clean_env, recorder, path
):
    clean_env.setenv(
        "TEST_POSTGRES_URL", _url("ent1130_test", f"?sslpassword={QUERY_PW}")
    )
    kind, outcome = _import_outcome(path)
    assert kind == "failed", (kind, outcome)
    message = str(outcome)
    assert "TEST_POSTGRES_URL" in message and "'ent1130_test'" in message
    _assert_no_secret(message)
    # One probe, bounded: a black-holed host cannot stall collection.
    assert len(recorder.calls) == 1
    assert recorder.calls[0][1]["connect_args"]["connect_timeout"] > 0


# ---------------------------------------------------------------------------
# 5. Both conftests refuse the run at import
# ---------------------------------------------------------------------------


def _run_pytest(args, cwd, **env_overrides):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _PG_VARS and not k.startswith("PYTEST_")
    }
    env.update(env_overrides)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            *args,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


#: Collected by each root; neither imports the helper, so on a tree without
#: the conftest check they collect cleanly (rc 0) even with an unmarked URL.
_UNIT_TARGET = ["--collect-only", "unit/test_4439_httpcore_pinned.py"]
_ROOT_TARGET = ["--collect-only", "tests/test_audit_log_unit.py"]


@pytest.mark.parametrize(
    "var, database",
    [
        ("TEST_POSTGRES_URL", "trinity"),
        ("TRINITY_TEST_PG_URL", "postgres"),
        ("DATABASE_URL", "trinity"),
    ],
)
def test_the_unit_conftest_refuses_the_run(var, database):
    result = _run_pytest(
        _UNIT_TARGET, _TESTS, **{var: _url(database, f"?sslpassword={QUERY_PW}")}
    )
    out = result.stdout + result.stderr
    assert result.returncode != 0, out[-2000:]
    assert f"{var} names the database '{database}', which is not marked" in out, out[
        -2000:
    ]
    _assert_no_secret(out)


def test_the_unit_conftest_accepts_a_marked_database():
    result = _run_pytest(_UNIT_TARGET, _TESTS, TEST_POSTGRES_URL=_url("ent1130_test"))
    assert result.returncode == 0, (result.stdout + result.stderr)[-2000:]


def test_the_unit_conftest_refuses_before_xdist_starts_workers():
    pytest.importorskip("xdist")
    result = _run_pytest(
        ["-n", "2", "unit/test_4439_httpcore_pinned.py"],
        _TESTS,
        TEST_POSTGRES_URL=_url("trinity"),
    )
    out = result.stdout + result.stderr
    assert result.returncode != 0, out[-2000:]
    assert "TEST_POSTGRES_URL names the database 'trinity'" in out, out[-2000:]
    assert "passed" not in out and "workers" not in out, out[-2000:]
    _assert_no_secret(out)


def test_the_root_conftest_refuses_the_run():
    result = _run_pytest(
        _ROOT_TARGET,
        _REPO,
        TEST_POSTGRES_URL=_url("trinity", f"?sslpassword={QUERY_PW}"),
    )
    out = result.stdout + result.stderr
    assert result.returncode != 0, out[-2000:]
    assert (
        "TEST_POSTGRES_URL names the database 'trinity', which is not marked" in out
    ), out[-2000:]
    _assert_no_secret(out)


def test_the_root_conftest_accepts_a_marked_database():
    result = _run_pytest(_ROOT_TARGET, _REPO, TEST_POSTGRES_URL=_url("ent1130_test"))
    assert result.returncode == 0, (result.stdout + result.stderr)[-2000:]


# ---------------------------------------------------------------------------
# 6. db_harness: PostgreSQL only; an unmarked URL is refused before any change
# ---------------------------------------------------------------------------


def test_db_harness_refuses_an_unmarked_url_before_cloning(clean_env):
    import db_harness

    assert db_harness.available_backends() == ["postgres"]
    clean_env.setenv("TEST_POSTGRES_URL", _url("trinity"))
    with pytest.raises(pytest.UsageError) as exc:
        db_harness._clone_from_template()
    _assert_no_secret(str(exc.value))


class _RecordingEngine:
    def __init__(self, url):
        self.url = make_url(url)
        self.statements: list[str] = []

    def begin(self):
        engine = self

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, statement, *args):
                engine.statements.append(str(statement))

        return _Conn()


@pytest.mark.parametrize(
    "url, refused",
    [
        (_url("trinity"), True),
        (_url("trinity_test", "?dbname=trinity"), True),
        (_url("ent1130_test"), False),
    ],
)
def test_db_harness_checks_the_engine_before_dropping_the_schema(
    clean_env, url, refused
):
    import db.engine as engine_mod
    import db_harness

    engine = _RecordingEngine(url)
    # The engine a test points at mid-session (monkeypatch after the session
    # check ran) is what the reset would destroy, so it is what gets checked.
    clean_env.setattr(engine_mod, "get_engine", lambda *a, **k: engine)
    if refused:
        with pytest.raises(pytest.UsageError) as exc:
            db_harness._reset_postgres()
        assert engine.statements == []
        _assert_no_secret(str(exc.value))
    else:
        db_harness._reset_postgres()
        assert engine.statements == [
            "DROP SCHEMA IF EXISTS public CASCADE",
            "CREATE SCHEMA public",
        ]


# ---------------------------------------------------------------------------
# 7. CI's own databases pass the rule
# ---------------------------------------------------------------------------

_URL_ASSIGNMENT = re.compile(
    r"""\b(TEST_POSTGRES_URL|DATABASE_URL)\b\s*[:=]\s*["']?([a-z][a-z0-9+.-]*://[^"'\s]+)"""
)
_CI_SOURCES = [
    (".github/workflows/schema-parity.yml", {"TEST_POSTGRES_URL"}),
    (".github/workflows/pg-migrations.yml", {"DATABASE_URL"}),
    # #4175: the unit tier's server; conftest derives each process's
    # DATABASE_URL from it, so these name TEST_POSTGRES_URL only.
    (".github/workflows/backend-unit-test.yml", {"TEST_POSTGRES_URL"}),
    (".github/workflows/backend-unit-nightly.yml", {"TEST_POSTGRES_URL"}),
    (".github/workflows/dev-nightly.yml", {"TEST_POSTGRES_URL"}),
    ("tests/run-full.sh", {"TEST_POSTGRES_URL"}),
]


@pytest.mark.parametrize(
    "rel, expected_vars", _CI_SOURCES, ids=[s[0] for s in _CI_SOURCES]
)
def test_ci_database_names_pass_the_rule(rel, expected_vars):
    helper = _helper()
    text = (_REPO / rel).read_text()
    found = [
        (m.group(1), m.group(2).replace("${PG_PORT}", "55432"))
        for m in _URL_ASSIGNMENT.finditer(text)
    ]
    assert {
        var for var, _ in found
    } >= expected_vars, f"{rel}: expected URLs for {expected_vars}, found {found}"
    for var, value in found:
        assert helper.postgres_test_url(var, {var: value}) == value


# ---------------------------------------------------------------------------
# 8. Supplementary pin: no test file spells a fallback URL again
# ---------------------------------------------------------------------------

_GUARDED = {"TEST_POSTGRES_URL", "TRINITY_TEST_PG_URL"}


def _is_guarded_str(node) -> bool:
    return isinstance(node, ast.Constant) and node.value in _GUARDED


def _is_env_read(node) -> bool:
    """``os.getenv(V)`` / ``os.environ.get(V)`` / ``os.environ[V]`` for a guarded V."""
    if isinstance(node, ast.Call) and node.args and _is_guarded_str(node.args[0]):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        return name in {"getenv", "get"}
    if isinstance(node, ast.Subscript):
        return _is_guarded_str(node.slice)
    return False


def fallback_spellings(source: str) -> list[str]:
    """Every way a file gives a guarded variable a default value."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and node.args and _is_guarded_str(node.args[0]):
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            if name in {"getenv", "get"} and (len(node.args) > 1 or node.keywords):
                hits.append(f"line {node.lineno}: {name}() with a default")
            if name == "setdefault":
                hits.append(f"line {node.lineno}: setdefault()")
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Subscript) and _is_guarded_str(target.slice):
                    hits.append(f"line {node.lineno}: assignment into the environment")
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            if _is_env_read(node.values[0]) and any(
                isinstance(v, ast.Constant) and isinstance(v.value, str)
                for v in node.values[1:]
            ):
                hits.append(f"line {node.lineno}: `or` default")
    return hits


@pytest.mark.parametrize(
    "snippet",
    [
        'os.getenv("TEST_POSTGRES_URL", "postgresql://x/trinity")',
        'os.environ.get("TRINITY_TEST_PG_URL", default="postgresql://x/y")',
        'os.environ.setdefault("TEST_POSTGRES_URL", "postgresql://x/y")',
        'os.environ["TEST_POSTGRES_URL"] = "postgresql://x/y"',
        'URL = os.getenv("TEST_POSTGRES_URL") or "postgresql://x/y"',
        'URL = os.environ["TEST_POSTGRES_URL"] or "postgresql://x/y"',
    ],
)
def test_the_pin_sees_every_spelling(snippet):
    assert fallback_spellings(snippet), snippet


def test_the_pin_ignores_a_plain_read():
    assert (
        fallback_spellings(
            'os.getenv("TEST_POSTGRES_URL")\nos.environ["TEST_POSTGRES_URL"]'
        )
        == []
    )


# The harness module that derives each process's own database URLs from the
# one the run was given; it writes them into the environment by design.
_SETS_PROCESS_URLS = _TESTS / "pg_test_target.py"


def test_no_test_file_gives_a_postgres_url_variable_a_default():
    files = [
        p for p in _TESTS.rglob("*.py")
        if p.resolve() not in {Path(__file__).resolve(), _SETS_PROCESS_URLS.resolve()}
    ]
    assert len(files) > 1000
    offenders = {}
    for path in files:
        try:
            hits = fallback_spellings(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        if hits:
            offenders[str(path.relative_to(_REPO))] = hits
    assert offenders == {}
