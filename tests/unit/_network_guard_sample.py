"""Run by test_4971_network_guard.py in a subprocess; never collected (no test_ prefix).

A test that reaches the network through a call it swallows, as the avatar fetch
does: without the guard it passes, with it the item is an ERROR naming the guard."""
import httpx


def test_swallows_a_refused_request():
    try:
        httpx.get("https://api.github.com/", timeout=5)
    except Exception:
        pass
