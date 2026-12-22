"""Reading a small public document at an address a stranger chose
(abilityai/trinity-enterprise#1752).

Anybody can make the backend do this, so it goes to public HTTPS on port 443
only, to the address that was checked, without redirects, with a byte and a time
limit. An administrator's list of trusted internal networks opens nothing here.
"""
from __future__ import annotations

import asyncio
import socket

import httpx
import pytest

pytestmark = pytest.mark.unit

URL = "https://app.example/client.json"
PUBLIC, PUBLIC_2, PRIVATE = "93.184.216.34", "93.184.216.35", "10.0.0.5"


class _Body(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def document(*chunks):
    """An answer that does not say how long it is."""
    return httpx.Response(200, stream=_Body(*chunks))


@pytest.fixture
def net(monkeypatch):
    """A resolver and a wire. `asked` records the requests that left."""
    from services import a2a_client, public_document

    w = type("Net", (), {})()
    w.asked, w.addresses, w.answer = [], [PUBLIC], lambda request: document(b'{"a"', b": 1}")

    def resolve(host, port, *a, **k):
        if isinstance(w.addresses, Exception):
            raise w.addresses
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in w.addresses]

    async def wire(request):
        w.asked.append(request)
        answer = w.answer(request)
        return await answer if asyncio.iscoroutine(answer) else answer
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(a2a_client, "_http_client", lambda timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(wire), follow_redirects=False))
    w.fetch = lambda url=URL, **k: asyncio.run(
        public_document.fetch(url, **{"max_bytes": 100, "seconds": 2, **k}))
    w.Refused = public_document.DocumentRefused
    return w


def test_the_document_is_read_from_the_address_that_was_checked(net):
    assert net.fetch() == b'{"a": 1}'
    (request,) = net.asked
    assert request.url.host == PUBLIC and request.url.path == "/client.json"
    assert request.headers["host"] == "app.example"
    assert request.extensions["sni_hostname"] == "app.example"
    assert "authorization" not in request.headers and "cookie" not in request.headers


def test_names_that_never_resolve_do_not_hold_up_the_rest_of_trinity(net, monkeypatch):
    """The time limit frees the request, not the thread that waits for a name
    server. Those threads are few and nobody else's: the shared ones also sign
    people in and answer the health check."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from services import public_document

    release, waiting = threading.Event(), []

    def never(host, *a, **k):
        waiting.append(host)
        release.wait(10)
        raise socket.gaierror("no answer")
    monkeypatch.setattr(socket, "getaddrinfo", never)

    async def attack():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        made = await asyncio.gather(*(public_document.fetch(
            f"https://n{n}.example/x", max_bytes=100, seconds=0.2) for n in range(20)), return_exceptions=True)
        try:
            return made, await asyncio.wait_for(asyncio.to_thread(lambda: "alive"), 2)
        finally:
            release.set()
    made, other = asyncio.run(attack())
    assert other == "alive" and [m.reason for m in made] == ["timeout"] * 20
    assert 0 < len(waiting) <= 4


@pytest.mark.parametrize("url", [
    "http://app.example/client.json", "https://app.example:8443/client.json",
    "https://user:pw@app.example/client.json", "file:///etc/passwd", "", "https:///x",
    "https://app.example/client.json#part"])
def test_an_address_of_another_kind_is_refused_before_anything_leaves(net, url):
    with pytest.raises(net.Refused):
        net.fetch(url)
    assert net.asked == []


@pytest.mark.parametrize("addresses", [[PRIVATE], [PUBLIC, PRIVATE], ["127.0.0.1"], ["169.254.169.254"],
                                       socket.gaierror("no such host")])
def test_an_address_inside_is_refused_also_when_the_administrator_trusts_it(net, monkeypatch, addresses):
    from services import a2a_trusted_networks as trusted
    monkeypatch.setattr(trusted, "host_is_trusted", lambda *a, **k: True)
    monkeypatch.setattr(trusted, "address_is_trusted", lambda *a, **k: True)
    net.addresses = addresses
    with pytest.raises(net.Refused):
        net.fetch()
    assert net.asked == []


@pytest.mark.parametrize("answer", [
    httpx.Response(302, headers={"location": "https://app.example/other"}),
    httpx.Response(404), httpx.Response(500), httpx.Response(200, content=b"x" * 101),
    document(b"x" * 60, b"x" * 41),
    httpx.Response(200, headers={"content-encoding": "gzip"}, stream=_Body(b"{}")),
])
def test_an_answer_of_another_kind_is_refused(net, answer):
    net.answer, net.addresses = (lambda request: answer), [PUBLIC, PUBLIC_2]
    with pytest.raises(net.Refused):
        net.fetch()
    assert len(net.asked) == 1


def test_a_slow_document_is_given_up(net):
    async def slow(request):
        await asyncio.sleep(5)
    net.answer = slow
    with pytest.raises(net.Refused) as refused:
        net.fetch(seconds=0.1)
    assert refused.value.reason == "timeout"


def test_a_slow_name_lookup_counts_too(net, monkeypatch):
    import time
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: time.sleep(0.5))
    with pytest.raises(net.Refused):
        net.fetch(seconds=0.1)
    assert net.asked == []


def test_the_next_address_is_tried_when_one_cannot_be_reached(net):
    net.addresses = [PUBLIC, PUBLIC_2]

    def answer(request):
        if request.url.host == PUBLIC:
            raise httpx.ConnectError("no route")
        return document(b"{}")
    net.answer = answer
    assert net.fetch() == b"{}"
    assert [r.url.host for r in net.asked] == [PUBLIC, PUBLIC_2]
