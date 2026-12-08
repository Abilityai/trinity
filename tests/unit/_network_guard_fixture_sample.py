"""Run by test_4971_network_guard.py in a subprocess; never collected (no test_ prefix).

Swallowed lookups in a module fixture's setup and teardown and in a session
fixture's teardown: each is reported, none is lost between tests."""
import os

import pytest

if os.environ.get("TRINITY_NETWORK_GUARD_SAMPLE") != "1":
    # Named on a pytest command line by hand or by a tool that runs every
    # changed file: these samples fail on purpose, so only the harness runs them.
    pytest.skip("a network-guard sample; test_4971_network_guard.py runs it", allow_module_level=True)

import socket


def _swallowed_lookup(host):
    try:
        socket.getaddrinfo(host, 443)
    except OSError:
        pass


@pytest.fixture(scope="session")
def session_world():
    yield
    _swallowed_lookup("session-teardown.github.com")


@pytest.fixture(scope="module")
def module_world(session_world):
    _swallowed_lookup("module-setup.github.com")
    yield
    _swallowed_lookup("module-teardown.github.com")


def test_first(module_world):
    pass


def test_second(module_world):
    pass
