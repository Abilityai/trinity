"""The offline answer in place of a real network call, for unit tests (#4971).

tests/network_guard.py fails a unit test that reaches the network. These helpers
put, in place of each call the guard found, the answer the code already gets on
a machine with no network, so a test behaves exactly as it does offline today
without the attempt. Each patches the module object the test's own harness
holds: several harnesses re-import crud, so a conftest-level patch would miss
their copy.
"""
from __future__ import annotations

import socket
import time

# A public GitHub address, answered from here: the skills-URL check resolves
# github.com only to refuse an internal address.
GITHUB_ADDRESS = "140.82.112.3"


def stub_github_reads(monkeypatch, crud, *, ref_probe: bool = False) -> None:
    """What `create_agent_internal` reads from GitHub over a `github:` template,
    answered as with no network:

      * the bundled-avatar contents read (`_fetch_github_file_bytes`) -> None,
        what every error returns;
      * the token's identity read for the git-mode decision
        (`GitHubService.validate_token_detailed`) -> ("unreachable", None),
        skipped when the harness already replaced GitHubService;
      * with `ref_probe`, the credential-free ref probe (`git ls-remote`, a
        subprocess the guard cannot see) -> ("transient", ""), what a failed
        ls-remote answers.

    Only the real objects are replaced: a harness that already put a fake
    GitHubService or git_service in place keeps it.
    """
    monkeypatch.setattr(crud, "_fetch_github_file_bytes", lambda *a, **k: None)

    if getattr(crud.GitHubService, "__module__", "") == "services.github_service":
        async def _unreachable(self):
            return "unreachable", None

        monkeypatch.setattr(crud.GitHubService, "validate_token_detailed", _unreachable)

    if ref_probe:
        assert getattr(crud.git_service.probe_anonymous_ref, "__module__", "") == "services.git_service.ref_probes"

        async def _no_answer(*a, **k):
            return "transient", ""

        monkeypatch.setattr(crud.git_service, "probe_anonymous_ref", _no_answer)


def github_resolves_public(monkeypatch) -> None:
    """`socket.getaddrinfo` answers github.com / www.github.com with one public
    address and hands every other name to the real call (the guard still sees it)."""
    real = socket.getaddrinfo

    def _getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if isinstance(name, str) and name.lower().rstrip(".") in {"github.com", "www.github.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (GITHUB_ADDRESS, port or 0))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)


def stub_stt_probe(monkeypatch, stt_capability_service) -> list:
    """The ElevenLabs speech-to-text probe answers `unknown`, what it answers
    when the provider cannot be reached; the cache and single-flight around it
    stay real. Returns the list of keys it was asked about."""
    calls: list = []

    async def _probe(api_key, **kwargs):
        calls.append(api_key)
        if not api_key:
            return stt_capability_service.UNCONFIGURED
        return stt_capability_service.SttCapability(
            stt_capability_service.VERDICT_UNKNOWN, detail="ConnectError", checked_at=time.time())

    monkeypatch.setattr(stt_capability_service, "probe", _probe)
    return calls


def httpx_unreachable(monkeypatch) -> list:
    """Every `httpx.AsyncClient` made while it is in place gets a transport that
    fails each request with `httpx.ConnectError`, what an unreachable provider
    gives. Returns the list of URLs that were asked for."""
    import httpx

    asked: list = []
    real = httpx.AsyncClient

    def _unreachable(request):
        asked.append(str(request.url))
        raise httpx.ConnectError("unreachable (tests/unit/_offline_network.py)", request=request)

    class _OfflineAsyncClient(real):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_unreachable)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _OfflineAsyncClient)
    return asked
