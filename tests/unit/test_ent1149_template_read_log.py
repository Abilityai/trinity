"""The template.yaml metadata read keeps a header-unsafe token out of its
reason and out of the log (abilityai/trinity-enterprise#1149).

``template_service._fetch_template_yaml_result`` sends the resolved GitHub
token in an ``Authorization`` header. For a token stored before the save-time
check, one holding a line break or control character, httpx refuses the header
by quoting it whole (``Illegal header value b'Bearer <token>'``). The read used
to return ``f"{type(e).__name__}: {e}"`` as its reason, which the catalog path
and the create path both log at WARNING.

These tests drive the real read, its two logging callers and the create-path
caller with the real httpx client. A request hook sends every request to a
loopback listener instead of GitHub, so nothing leaves the machine. Token
values are fake and never printed: each check is computed into a boolean.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import os
import re
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("cryptography")

os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEY", "ab" * 32)

pytestmark = pytest.mark.unit

_RealClient = httpx.Client


class _Fake(str):
    """A fake token whose repr hides it."""

    def __repr__(self):
        return "<fake token>"


HEAD = "ghp_" + "Tq4" * 12
TAIL = "TailFake9x"
CLEAN = _Fake("ghp_" + "Cl3" * 12)
REPO = "acme/tpl"
SHA = "0123456789abcdef0123456789abcdef01234567"

# A line break, a carriage return, another control character, and all three.
SEPS = {"lf": "\n", "cr": "\r", "vt": "\x0b", "lf_cr_ff": "\n\r\x0c"}


def _token(sep: str, tail: str = TAIL) -> str:
    return _Fake(HEAD + sep + tail)


def _pieces(held: str) -> list[str]:
    return [held, held.strip(), *re.findall(r"[A-Za-z0-9_.~-]{8,}", held)]


def _leaks(text: str, held: str) -> bool:
    return any(p in text for p in _pieces(held))


def _record_text(record: logging.LogRecord) -> str:
    """A record as a handler emits it, plus its raw message and args and the
    full rendering of any exception it carries, its chain included."""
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
    # httpx / httpcore run at WARNING in the backend (`logging_config.py`).
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.WARNING, logger="httpx")
    caplog.set_level(logging.WARNING, logger="httpcore")
    # `set_level` also sets the capture handler's level; keep it at DEBUG.
    caplog.handler.setLevel(logging.DEBUG)
    # pytest keeps a second handler whose text it prints under "Captured log"
    # when a test fails. Silence it for this test, so a regression that puts
    # the token back in a log line fails here without printing it.
    for handler in logging.getLogger().handlers:
        if handler is not caplog.handler and type(handler).__name__ == "LogCaptureHandler":
            handler.addFilter(lambda record: False)


def _logs(caplog) -> str:
    return "\n".join(_record_text(r) for r in caplog.records)


def _count(caplog, needle: str) -> int:
    return sum(needle in _record_text(r) for r in caplog.records)


def _ts():
    return importlib.import_module("services.template_service")


def _yaml_body(text: str) -> dict:
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


@pytest.fixture
def github(monkeypatch):
    """A loopback listener standing in for api.github.com and
    raw.githubusercontent.com. ``httpx.Client`` is the real class with one
    request hook that records the intended host and rewrites the URL to the
    listener; the headers, the client and the transport are httpx's own."""
    state = {"status": 404, "body": {"message": "Not Found"}, "raw": None,
             "hosts": [], "paths": [], "auth": []}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["paths"].append(self.path)
            state["auth"].append(self.headers.get("authorization"))
            if state["raw"] is not None:
                body = state["raw"].encode()
                ctype = "text/plain"
            else:
                body = json.dumps(state["body"]).encode()
                ctype = "application/json"
            self.send_response(state["status"])
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    state["port"] = srv.server_address[1]

    def rewrite(request):
        state["hosts"].append(request.url.host)
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=state["port"])

    class _Client(_RealClient):
        def __init__(self, *a, **k):
            k.setdefault("event_hooks", {"request": [rewrite]})
            super().__init__(*a, **k)

    monkeypatch.setattr(_ts().httpx, "Client", _Client)
    yield state
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def clean_cache():
    ts = _ts()
    ts._metadata_cache.clear()
    yield
    ts._metadata_cache.clear()


def _hidden(reason):
    """The reason with a repr that hides it: pytest prints a failing helper's
    arguments, and on unfixed code the reason carries the token."""
    return reason if reason is None else _Fake(reason)


