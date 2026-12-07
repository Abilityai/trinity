"""#4971: no unit test reaches the network (tests/network_guard.py).

The in-process tests exercise the guard's rules on real sockets: each first
asserts the guard is active, so a broken guard fails here before anything could
leave the machine, and consumes the refusals it caused (they are the subject of
the test, not a failure of it). The wiring in tests/unit/conftest.py, which
fails a test whose code swallowed the refusal, is driven end to end through
sample files run in a subprocess.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

_UNIT = Path(__file__).resolve().parent
ng = sys.modules.get("network_guard")


@pytest.fixture()
def guard():
    assert ng is not None and ng.active, "tests/network_guard.py is not installed for this run"
    ng.consume_violations()
    yield ng
    ng.consume_violations()


def _one_record(guard, *needles):
    records = guard.consume_violations()
    assert len(records) == 1, records
    for needle in needles:
        assert needle in records[0], records[0]
    return records[0]


@pytest.mark.parametrize("host", ["api.github.com", b"api.github.com"], ids=["str", "bytes"])
def test_a_lookup_of_a_public_name_is_refused_and_recorded(guard, host, request):
    with pytest.raises(socket.gaierror) as refused:
        socket.getaddrinfo(host, 443)
    assert "tests/network_guard.py" in str(refused.value)
    _one_record(guard, "a lookup of api.github.com:443", request.node.nodeid, "#4971")


def test_a_connect_to_a_public_address_is_refused_and_recorded(guard):
    with pytest.raises(ConnectionRefusedError) as refused:
        socket.create_connection(("8.8.8.8", 53), timeout=1)
    assert "tests/network_guard.py" in str(refused.value)
    _one_record(guard, "a connect to 8.8.8.8:53")


def test_httpx_sees_the_refusal_as_an_ordinary_connect_error(guard):
    """Sync and async (anyio hands the host over as bytes): `except httpx.HTTPError`
    still catches it, so production code takes its offline path."""
    with pytest.raises(httpx.ConnectError):
        httpx.get("https://api.github.com/", timeout=5)
    _one_record(guard, "a lookup of api.github.com:443")

    async def fetch():
        async with httpx.AsyncClient(timeout=5) as client:
            await client.get("https://api.github.com/")

    with pytest.raises(httpx.HTTPError):
        asyncio.run(fetch())
    _one_record(guard, "a lookup of api.github.com:443")


def test_loopback_is_allowed(guard):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        with socket.create_connection(server.getsockname(), timeout=2):
            pass
        assert socket.getaddrinfo("localhost", 80)
        assert socket.getaddrinfo("127.0.0.1", 80)
    finally:
        server.close()
    assert guard.consume_violations() == []


@pytest.mark.parametrize("host", ["redis", "agent-foo", "x.invalid", "host.example", "svc.test", "example.com",
                                  "box.local", "host.docker.internal"])
def test_a_name_that_cannot_be_on_the_internet_fails_like_no_network_and_is_not_recorded(guard, host):
    with pytest.raises(socket.gaierror) as refused:
        socket.getaddrinfo(host, 6379)
    assert refused.value.errno == socket.EAI_NONAME
    with pytest.raises(socket.gaierror):
        socket.create_connection((host, 6379), timeout=1)
    assert guard.consume_violations() == []


def test_an_ip_literal_lookup_and_a_documentation_udp_connect_are_allowed(guard):
    assert socket.getaddrinfo("192.0.2.1", None)
    assert socket.getaddrinfo("8.8.8.8", 53)          # a literal: no query is sent
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        udp.connect(("192.0.2.1", 9))                 # sends nothing
    except guard.ConnectRefused:
        raise
    except OSError:
        pass                                          # no route on this host: the OS answered, not the guard
    finally:
        udp.close()
    assert guard.consume_violations() == []


def _udp_connect_public():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("8.8.8.8", 53))


def _sendto_documentation():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"x", ("192.0.2.1", 9))


def _tcp_connect_documentation():
    """Only a UDP connect to a documentation address is allowed: a TCP one sends a SYN."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        s.connect(("192.0.2.1", 9))


def _sendto_ipv6():
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
        s.sendto(b"x", ("2001:db8::1", 9))


def _sendmsg_documentation():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendmsg([b"x"], [], 0, ("192.0.2.1", 9))


@pytest.mark.parametrize("call, what", [
    (_udp_connect_public, "a connect to 8.8.8.8:53"),
    (_sendto_documentation, "a sendto to 192.0.2.1:9"),
    (_tcp_connect_documentation, "a connect to 192.0.2.1:9"),
    (_sendto_ipv6, "a sendto to 2001:db8::1:9"),
    (_sendmsg_documentation, "a sendmsg to 192.0.2.1:9"),
    (lambda: socket.gethostbyaddr("8.8.8.8"), "a reverse lookup of 8.8.8.8"),
    (lambda: socket.getnameinfo(("8.8.8.8", 53), 0), "a reverse lookup of 8.8.8.8:53"),
    (lambda: socket.gethostbyname("api.github.com"), "a lookup of api.github.com"),
], ids=["udp connect", "sendto", "tcp connect documentation", "ipv6 sendto", "sendmsg",
        "gethostbyaddr", "getnameinfo", "gethostbyname"])
