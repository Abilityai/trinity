"""Run by test_4971_network_guard.py in a subprocess; never collected (no test_ prefix).

A swallowed lookup in the module body, at collection time."""
import socket

try:
    socket.getaddrinfo("collect-time.github.com", 443)
except OSError:
    pass


def test_nothing():
    pass