def _assert_reason_and_logs_clean(reason, caplog, bad, expected="LocalProtocolError"):
    """Absence first, then the reason's exact text, each as a boolean so a
    failure never prints the reason (on unfixed code it carries the token)."""
    reason_leak = _leaks(reason or "", bad)
    assert reason_leak is False
    log_leak = _leaks(_logs(caplog), bad)
    assert log_leak is False
    if expected is not None:
        reason_is_expected = reason == expected
        assert reason_is_expected is True
    ts = _ts()
    assert ts.metadata_reason_is_unreadable(reason) is True
    assert ts.metadata_reason_is_token_rejection(reason) is False


# ---------------------------------------------------------------------------
# The read itself: default branch, and pinned to a SHA
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ref", [None, SHA], ids=["default_branch", "by_sha"])
@pytest.mark.parametrize("sep", SEPS.values(), ids=SEPS.keys())
def test_read_with_a_header_unsafe_token_names_the_class_only(github, caplog, sep, ref):
    bad = _token(sep)
    _capture(caplog)
    metadata, reason = _ts()._fetch_template_yaml_result(REPO, bad, ref)
    assert metadata == {}
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)
    # The detail is kept once, masked, and no request reached the listener.
    assert _count(caplog, "Illegal header value") == 1
    assert github["paths"] == []
    assert github["hosts"] == ["api.github.com"]


@pytest.mark.parametrize("sep", SEPS.values(), ids=SEPS.keys())
def test_catalog_log_site_keeps_the_token_out(github, caplog, sep):
    bad = _token(sep)
    _capture(caplog)
    metadata, reason = _ts()._fetch_template_yaml_logged(REPO, bad)
    assert metadata == {}
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)
    assert _count(caplog, "Failed to fetch template.yaml for acme/tpl: LocalProtocolError") == 1


@pytest.mark.parametrize("ref", [None, SHA], ids=["default_branch", "by_sha"])
@pytest.mark.parametrize("sep", SEPS.values(), ids=SEPS.keys())
def test_create_log_site_keeps_the_token_out(github, caplog, sep, ref):
    bad = _token(sep)
    _capture(caplog)
    metadata, reason = _ts().fetch_template_metadata_result_for_create(REPO, pat=bad, ref=ref)
    assert metadata == {}
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)
    assert _count(caplog, "Could not read template.yaml for acme/tpl") == 1


# ---------------------------------------------------------------------------
# Real callers: the catalog with the stored platform token, and creation
# ---------------------------------------------------------------------------

@pytest.fixture
def stored(monkeypatch):
    """Write the platform token the way an old row holds it, restore after."""
    ss = importlib.import_module("services.settings_service")
    monkeypatch.delenv("GITHUB_PAT", raising=False)
    prior = ss.get_stored_secret_setting("github_pat")
    yield lambda value: ss.set_secret_setting("github_pat", value)
    ss.clear_secret_setting("github_pat")
    if prior:
        ss.set_secret_setting("github_pat", prior)


def test_catalog_entry_with_a_stored_bad_platform_token(github, caplog, stored, clean_cache):
    bad = _token("\n")
    stored(bad)
    _capture(caplog)
    ts = _ts()
    entry = ts.get_github_template(f"github:{REPO}")
    assert entry is not None
    assert entry["metadata_unavailable"] is True
    reason = ts._metadata_reason_from_cache(REPO)
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)
    entry_leak = _leaks(json.dumps(entry, default=str), bad)
    assert entry_leak is False


def test_catalog_batch_fetch_with_a_stored_bad_platform_token(github, caplog, stored, clean_cache):
    bad = _token("\r")
    stored(bad)
    _capture(caplog)
    ts = _ts()
    assert ts._fetch_all_metadata([REPO]) == {REPO: {}}
    reason = ts._metadata_reason_from_cache(REPO)
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)


def test_create_path_source_read_keeps_the_token_out(github, caplog, monkeypatch):
    """`crud._read_source_template`, the creation read, with no other token
    tier and the credential-free step skipped (it would run `git ls-remote`)."""
    crud = importlib.import_module("services.agent_service.crud")
    monkeypatch.setattr(crud, "resolve_github_pat_candidates", lambda owner_id=None: [])
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://git.example.invalid")
    bad = _token("\x0b")
    _capture(caplog)
    loop = asyncio.new_event_loop()
    try:
        read = loop.run_until_complete(
            crud._read_source_template(REPO, bad, "main", tier="global"))
    finally:
        loop.close()
    _assert_reason_and_logs_clean(_hidden(read.preferred_reason), caplog, bad)
    assert read.attempts[0] == {"tier": "global", "status": "network error"}
    detail_leak = _leaks(repr(read.attempts) + str(read.reason), bad)
    assert detail_leak is False