def test_traffic_the_guard_cannot_let_through_is_refused_and_recorded(guard, call, what):
    with pytest.raises(OSError):
        call()
    _one_record(guard, what)


def test_a_refusal_from_a_background_thread_names_the_thread(guard, request):
    """Charged to the test running when it fires (here the same one), and says
    which thread made it, since that test need not be the one that started it."""
    def lookup():
        try:
            socket.getaddrinfo("bg-thread.github.com", 443)
        except OSError:
            pass

    worker = threading.Thread(target=lookup, name="ng-background")
    worker.start()
    worker.join()
    _one_record(guard, "bg-thread.github.com", request.node.nodeid, "in thread 'ng-background'")


def test_the_record_names_the_backend_call_to_stub(guard):
    from utils.url_validation import validate_skills_library_url

    validate_skills_library_url("https://github.com/acme/skills")   # swallows the refused lookup
    _one_record(guard, "a lookup of github.com", "src/backend/utils/url_validation.py:validate_skills_library_url")


def test_the_guard_is_installed_for_every_unit_test():
    """Pins the conftest wiring: without the install call this is red, and so is every test above."""
    assert ng is not None, "tests/unit/conftest.py did not load tests/network_guard.py"
    assert ng._installed and ng.active


def test_the_template_registry_is_off_for_the_unit_suite():
    import config

    assert os.environ["TEMPLATE_REGISTRY_ENABLED"] == "false"
    assert config.TEMPLATE_REGISTRY_ENABLED is False


def _run_sample(tmp_path, sample, *extra):
    report = tmp_path / "report.xml"
    env = dict(os.environ)
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("TRINITY_UNIT_TESTS_DEFAULTED_ENV", None)
    env.update({
        "TRINITY_DB_PATH": str(tmp_path / "trinity.db"),
        "TRINITY_RETAINED_RESULTS_DIR": str(tmp_path / "retained"),
        "TRINITY_CHAT_SESSION_FILE": str(tmp_path / "chat-session.json"),
        "TRINITY_NETWORK_GUARD_SAMPLE": "1",
    })
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(_UNIT / sample), "-c", str(_UNIT / "pytest.ini"),
         "--rootdir", str(_UNIT), "-q", "-p", "no:randomly", "-p", "no:cacheprovider",
         f"--junitxml={report}", *extra],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300,
    )
    out = result.stdout + result.stderr
    verdicts = {}
    if report.exists():
        for case in ET.parse(report).iter("testcase"):
            for child in case:
                if child.tag in {"failure", "error"}:
                    verdicts.setdefault(case.get("name"), []).append((child.tag, child.get("message", "") + (child.text or "")))
    return result.returncode, out, verdicts


def test_a_swallowed_refusal_still_fails_the_test_naming_the_guard(tmp_path):
    rc, out, verdicts = _run_sample(tmp_path, "_network_guard_sample.py")
    assert rc != 0, out[-3000:]
    [(tag, text)] = verdicts["test_swallows_a_refused_request"]
    assert tag == "error", (tag, text)                       # at teardown: an ERROR, not a failure
    assert "tests/network_guard.py" in text and "api.github.com" in text, text


def test_records_from_fixture_setup_and_teardown_are_not_lost(tmp_path):
    rc, out, verdicts = _run_sample(tmp_path, "_network_guard_fixture_sample.py")
    assert rc != 0, out[-3000:]
    first = " ".join(t for _, t in verdicts.get("test_first", []))
    second = " ".join(t for _, t in verdicts.get("test_second", []))
    assert "module-setup.github.com" in first, (verdicts, out[-3000:])
    assert "module-teardown.github.com" in second and "session-teardown.github.com" in second, (verdicts, out[-3000:])


def test_a_refusal_at_collection_fails_that_module(tmp_path):
    rc, out, _ = _run_sample(tmp_path, "_network_guard_collect_sample.py", "--collect-only")
    assert rc != 0, out[-3000:]
    assert "tests/network_guard.py" in out and "collect-time.github.com" in out, out[-3000:]


_SESSION_END_PLUGIN = """
import socket
import pytest

@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session):
    # After the last teardown report; under xdist, on the workers only.
    if hasattr(session.config, "workerinput") or not getattr(session.config.option, "numprocesses", None):
        try:
            socket.getaddrinfo("session-end.github.com", 443)
        except OSError:
            pass
    return (yield)
"""


@pytest.mark.parametrize("dist", ["single process", "xdist"])
def test_a_refusal_at_session_end_fails_the_run_and_reaches_junit(tmp_path, dist):
    """CI runs under pytest-xdist and diffs JUnit ids, not the exit status: a
    record made after the last teardown report must reach both."""
    extra = []
    if dist == "xdist":
        pytest.importorskip("xdist")
        extra = ["-n", "2"]
    (tmp_path / "ng_session_end_plugin.py").write_text(_SESSION_END_PLUGIN)
    rc, out, verdicts = _run_sample(tmp_path, "_network_guard_session_end_sample.py",
                                    "-p", "ng_session_end_plugin", *extra)
    assert rc != 0, out[-3000:]
    [(tag, text)] = verdicts["session_end"]
    assert tag == "error", (tag, text)
    assert "tests/network_guard.py" in text and "session-end.github.com" in text, text
