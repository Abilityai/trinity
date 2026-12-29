"""A GitHub token that is not valid in an HTTP header never reaches an answer
or a log (abilityai/trinity-enterprise#1149).

A token pasted with an interior line break or control character used to pass
the platform-token save route (it checked the prefix only). httpx then refuses
the ``Authorization`` header by quoting it whole (``Illegal header value
b'Bearer <token>'``), and ``GitHubService`` copied that text into its
``GitHubError`` / result ``error``, which the git-initialize route answered
verbatim and ``validate_token_detailed`` wrote to the log.

What this file proves, through the real code:

(a) the two platform-token routes refuse such a token on save and on test,
    with the validator's existing message, store nothing and echo nothing;
(b) with such a token ALREADY stored (an old row), the real git-initialize and
    create-agent routes, the real ``GitHubService`` and real httpx, against a
    loopback listener standing in for the GitHub API (nothing leaves the
    machine), keep the token and every 8+ character run of it out of the
    response body and out of every captured log record;
(c) each ``GitHubService`` site on its own, and #3725's ``status`` handling
    against a real 403 answer;
(d) the git-initialize relay on its own, with a planted error text.

Token values are fake and are never printed: every check is computed into a
boolean first, so a failing assertion shows ``False``, not the text.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("cryptography")

os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEY", "ab" * 32)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

pytestmark = pytest.mark.unit


class _Fake(str):
    """A fake token whose repr hides it, so the arguments a failing test
    prints never carry one."""

    def __repr__(self):
        return "<fake token>"


HEAD = "ghp_" + "Fk1" * 12
TAIL = _Fake("TailFake9x")
CLEAN = _Fake("ghp_" + "Cl3" * 12)  # a charset-safe stored token
MARKER = "planted-ent1149-relay-text"
VALIDATOR_MESSAGE = (
    "github_pat contains characters that are not valid in a GitHub token "
    "(whitespace, line breaks or control characters). Copy the token again "
    "without surrounding whitespace."
)
INIT_PATH = "/api/agents/{agent_name}/git/initialize"


def _token(sep: str, tail: str = TAIL) -> str:
    return _Fake(HEAD + sep + tail)


# Interior characters `_validate_pat_secret` refuses (printable ASCII minus
# space is its whole alphabet).
REFUSED = {
    "lf": "\n", "cr": "\r", "crlf": "\r\n", "tab": "\t", "nul": "\x00",
    "vt": "\x0b", "ff": "\x0c", "esc": "\x1b", "del": "\x7f", "space": " ",
    "non_ascii": "é",
}
# Of those, the ones httpx 0.28.1 refuses as a header value by quoting it
# (`LocalProtocolError`). Tab, space, ESC and DEL are sent as they are; a
# non-ASCII character fails to encode before any connection.
HEADER_ERROR = {k: REFUSED[k] for k in ("lf", "cr", "crlf", "nul", "vt", "ff")}


# ---------------------------------------------------------------------------
# helpers: absence checks that never print the value
# ---------------------------------------------------------------------------

def _pieces(held: str) -> list[str]:
    """The value itself plus every run of 8+ characters no escaping rewrites."""
    return [held, held.strip(), *re.findall(r"[A-Za-z0-9_.~-]{8,}", held)]


def _leaks(text: str, held: str) -> bool:
    return any(p in text for p in _pieces(held))


def _record_text(record: logging.LogRecord) -> str:
    """A record as a handler would emit it, plus its raw message and args and
    the full rendering of any exception it carries (its chain included)."""
    fmt = logging.Formatter("%(name)s %(levelname)s %(message)s")
    parts = [fmt.format(record), repr(record.msg), repr(record.args)]
    args = record.args if isinstance(record.args, tuple) else (record.args,)
    excs = [a for a in args if isinstance(a, BaseException)]
    if record.exc_info and record.exc_info[1] is not None:
        excs.append(record.exc_info[1])
    for e in excs:
        parts.append("".join(traceback.format_exception(e)))
        for linked in (e.__context__, e.__cause__):
            if linked is not None:
                parts.append(repr(linked))
                parts.append("".join(traceback.format_exception(linked)))
    return "\n".join(parts)


def _capture(caplog) -> None:
    """Every record at DEBUG, except httpx's and httpcore's own transport
    traces, which the backend runs at WARNING (`logging_config.py`): httpcore's
    DEBUG trace repeats the refused header itself, and no backend log carries it."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.WARNING, logger="httpx")
    caplog.set_level(logging.WARNING, logger="httpcore")
    # pytest keeps a second handler whose text it prints under "Captured log"
    # when a test fails. Silence it for this test, so a regression that puts
    # the token back in a log line fails here without printing it.
    for handler in logging.getLogger().handlers:
        if handler is not caplog.handler and type(handler).__name__ == "LogCaptureHandler":
            handler.addFilter(lambda record: False)


