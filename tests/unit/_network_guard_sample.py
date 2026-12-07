"""Run by test_4971_network_guard.py in a subprocess; never collected (no test_ prefix).

A test that reaches the network through a call it swallows, as the avatar fetch
does: without the guard it passes, with it the item is an ERROR naming the guard."""
import os

import pytest

if os.environ.get("TRINITY_NETWORK_GUARD_SAMPLE") != "1":
    # Named on a pytest command line by hand or by a tool that runs every
    # changed file: these samples fail on purpose, so only the harness runs them.
    pytest.skip("a network-guard sample; test_4971_network_guard.py runs it", allow_module_level=True)

import httpx


def test_swallows_a_refused_request():
    try:
        httpx.get("https://api.github.com/", timeout=5)
    except Exception:
        pass
