"""Outbound-network guard for the unit suite (#4971).

A unit test that reaches a host on the internet passes or fails on the network
and on a third party, and takes as long as they do. The audit that opened this
guard found 18 unit files doing it, most of them through calls the code under
test swallows (an avatar fetch from api.github.com, a GitHub identity read, a
skills-URL check resolving github.com, an ElevenLabs capability probe), so they
all passed offline too and nothing ever said so.

This module sits below every client library: a `sys.addaudithook` hook on
CPython's socket audit events (`socket.getaddrinfo`, `socket.gethostbyname`,
`socket.gethostbyaddr`, `socket.getnameinfo`, `socket.connect`,
`socket.sendto`, `socket.sendmsg`). They fire for every Python socket, sync or
asyncio, httpx, requests, redis-py, websockets, whichever copy of a module made
the call, so no re-import can route around it (the shape of
tests/signal_guard.py). Hosts arrive as `str` or `bytes` (anyio passes
`b'api.github.com'`); both are read the same way.

What happens to a call, before any packet leaves:

  * allowed: loopback and unspecified addresses, `localhost` and
    `*.localhost`, no host at all (a bind), every AF_UNIX socket, a forward
    lookup of an IP literal (no traffic), and a UDP `connect` to an RFC 5737
    documentation address (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24),
    which sends nothing and is how a test reads the host's own address. Any
    other non-loopback UDP connect is refused: `send` on a connected socket
    has no audit event, so allowing the connect would let the send through.
  * refused and RECORDED: a name that can be on the internet, any
    non-loopback IP literal for connect / sendto / sendmsg, and any reverse
    lookup of a non-loopback address (a PTR query is traffic). The call
    raises an OSError (a `socket.gaierror` for a lookup, a
    ConnectionRefusedError for the rest), so the code under test takes its
    offline path exactly as it would with no network, and the conftest fails
    the test afterwards, even when that code swallowed the error.
  * refused, NOT recorded: a name that cannot be on the internet: a single
    label (`redis`, `backend`, `agent-foo`, the Docker service names the code
    defaults to) or a reserved name (`*.test`, `*.example`, `*.invalid`,
    `*.local`, `*.internal`, `example.com/.org/.net`). The lookup fails with
    EAI_NONAME at once, which is what a machine with no network does, without
    the DNS query a networked machine sends today. Recording them would fail
    thousands of lookups whose tests already mean "this host is unreachable".

Every refusal raises inside the audited call. Records are attributed by
tests/unit/conftest.py: to the test whose setup, call or teardown made them
(an ERROR at teardown), to the module being collected, or at session end (one
ERROR entry named `network_guard.py::session_end`; under pytest-xdist a
worker hands its records to the controller, which reports them). A refusal
from a background thread is charged to the test running when it fires, which
need not be the test that started the thread; its record names the thread.

Known limits: subprocesses are not seen (audit hooks are per process; a `git`
or `curl` a test spawns can still reach the network), nor are sockets opened
by C extensions without Python's socket module. TRINITY_NETWORK_GUARD=off
leaves the guard inactive (audit hooks cannot be removed, so the hook reads
the `active` flag).
"""
from __future__ import annotations

import ipaddress
import os
import socket
import sys
import threading
from typing import List, Optional

active = False
_installed = False

#: Every recorded refusal not yet reported; the conftest turns it into a failure.
violations: List[str] = []
_lock = threading.Lock()
_busy = threading.local()

#: What is running now, for the record (set by tests/unit/conftest.py).
current = "<conftest import>"

MESSAGE = (
    "tests/network_guard.py refused {what} from {where}: a unit test must not reach the network "
    "(#4971). Stub the client (monkeypatch the function that makes the call, or pass a fake "
    "resolver/transport); loopback servers are allowed."
)