def _logs(caplog) -> str:
    return "\n".join(_record_text(r) for r in caplog.records)


def _logged(caplog, needle: str) -> bool:
    return any(needle in _record_text(r) for r in caplog.records)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _live(name: str):
    # Other harnesses re-import these; resolve the module the routes read now.
    return importlib.import_module(name)


def _admin():
    from models import User
    return User(id=987654, username="ent1149-admin", email="ent1149@example.com", role="admin")


def _creator():
    from models import User
    return User(id=987655, username="ent1149-creator", email="ent1149c@example.com", role="creator")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def api(monkeypatch):
    """A loopback HTTP server standing in for the GitHub API. Every
    ``GitHubService`` the code builds points at it (``API_BASE`` is read at
    import, so the class attribute is patched). It answers ``state['status']``
    with ``state['body']``; a header-unsafe token never gets that far."""
    state = {"status": 401, "body": {"message": "Bad credentials"}, "paths": []}

    class _Handler(BaseHTTPRequestHandler):
        def _answer(self):
            state["paths"].append(self.path)
            n = int(self.headers.get("content-length") or 0)
            if n:
                self.rfile.read(n)
            body = json.dumps(state["body"]).encode()
            self.send_response(state["status"])
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _answer

        def log_message(self, *a):  # keep the server quiet
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    classes = {_live("services.github_service").GitHubService,
               _live("services.agent_service.crud").GitHubService,
               _live("services.agent_service.fork_to_own").GitHubService}
    for cls in classes:
        monkeypatch.setattr(cls, "API_BASE", base)
    yield state
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def stored(monkeypatch):
    """Write the platform token the way an old row holds it, restore after."""
    ss = _live("services.settings_service")
    monkeypatch.delenv("GITHUB_PAT", raising=False)
    prior = ss.get_stored_secret_setting("github_pat")
    yield lambda value: ss.set_secret_setting("github_pat", value)
    ss.clear_secret_setting("github_pat")
    if prior:
        ss.set_secret_setting("github_pat", prior)


def _override(app: FastAPI, route, user, agent_name: str = "a1") -> None:
    """Override the callables the route itself captured, by name."""
    for dep in route.dependant.dependencies:
        name = getattr(dep.call, "__name__", "")
        if name == "get_owned_agent_by_name":
            app.dependency_overrides[dep.call] = lambda: agent_name
        elif name in ("get_current_user", "require_person"):
            app.dependency_overrides[dep.call] = lambda: user


def _route(router, path: str, method: str):
    return next(r for r in router.routes
                if getattr(r, "path", "") == path and method in getattr(r, "methods", ()))


@pytest.fixture
def settings_http(monkeypatch, stored):
    """The real settings router with a real admin gate; the propagation and the
    audit write are recorded, the store is the conftest SQLite."""
    sr = _live("routers.settings")
    cr = _live("routers.settings.credentials")
    prop = _live("services.github_pat_propagation_service")
    calls = {"propagate": [], "clients": []}

    async def propagate(key):
        calls["propagate"].append(True)
        return SimpleNamespace(model_dump=lambda: {"updated": 0})

    class _Refused(Exception):
        pass

    def client_spy(*a, **k):
        calls["clients"].append(True)
        raise _Refused("no network in this test")

    monkeypatch.setattr(prop, "propagate_github_pat", propagate)
    audit = AsyncMock()
    monkeypatch.setattr(cr.platform_audit_service, "log", audit)
    monkeypatch.setattr(cr.httpx, "AsyncClient", client_spy)
    stored(CLEAN)  # a known-good prior value
    who = {"user": _admin()}
    app = FastAPI()
    app.include_router(sr.router)
    for path, method in (("/api/settings/api-keys/github", "PUT"),
                         ("/api/settings/api-keys/github/test", "POST")):
        for dep in _route(sr.router, path, method).dependant.dependencies:
            if getattr(dep.call, "__name__", "") == "get_current_user":
                app.dependency_overrides[dep.call] = lambda: who["user"]
    ss = _live("services.settings_service")
    with TestClient(app, raise_server_exceptions=False) as c:
        yield SimpleNamespace(http=c, calls=calls, audit=audit, who=who,
                              stored=lambda: ss.get_stored_secret_setting("github_pat"))


