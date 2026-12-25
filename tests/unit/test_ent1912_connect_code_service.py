"""One-time connect codes: the service (ent#1912, CP1).

Drives ``services.mcp_connect_service`` against fakeredis with a real Lua
engine (``lupa``), so the issue and consume scripts are executed, not mirrored.
"""

from __future__ import annotations

import json
import re
import threading

import fakeredis
import pytest

pytestmark = pytest.mark.unit

from services import mcp_connect_service as svc  # noqa: E402

TAG = svc.instance_tag("install-under-test")


@pytest.fixture
def r(monkeypatch):
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr(svc, "_redis", lambda: client)
    monkeypatch.setattr(svc, "instance_tag", lambda seed=None: TAG)
    return client


def _issue(user_id=7, username="ada"):
    return svc.issue_code(user_id=user_id, username=username, jti="j1", iat_ms=1000)


# --- shape --------------------------------------------------------------


def test_code_shape_and_alphabet(r):
    issued = _issue()
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{5}){4}", issued.code)
    assert issued.code.startswith(TAG + "-")
    assert not set(issued.code) & set("ILOU")


def test_codes_are_distinct():
    codes = {svc.generate_code(TAG) for _ in range(200)}
    assert len(codes) == 200


def test_instance_tag_is_stable_and_seed_bound():
    assert svc.instance_tag("a") == svc.instance_tag("a")
    assert svc.instance_tag("a") != svc.instance_tag("b")
    assert len(svc.instance_tag("a")) == 4


def test_normalisation_maps_lookalikes_and_spaces():
    code = svc.generate_code(TAG)
    typed = " " + code.lower().replace("1", "l").replace("0", "o") + " "
    assert svc.normalise_code(typed) == code


@pytest.mark.parametrize(
    "raw",
    ["", None, 12, "ABCD", "ABCD-ABCDE-ABCDE-ABCDE", "ABCDABCDEABCDEABCDEABCDE",
     "ABCD-ABCDE-ABCDE-ABCDE-ABCDU", "x" * 41],
)
def test_malformed_refused(raw):
    with pytest.raises(svc.CodeMalformed):
        svc.normalise_code(raw)


def test_other_instance_refused_by_name():
    foreign = svc.generate_code(svc.instance_tag("another-install"))
    assert foreign[:4] != TAG
    with pytest.raises(svc.CodeOtherInstance):
        svc.parse_code(foreign, tag=TAG)
    assert svc.parse_code(svc.generate_code(TAG), tag=TAG).startswith(TAG)


# --- issue / consume ----------------------------------------------------


def test_issue_sets_ttl_and_consume_is_single_use(r):
    issued = _issue()
    h = svc.code_hash(issued.code)
    assert 590 <= r.ttl(f"mcpconnect:live:{h}") <= 600
    assert r.ttl(f"mcpconnect:seen:{h}") > 600
    assert issued.expires_in_seconds == 600

    first = svc.consume_code(issued.code)
    assert first.outcome is svc.ConsumeOutcome.OK
    assert first.payload["username"] == "ada"
    assert first.payload["user_id"] == 7
    assert first.payload["jti"] == "j1"
    assert first.payload["iat_ms"] == 1000
    assert first.code_ref == h[:8]

    second = svc.consume_code(issued.code)
    assert second.outcome is svc.ConsumeOutcome.USED
    assert second.payload is None


def test_concurrent_consumes_yield_exactly_one_payload(r):
    issued = _issue()
    results = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(svc.consume_code(issued.code).outcome)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(svc.ConsumeOutcome.OK) == 1
    assert results.count(svc.ConsumeOutcome.USED) == 7


def test_new_issue_replaces_previous_code(r):
    first = _issue()
    second = _issue()
    assert second.replaced_ref == svc.code_hash(first.code)[:8]
    assert svc.consume_code(first.code).outcome is svc.ConsumeOutcome.REPLACED
    assert svc.consume_code(second.code).outcome is svc.ConsumeOutcome.OK


def test_other_person_issue_does_not_replace(r):
    a = _issue(user_id=1, username="a")
    b = _issue(user_id=2, username="b")
    assert b.replaced_ref is None
    assert svc.consume_code(a.code).outcome is svc.ConsumeOutcome.OK


def test_expired_is_named_while_seen_remains(r):
    issued = _issue()
    r.delete(f"mcpconnect:live:{svc.code_hash(issued.code)}")  # TTL elapsed
    assert svc.consume_code(issued.code).outcome is svc.ConsumeOutcome.EXPIRED


def test_unknown_code(r):
    assert svc.consume_code(svc.generate_code(TAG)).outcome is svc.ConsumeOutcome.UNKNOWN


def test_redis_down_fails_closed(monkeypatch):
    monkeypatch.setattr(svc, "_redis", lambda: None)
    with pytest.raises(svc.ConnectUnavailable):
        _issue()
    with pytest.raises(svc.ConnectUnavailable):
        svc.consume_code(svc.generate_code(TAG))


def test_redis_error_fails_closed_without_detail(monkeypatch):
    class Broken:
        def register_script(self, _src):
            def run(**_kw):
                raise ConnectionError("redis://user:pw@host:6379 refused")
            return run

    monkeypatch.setattr(svc, "_redis", lambda: Broken())
    monkeypatch.setattr(svc, "instance_tag", lambda seed=None: TAG)
    with pytest.raises(svc.ConnectUnavailable) as exc:
        _issue()
    assert "pw" not in str(exc.value) and exc.value.__cause__ is None


def test_plaintext_code_never_stored(r):
    issued = _issue()
    body = issued.code
    secret_part = body[5:].replace("-", "")
    for key in r.keys("*"):
        assert body not in key and secret_part not in key
        value = r.get(key)
        assert body not in value and secret_part not in value
    payload = json.loads(r.get(f"mcpconnect:live:{svc.code_hash(body)}"))
    assert set(payload) == {"user_id", "username", "jti", "iat_ms", "issued_at", "expires_at"}