_EVENTS = frozenset({
    "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo",
    "socket.connect", "socket.sendto", "socket.sendmsg",
})
_RESERVED_TLDS = frozenset({"test", "example", "invalid", "localhost", "local", "internal"})
_RESERVED_DOMAINS = ("example.com", "example.org", "example.net")
_DOCUMENTATION = tuple(ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"))
_INET = (socket.AF_INET, socket.AF_INET6)
_BACKEND_MARKERS = (os.sep + os.path.join("src", "backend") + os.sep,
                    os.sep + os.path.join("docker", "base-image") + os.sep)

LOCAL, OFFLINE, ADDRESS, NAME = "local", "offline", "address", "name"


class LookupRefused(socket.gaierror):
    """A lookup of a name that can be on the internet, refused by the guard."""


class ConnectRefused(ConnectionRefusedError):
    """A connect / send to a non-loopback address, refused by the guard."""


def _text(host) -> str:
    if host is None:
        return ""
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return str(host).strip().strip("[]").rstrip(".").lower()


def _ip(host: str):
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None


def classify(host) -> str:
    """LOCAL (allowed), OFFLINE (refused silently), ADDRESS (a non-loopback IP
    literal) or NAME (a name that can be on the internet)."""
    h = _text(host)
    if not h or h == "localhost" or h.endswith(".localhost"):
        return LOCAL
    ip = _ip(h)
    if ip is not None:
        mapped = getattr(ip, "ipv4_mapped", None)
        if ip.is_loopback or ip.is_unspecified or (mapped is not None and (mapped.is_loopback or mapped.is_unspecified)):
            return LOCAL
        return ADDRESS
    if "." not in h or h.rsplit(".", 1)[1] in _RESERVED_TLDS:
        return OFFLINE
    if any(h == d or h.endswith("." + d) for d in _RESERVED_DOMAINS):
        return OFFLINE
    return NAME


def _caller() -> str:
    """The innermost backend / agent-server frame of this thread: the seam to stub."""
    frame = sys._getframe(1)
    while frame is not None:
        name = frame.f_code.co_filename
        for marker in _BACKEND_MARKERS:
            i = name.find(marker)
            if i >= 0:
                return f"{name[i + 1:]}:{frame.f_code.co_name}"
        frame = frame.f_back
    return ""


def _refuse(what: str, error: type) -> None:
    where = current
    seam = _caller()
    if seam:
        where = f"{where} ({seam})"
    thread = threading.current_thread()
    if thread is not threading.main_thread():
        where = f"{where} in thread {thread.name!r} (the test named is the one running when it fired)"
    msg = MESSAGE.format(what=what, where=where)
    with _lock:
        violations.append(msg)
    raise error(msg)


def _offline(host) -> None:
    raise socket.gaierror(socket.EAI_NONAME, f"{_text(host)}: refused offline by tests/network_guard.py")


def _target(addr) -> tuple:
    host = addr[0] if isinstance(addr, tuple) and addr else addr
    port = addr[1] if isinstance(addr, tuple) and len(addr) > 1 else None
    return host, (f"{_text(host)}:{port}" if port is not None else _text(host))


def _hook(event: str, args: tuple) -> None:
    if event not in _EVENTS or not active or getattr(_busy, "on", False):
        return
    _busy.on = True
    try:
        _check(event, args)
    finally:
        _busy.on = False


def _check(event: str, args: tuple) -> None:
    if event in ("socket.getaddrinfo", "socket.gethostbyname"):
        host = args[0]
        kind = classify(host)
        if kind == OFFLINE:
            _offline(host)
        if kind == NAME:
            port = args[1] if event == "socket.getaddrinfo" and len(args) > 1 else None
            shown = f"{_text(host)}:{port}" if port is not None else _text(host)
            _refuse(f"a lookup of {shown}", LookupRefused)
        return  # LOCAL, or a forward lookup of an IP literal: no traffic
    if event in ("socket.gethostbyaddr", "socket.getnameinfo"):
        host, shown = _target(args[0])
        kind = classify(host)
        if kind == OFFLINE:
            _offline(host)
        if kind != LOCAL:
            _refuse(f"a reverse lookup of {shown}", LookupRefused)
        return
    sock, addr = args[0], args[1] if len(args) > 1 else None
    if getattr(sock, "family", None) not in _INET or not isinstance(addr, tuple):
        return  # AF_UNIX, netlink, a sendmsg without an address
    host, shown = _target(addr)
    kind = classify(host)
    if kind == LOCAL:
        return
    if kind == OFFLINE:
        _offline(host)
    verb = {"socket.connect": "a connect", "socket.sendto": "a sendto", "socket.sendmsg": "a sendmsg"}[event]
    if event == "socket.connect" and kind == ADDRESS and getattr(sock, "type", None) == socket.SOCK_DGRAM:
        ip = _ip(_text(host))
        if any(ip in net for net in _DOCUMENTATION):
            return  # a UDP connect sends nothing; documentation addresses only
    _refuse(f"{verb} to {shown}", ConnectRefused)


def install() -> bool:
    """Install once; returns whether the guard is active."""
    global active, _installed
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True
    active = os.environ.get("TRINITY_NETWORK_GUARD", "").strip().lower() != "off"
    return active


def consume_violations() -> List[str]:
    with _lock:
        out = list(violations)
        violations.clear()
    return out


def report(records: List[str], phase: Optional[str] = None) -> str:
    head = f"{len(records)} outbound network call(s) refused" + (f" during {phase}" if phase else "")
    return head + ":\n" + "\n".join(records)


__all__ = [
    "ConnectRefused", "LookupRefused", "MESSAGE", "active", "classify", "consume_violations",
    "install", "report", "violations",
]