@pytest.fixture
def git_init(monkeypatch, api, stored):
    """The real git-initialize route for agent `a1`, owner and person gates
    overridden; the container and the git-config read are faked."""
    git = _live("routers.git")
    ds = _live("services.docker_service")
    ss = _live("services.settings_service")
    monkeypatch.setattr(ds, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(git.git_service, "get_agent_git_config", lambda name: None)
    per_agent = {"value": None}
    monkeypatch.setattr(ss.db, "get_agent_github_pat", lambda name: per_agent["value"])
    app = FastAPI()
    app.include_router(git.router)
    _override(app, _route(git.router, INIT_PATH, "POST"), _admin())

    def post(body=None):
        with TestClient(app, raise_server_exceptions=False) as c:
            return c.post("/api/agents/a1/git/initialize",
                          json=body or {"repo_owner": "acme", "repo_name": "r1", "create_repo": False})

    return SimpleNamespace(post=post, per_agent=per_agent, store=stored, api=api)


@pytest.fixture
def create(monkeypatch, api, stored):
    """The real `POST /api/agents`: its creator and capability gates, the real
    template-source policy, PAT resolver, `_validate_github_access` and
    `GitHubService`. Only the name / volume guards, the Redis touches, the
    catalog lookups and the template.yaml read are faked."""
    agents_router = _live("routers.agents")
    crud = _live("services.agent_service.crud")
    listing = _live("services.agent_skills_listing")
    guardrails = _live("services.guardrail_event_service")

    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(crud, "_check_name_availability", lambda config, *_a: None)
    monkeypatch.setattr(crud, "_guard_leftover_workspace_volume", nothing)
    monkeypatch.setattr(crud, "_guard_leftover_side_volumes", nothing)
    monkeypatch.setattr(crud, "clear_agent_breakers", lambda name: None)
    monkeypatch.setattr(listing, "forget", lambda name: None)
    monkeypatch.setattr(guardrails, "clear_reporter", lambda name: None)
    monkeypatch.setattr(crud, "_enforce_role_quota", lambda config, user: None)
    monkeypatch.setattr(crud, "validate_base_image", lambda image: None)
    monkeypatch.setattr(crud, "get_github_template", lambda lookup: None)
    monkeypatch.setattr(crud, "is_catalog_github_template", lambda repo: False)
    monkeypatch.setattr(crud, "fetch_template_metadata_result_for_create",
                        lambda repo, pat=None, ref=None: ({}, "HTTP 404"))
    per_user = {"value": None}
    monkeypatch.setattr(crud.db, "get_user_github_pat", lambda uid: per_user["value"])

    app = FastAPI()
    app.include_router(agents_router.router)
    app.dependency_overrides[agents_router.get_current_user] = _admin

    def post():
        with TestClient(app, raise_server_exceptions=False) as c:
            return c.post("/api/agents", json={"name": "e1149", "template": "github:acme/tpl"})

    return SimpleNamespace(post=post, per_user=per_user, store=stored, api=api)


# ---------------------------------------------------------------------------
# (a) save-time refusal, through HTTP
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sep", REFUSED.values(), ids=REFUSED.keys())
def test_saving_a_platform_token_with_an_interior_bad_character_is_refused(settings_http, sep):
    bad = _token(sep)
    resp = settings_http.http.put("/api/settings/api-keys/github", json={"api_key": bad})
    assert resp.status_code == 400
    same_message = resp.json().get("detail") == VALIDATOR_MESSAGE
    assert same_message
    unchanged = settings_http.stored() == CLEAN
    assert unchanged
    assert settings_http.calls["propagate"] == []
    settings_http.audit.assert_not_called()
    echoed = _leaks(resp.text, bad)
    assert echoed is False


@pytest.mark.parametrize("sep", REFUSED.values(), ids=REFUSED.keys())
def test_testing_a_platform_token_with_an_interior_bad_character_is_refused(settings_http, sep):
    bad = _token(sep)
    resp = settings_http.http.post("/api/settings/api-keys/github/test", json={"api_key": bad})
    assert resp.status_code == 200
    out = resp.json()
    refused = out.get("valid") is False and out.get("error") == VALIDATOR_MESSAGE
    assert refused
    # Refused before any HTTP client exists: nothing is sent anywhere.
    assert settings_http.calls["clients"] == []
    echoed = _leaks(resp.text, bad)
    assert echoed is False


@pytest.mark.parametrize("value", [_Fake(CLEAN.replace("Cl3", "Ok7") + "\n"), _Fake("  " + CLEAN.replace("Cl3", "Ok7") + " ")],
                         ids=["trailing-newline", "surrounding-spaces"])
def test_edge_whitespace_is_still_stripped_and_accepted(settings_http, value):
    resp = settings_http.http.put("/api/settings/api-keys/github", json={"api_key": value})
    assert resp.status_code == 200
    stripped = settings_http.stored() == value.strip()
    assert stripped
    assert settings_http.calls["propagate"] == [True]
    resp = settings_http.http.post("/api/settings/api-keys/github/test", json={"api_key": value})
    assert settings_http.calls["clients"] == [True]  # reached the client


@pytest.mark.parametrize("method, path", [("PUT", "/api/settings/api-keys/github"),
                                          ("POST", "/api/settings/api-keys/github/test")])
def test_a_non_admin_gets_403_not_the_validation_answer(settings_http, method, path):
    settings_http.who["user"] = _creator()
    resp = settings_http.http.request(method, path, json={"api_key": _token("\n")})
    assert resp.status_code == 403
    validation_answer = "not valid in a GitHub token" in resp.text
    assert validation_answer is False
    kept = settings_http.stored() == CLEAN
    assert kept


@pytest.mark.parametrize("method, path, status", [("PUT", "/api/settings/api-keys/github", 400),
                                                  ("POST", "/api/settings/api-keys/github/test", 200)])
def test_the_refusal_text_is_fixed_never_an_exception(settings_http, monkeypatch, method, path, status):
    """The two routes answer a refusal from fixed text, not from the text of an
    exception raised underneath: a planted error carrying a marker and the
    token reaches neither answer."""
    bad = _token("\n")

    def planted(v):
        raise ValueError(f"{MARKER} {v.get_secret_value()}")

    monkeypatch.setattr(_live("models"), "_validate_pat_secret", planted)
    resp = settings_http.http.request(method, path, json={"api_key": bad})
    assert resp.status_code == status
    answered = (MARKER in resp.text) or _leaks(resp.text, bad)
    assert answered is False
    same_message = VALIDATOR_MESSAGE in resp.text
    assert same_message
    kept = settings_http.stored() == CLEAN
    assert kept


# ---------------------------------------------------------------------------
# (b) a stored bad token, the real routes end to end
# ---------------------------------------------------------------------------

def _assert_absent(resp, caplog, held: str, tail: str = TAIL) -> None:
    body_leak = _leaks(resp.text, held) or (tail in resp.text)
    assert body_leak is False
    logs = _logs(caplog)
    log_leak = _leaks(logs, held) or (tail in logs)
    assert log_leak is False


@pytest.mark.parametrize("sep", HEADER_ERROR.values(), ids=HEADER_ERROR.keys())
def test_git_initialize_with_a_stored_bad_platform_token_keeps_it_out(git_init, caplog, sep):
    bad = _token(sep)
    git_init.store(bad)
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 400
    worded = resp.json()["detail"].startswith("Failed to initialize GitHub sync (GitHubError")
    assert worded
    _assert_absent(resp, caplog, bad)
    # The detail moved to the log, it did not vanish.
    assert _logged(caplog, "LocalProtocolError")


def test_create_agent_with_a_stored_bad_platform_token_keeps_it_out(create, caplog):
    """GREEN on dev: abilityai/trinity#4284 already fixed this relay. A
    regression pin, proven by mutation (see the commit's proof)."""
    bad = _token("\n")
    create.store(bad)
    _capture(caplog)
    resp = create.post()
    assert resp.status_code == 502
    worded = resp.json()["detail"] == (
        "Failed to validate GitHub repository access (GitHubError — details in backend logs)")
    assert worded
    _assert_absent(resp, caplog, bad)
    assert _logged(caplog, "LocalProtocolError")


# ---------------------------------------------------------------------------
# (c) GitHubService, real httpx over loopback
# ---------------------------------------------------------------------------

def _service(pat: str):
    return _live("services.github_service").GitHubService(pat)


def _raised(coro):
    try:
        _run(coro)
    except Exception as e:  # noqa: BLE001 — the error under test
        return e
    return None


@pytest.mark.parametrize("call, prefix", [
    (lambda gh: gh.check_repo_exists("acme", "r1"), "Network error"),
    (lambda gh: gh.list_branches("acme/r1"), "Network error listing branches"),
    (lambda gh: gh.get_branch_sha("acme/r1", "main"), "Network error reading branch"),
], ids=["check_repo_exists", "list_branches", "get_branch_sha"])
def test_github_service_network_error_carries_the_class_only(api, caplog, call, prefix):
    gs = _live("services.github_service")
    bad = _token("\n")
    _capture(caplog)
    e = _raised(call(_service(bad)))
    assert isinstance(e, gs.GitHubError)
    exact = str(e) == f"{prefix}: LocalProtocolError"
    assert exact
    assert e.status is None
    # Detached from the httpx error: nothing in the chain holds its text.
    assert e.__cause__ is None and e.__context__ is None
    rendered = "".join(traceback.format_exception(e))
    chain_leak = _leaks(rendered, bad) or (TAIL in rendered)
    assert chain_leak is False
    log_leak = _leaks(_logs(caplog), bad)
    assert log_leak is False
    assert any(r.name == "services.github_service" and "LocalProtocolError" in _record_text(r)
               for r in caplog.records)


def test_create_repository_network_error_carries_the_class_only(api, caplog, monkeypatch):
    gs = _live("services.github_service")

    async def user(self, owner):
        return gs.OwnerType.USER

    # Without this the owner lookup swallows the same header error first.
    monkeypatch.setattr(gs.GitHubService, "get_owner_type", user)
    bad = _token("\n")
    _capture(caplog)
    result = _run(_service(bad).create_repository("acme", "r1"))
    assert result.success is False
    exact = result.error == "Network error: LocalProtocolError"
    assert exact
    log_leak = _leaks(_logs(caplog), bad)
    assert log_leak is False
    assert _logged(caplog, "LocalProtocolError")


def test_validate_token_detailed_logs_no_part_of_the_token(api, caplog):
    bad = _token("\n")
    _capture(caplog)
    assert _run(_service(bad).validate_token_detailed()) == ("unreachable", None)
    log_leak = _leaks(_logs(caplog), bad)
    assert log_leak is False
    assert any(r.name == "services.github_service" and "LocalProtocolError" in _record_text(r)
               for r in caplog.records)


@pytest.mark.parametrize("status", [403, 500, 401])
def test_check_repo_exists_keeps_githubs_status_on_a_real_answer(api, status):
    """#3725 reads `GitHubError.status`; a real non-200 answer keeps it."""
    gs = _live("services.github_service")
    api["status"] = status
    e = _raised(_service(CLEAN).check_repo_exists("acme", "r1"))
    assert isinstance(e, gs.GitHubError)
    assert e.status == status
    worded = str(e) == f"GitHub API error: {status}"
    assert worded
    assert e.__context__ is None


def test_check_repo_exists_404_and_200_are_unchanged(api):
    api["status"] = 404
    assert _run(_service(CLEAN).check_repo_exists("acme", "r1")).exists is False
    api["status"], api["body"] = 200, {"private": True, "default_branch": "dev"}
    info = _run(_service(CLEAN).check_repo_exists("acme", "r1"))
    assert (info.exists, info.private, info.default_branch) == (True, True, "dev")


@pytest.mark.parametrize("outcome, code", [("ok", None), ("denied", 502)])
def test_3725_recheck_runs_on_a_real_403(api, monkeypatch, outcome, code):
    """The real service's 403 reaches crud's status read: the git transport
    re-check runs and decides, exactly as before."""
    from fastapi import HTTPException
    crud = _live("services.agent_service.crud")
    api["status"] = 403
    seen = []

    async def probe(repo, pat, ref):
        seen.append(repo)
        return outcome, None

    monkeypatch.setattr(crud.git_service, "probe_tokened_repo_access", probe)
    config = SimpleNamespace(source_branch=None)
    e = _raised(crud._validate_github_access(config, "acme/r1", CLEAN))
    assert seen == ["acme/r1"]
    if code is None:
        assert e is None
    else:
        assert isinstance(e, HTTPException) and e.status_code == code
        named = "HTTP 403" in e.detail
        assert named


# ---------------------------------------------------------------------------
# (d) the git-initialize relay on its own
# ---------------------------------------------------------------------------

def test_git_initialize_relays_no_github_error_text(git_init, caplog, monkeypatch):
    """A `GitHubError` whose text carries a marker and the held token: the
    answer keeps neither, the log keeps the marker and masks the token."""
    gs = _live("services.github_service")

    class _GH:
        def __init__(self, pat):
            self.pat = pat

        async def check_repo_exists(self, owner, name):
            raise gs.GitHubError(f"Network error: {MARKER} Bearer {self.pat}")

    monkeypatch.setattr(gs, "GitHubService", _GH)
    git_init.store(CLEAN)
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 400
    answered = (MARKER in resp.text) or _leaks(resp.text, CLEAN)
    assert answered is False
    assert _logged(caplog, MARKER)
    log_leak = _leaks(_logs(caplog), CLEAN)
    assert log_leak is False


# ---------------------------------------------------------------------------
# break-it: other ways in
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sep", ["\t", " ", "\x7f", "\x1b"], ids=["tab", "space", "del", "esc"])
def test_a_stored_token_httpx_sends_answers_github_status_only(git_init, caplog, sep):
    """httpx sends these; GitHub (here: the stand-in) refuses the token."""
    bad = _token(sep)
    git_init.store(bad)
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 400
    named = "401" in resp.json()["detail"]  # GitHub's status, either wording
    assert named
    _assert_absent(resp, caplog, bad)


def test_a_stored_non_ascii_token_answers_the_class_only(git_init, caplog):
    bad = _token("é")
    git_init.store(bad)
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 500
    named = "UnicodeEncodeError" in resp.json()["detail"]
    assert named
    _assert_absent(resp, caplog, bad)


def test_git_initialize_with_a_bad_per_agent_token_keeps_it_out(git_init, caplog):
    bad = _token("\n")
    git_init.store(CLEAN)
    git_init.per_agent["value"] = bad
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 400
    _assert_absent(resp, caplog, bad)


def test_git_initialize_create_repo_result_error_keeps_it_out(git_init, caplog, monkeypatch):
    """The result-object path: the repo does not exist, the POST that would
    create it fails on the header, and the route answers `result.error`."""
    gs = _live("services.github_service")

    async def missing(self, owner, name):
        return gs.GitHubRepoInfo(exists=False, full_name=f"{owner}/{name}", owner=owner, name=name)

    async def user(self, owner):
        return gs.OwnerType.USER

    monkeypatch.setattr(gs.GitHubService, "check_repo_exists", missing)
    monkeypatch.setattr(gs.GitHubService, "get_owner_type", user)
    bad = _token("\r\n")
    git_init.store(bad)
    _capture(caplog)
    resp = git_init.post({"repo_owner": "acme", "repo_name": "r1", "create_repo": True})
    assert resp.status_code == 400
    worded = resp.json()["detail"] == "Failed to create repository: Network error: LocalProtocolError"
    assert worded
    _assert_absent(resp, caplog, bad)


@pytest.mark.parametrize("extra", ["\\", "'"], ids=["backslash", "quote"])
def test_a_token_whose_bytes_repr_differs_from_its_text(git_init, caplog, extra):
    """httpx quotes the header as `bytes`; a backslash is doubled and a quote
    switches the quoting, so a scrub of the raw text alone would miss it."""
    bad = _Fake(HEAD + extra + "Mid8Fake7Q" + "\n" + TAIL)
    git_init.store(bad)
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 400
    _assert_absent(resp, caplog, bad)
    assert _logged(caplog, "LocalProtocolError")


def test_a_very_long_token(git_init, caplog):
    bad = _Fake("ghp_" + "Lg5" * 3000 + "\n" + TAIL)
    git_init.store(bad)
    _capture(caplog)
    resp = git_init.post()
    assert resp.status_code == 400
    _assert_absent(resp, caplog, bad)


def test_a_short_tail_after_the_break_is_not_logged(api, caplog):
    tail = "Zq7"
    bad = _Fake(HEAD + "\n" + tail)
    _capture(caplog)
    _raised(_service(bad).check_repo_exists("acme", "r1"))
    logs = _logs(caplog)
    short_tail_shown = ("\\n" + tail) in logs
    assert short_tail_shown is False
    log_leak = _leaks(logs, bad)
    assert log_leak is False
    assert _logged(caplog, "LocalProtocolError")


def test_create_agent_with_a_bad_per_user_token_keeps_it_out(create, caplog):
    """The per-user tier reads the token's GitHub login first
    (`validate_token_detailed`), then validates repository access."""
    bad = _token("\n")
    create.store(CLEAN)
    create.per_user["value"] = bad
    _capture(caplog)
    resp = create.post()
    assert resp.status_code == 502
    _assert_absent(resp, caplog, bad)


def test_saving_a_bad_personal_token_logs_no_part_of_it(api, caplog, monkeypatch):
    """`PUT /api/users/me/github-pat` verifies against GitHub before storing:
    still the 503 it answered before, and now a clean log."""
    users = _live("routers.users")
    app = FastAPI()
    app.include_router(users.router)
    for dep in _route(users.router, "/api/users/me/github-pat", "PUT").dependant.dependencies:
        if getattr(dep.call, "__name__", "") in ("require_interactive", "get_current_user"):
            app.dependency_overrides[dep.call] = _admin
    stored_rows = []
    monkeypatch.setattr(users.db, "set_user_github_pat", lambda uid, pat: stored_rows.append(uid) or True)
    bad = _token("\n")
    _capture(caplog)
    with TestClient(app, raise_server_exceptions=False) as c:
        resp = c.put("/api/users/me/github-pat", json={"pat": bad})
    assert resp.status_code == 503
    assert stored_rows == []
    _assert_absent(resp, caplog, bad)


@pytest.mark.parametrize("which", ["template_tip_branch", "destination_branches"])
def test_fork_to_own_branch_reads_keep_the_token_out(api, caplog, monkeypatch, which):
    """`get_branch_sha` and `list_branches` reached through fork-to-own's own
    callers, with the real service (the existence check answered first)."""
    from fastapi import HTTPException
    gs = _live("services.github_service")
    fork = _live("services.agent_service.fork_to_own")

    async def exists(self, owner, name):
        return gs.GitHubRepoInfo(exists=True, full_name=f"{owner}/{name}", owner=owner,
                                 name=name, default_branch="main")

    monkeypatch.setattr(gs.GitHubService, "check_repo_exists", exists)
    bad = _token("\n")
    _capture(caplog)
    if which == "template_tip_branch":
        e = _raised(fork._resolve_template_tip("acme/tpl", bad))
    else:
        e = _raised(fork.inspect_or_create_destination_repo(
            fork.GitHubService(bad), "me/dest", "me", private=True, description="d", user_pat=bad))
    assert isinstance(e, HTTPException) and e.status_code == 502
    detail = json.dumps(e.detail)
    leaked = _leaks(detail, bad) or (TAIL in detail) or _leaks(_logs(caplog), bad) or (TAIL in _logs(caplog))
    assert leaked is False
