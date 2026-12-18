"""Run by test_4971_network_guard.py in a subprocess; never collected (no test_ prefix).

A swallowed lookup in the module body, at collection time."""
import os

import pytest

if os.environ.get("TRINITY_NETWORK_GUARD_SAMPLE") != "1":
    # Named on a pytest command line by hand or by a tool that runs every
    # changed file: these samples fail on purpose, so only the harness runs them.
    pytest.skip("a network-guard sample; test_4971_network_guard.py runs it", allow_module_level=True)

import socket

try:
    socket.getaddrinfo("collect-time.github.com", 443)
except OSError:
    pass


def test_nothing():
    pass