# ---------------------------------------------------------------------------
# Controls: a request that gets an answer reads exactly as before
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ref", [None, SHA], ids=["default_branch", "by_sha"])
@pytest.mark.parametrize("status", [404, 401, 403, 500, 302])
def test_an_answered_request_keeps_its_http_reason(github, caplog, status, ref):
    github["status"] = status
    _capture(caplog)
    ts = _ts()
    metadata, reason = ts._fetch_template_yaml_logged(REPO, CLEAN, ref)
    assert (metadata, reason) == ({}, f"HTTP {status}")
    sent_clean = github["auth"] == [f"Bearer {CLEAN}"]
    assert sent_clean is True
    assert github["paths"] == ["/repos/acme/tpl/contents/template.yaml"
                               + (f"?ref={SHA}" if ref else "")]
    messages = [(r.levelno, r.getMessage()) for r in caplog.records
                if r.name == "services.template_service"]
    assert messages == [(logging.DEBUG, f"template.yaml not found for acme/tpl (HTTP {status})")]
    assert ts.metadata_reason_is_unreadable(reason) is (status != 404)
    assert ts.metadata_reason_is_token_rejection(reason) is (status in (401, 403))


def test_a_200_reads_the_document(github, caplog):
    github["status"] = 200
    github["body"] = _yaml_body("display_name: Fixture\n")
    _capture(caplog)
    assert _ts()._fetch_template_yaml_logged(REPO, CLEAN) == ({"display_name": "Fixture"}, None)
    assert [r for r in caplog.records if r.name == "services.template_service"] == []


def test_a_parse_refusal_reason_is_unchanged(github):
    github["status"] = 200
    github["body"] = _yaml_body("a: 1\na: 2\n")
    _, reason = _ts()._fetch_template_yaml_result(REPO, CLEAN)
    assert reason.startswith("template_duplicate_key: ")


def test_a_malformed_answer_keeps_its_diagnostic(github):
    """An exception that is not a request failure cannot carry the header,
    so its text stays in the reason."""
    github["status"] = 200
    github["body"] = {"no_content": True}
    assert _ts()._fetch_template_yaml_result(REPO, CLEAN) == ({}, "KeyError: 'content'")


def test_a_refused_connection_names_the_class(github, caplog):
    github["port"] = 1  # nothing listens there
    _capture(caplog)
    metadata, reason = _ts()._fetch_template_yaml_logged(REPO, CLEAN)
    assert (metadata, reason) == ({}, "ConnectError")
    assert _count(caplog, "Connection refused") == 1


# ---------------------------------------------------------------------------
# Other ways in
# ---------------------------------------------------------------------------

def test_a_non_ascii_token_is_refused_before_any_request(github, caplog):
    """A non-ASCII character fails to encode (`UnicodeEncodeError`), not a
    request error. Its text names the character and position only."""
    bad = _token("é")
    _capture(caplog)
    metadata, reason = _ts()._fetch_template_yaml_logged(REPO, bad)
    assert metadata == {}
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad, expected=None)
    named = reason.startswith("UnicodeEncodeError: 'ascii' codec can't encode")
    assert named is True
    assert github["paths"] == []


@pytest.mark.parametrize("head_len", [146, 3000])
def test_a_long_token_is_not_cut_into_the_create_warning(github, caplog, head_len):
    """146: the 200-character cut of the create WARNING lands inside the tail
    after the break; 3000: a very long token."""
    bad = _Fake("ghp_" + ("Lg5" * head_len)[: head_len - 4] + "\n" + TAIL)
    _capture(caplog)
    _, reason = _ts().fetch_template_metadata_result_for_create(REPO, pat=bad)
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)


def test_a_forwarding_proxy_from_the_environment(github, caplog, monkeypatch):
    """With HTTP_PROXY set, httpx sends the request to the proxy instead; the
    header is refused there the same way."""
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{github['port']}")
    monkeypatch.setenv("NO_PROXY", "")
    bad = _token("\n")
    _capture(caplog)
    _, reason = _ts()._fetch_template_yaml_logged(REPO, bad)
    _assert_reason_and_logs_clean(_hidden(reason), caplog, bad)


def test_the_credential_free_read_sends_no_token(github, caplog):
    """`_fetch_template_yaml_raw_result` sends no Authorization header, so its
    reason format is left as it is."""
    github["status"] = 200
    github["raw"] = "display_name: Raw\n"
    ts = _ts()
    assert ts._fetch_template_yaml_raw_result(REPO, SHA) == ({"display_name": "Raw"}, None)
    assert github["auth"] == [None]
    assert github["hosts"] == ["raw.githubusercontent.com"]
    github["port"] = 1
    _, reason = ts._fetch_template_yaml_raw_result(REPO, SHA)
    assert reason.startswith("ConnectError: ")
