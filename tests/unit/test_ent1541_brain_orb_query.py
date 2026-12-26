"""The Brain Orb search route sends an agent's `search` hook plain search text
(trinity-enterprise#1541).

`POST /api/agents/{name}/brain-orb/tool` is reachable by everyone an agent is
shared with, and the hook is the agent repository's own script. These tests pin
what the platform lets through, and prove it against the quoting mistakes a
hook script can make — by running those mistakes.
"""
import json
import os
import subprocess
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import brain_orb_query as q  # noqa: E402

pytestmark = pytest.mark.unit


def _sent(body) -> dict:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return json.loads(q.normalise_tool_request(raw))


# --- the text policy --------------------------------------------------------

@pytest.mark.parametrize("raw,clean", [
    ("dopamine and reward", "dopamine and reward"),
    ("  spaced   out \t query \n", "spaced out query"),
    ("don't stop", "don’t stop"),
    ('the "flow" state', "the ”flow” state"),
    ("cost is $100", "cost is 100"),
    ("a\\b", "a b"),
    ("run `id` now", "run id now"),
    ("line one\nline two\r\nthree", "line one line two three"),
    ("nul\x00byte\x1b[31m", "nul byte [31m"),
    ("--json", "json"),
    ("- -- — --limit 99", "limit 99"),
    ("zero\u200bwidth\u202e", "zero width"),
    ("$--json", "json"),             # the dash is stripped AFTER the cleaning
    ("a\ud800b", "a b"),            # Cs: a lone surrogate
    ("a\ue000b", "a b"),            # Co: private use
    ("a\u0378b", "a b"),            # Cn: unassigned
    ("café über 日本語", "café über 日本語"),
    ("a-b - c", "a-b - c"),          # only a LEADING dash is an option
    ("C++ (notes) [draft] #tag @me 50% a/b a=b", "C++ (notes) [draft] #tag @me 50% a/b a=b"),
])
def test_text_is_reduced_to_plain_search_text(raw, clean):
    assert q.plain_text(raw, max_chars=q.MAX_QUERY_CHARS) == clean


@pytest.mark.parametrize("ch", ["'", '"', "`", "\\", "$", "\n", "\r", "\x00", "\x1b", "\u2028", "\u2029",
                                "\u200b", "\u202e", "\ud800", "\ue000", "\u0378"])
def test_no_quote_escape_or_control_character_survives(ch):
    out = q.plain_text(f"a{ch}b{ch}", max_chars=q.MAX_QUERY_CHARS)
    assert ch not in out


def test_the_caps_are_the_documented_ones():
    assert (q.MAX_QUERY_CHARS, q.LIMIT_RANGE) == (512, (1, 50))


def test_text_is_cut_at_the_cap():
    assert len(q.plain_text("x" * 5000, max_chars=q.MAX_QUERY_CHARS)) == q.MAX_QUERY_CHARS
    assert _sent({"query": "y" * 5000})["query"] == "y" * q.MAX_QUERY_CHARS


# --- the request shape ------------------------------------------------------

def test_a_plain_request_passes_through_unchanged():
    assert _sent({"query": "dopamine", "limit": 5}) == {"query": "dopamine", "limit": 5}


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'"text"', b"42", b"null", b"\xff\xfe",
                                  b'{"limit": 5}', b'{"query": 5}', b'{"query": null}',
                                  b'{"query": ["a"]}', b'{"query": {"a": 1}}',
                                  b'{"query": ""}', b'{"query": "  \\n "}', b'{"query": "--"}', b'{"query": "$`"}',
                                  pytest.param(b"[" * 5000 + b"]" * 5000, id="nested-past-the-parser")])
def test_anything_that_is_not_a_search_request_is_refused(body):
    with pytest.raises(q.InvalidToolRequest):
        q.normalise_tool_request(body)


def test_a_body_the_parser_gives_up_on_is_refused_not_an_error(monkeypatch):
    """How deep is too deep depends on the interpreter and its stack, so the
    parser's refusal is forced here; the depth rows above cover what this
    machine's parser does on its own."""
    def too_deep(_):
        raise RecursionError("maximum recursion depth exceeded")
    monkeypatch.setattr(q.json, "loads", too_deep)
    with pytest.raises(q.InvalidToolRequest):
        q.normalise_tool_request(b'{"query": "x"}')


@pytest.mark.parametrize("body", [b"[" * 16000, b"[" * 8000 + b"]" * 8000, b'{"a":' * 2500 + b"1" + b"}" * 2500], ids=["open-only", "arrays", "objects"])
def test_deeply_nested_bodies_under_the_size_cap_are_refused(body):
    assert len(body) <= 16 * 1024
    with pytest.raises(q.InvalidToolRequest):
        q.normalise_tool_request(body)


@pytest.mark.parametrize("extra", [
    {"mode": "semantic"}, {"note": "$(id)"}, {"scopes": ["a'b"]}, {"opts": {"k": "'"}}, {"bad key": "v"},
    {"ok": True}, {"n": None}, {"f": 1.5}, {"cmd": "'; import os; '"}, {"QUERY": "x'"}, {"query ": "x'"},
], ids=lambda e: next(iter(e)))
def test_only_the_query_and_the_limit_reach_the_hook(extra):
    assert _sent({"query": "x", **extra}) == {"query": "x"}
    assert _sent({"query": "x", "limit": 7, **extra}) == {"query": "x", "limit": 7}


def test_no_limit_is_sent_when_the_caller_gave_none():
    assert _sent({"query": "x"}) == {"query": "x"}


@pytest.mark.parametrize("given,sent", [(5, 5), (0, 1), (-3, 1), (10**9, 50), ("7", 7), ("x'", 5),
                                         (None, 5), ([1], 5), (2.9, 2), (True, 5), (False, 5)])
def test_limit_is_a_small_whole_number(given, sent):
    assert _sent({"query": "x", "limit": given})["limit"] == sent


@pytest.mark.parametrize("literal", [b"1e999", b"-1e999", b"Infinity", b"-Infinity", b"NaN"])
def test_a_limit_that_is_not_a_finite_number_falls_back(literal):
    out = json.loads(q.normalise_tool_request(b'{"query": "x", "limit": ' + literal + b"}"))
    assert out == {"query": "x", "limit": 5}


def test_a_lone_surrogate_in_the_body_is_cleaned_and_the_result_still_encodes():
    assert json.loads(q.normalise_tool_request(b'{"query": "a\\ud800b"}')) == {"query": "a b"}


def test_a_value_nested_deep_under_another_key_is_dropped_or_refused_never_an_error():
    body = b'{"query": "x", "a": ' + b"[" * 5000 + b"]" * 5000 + b"}"
    try:
        assert json.loads(q.normalise_tool_request(body)) == {"query": "x"}
    except q.InvalidToolRequest:
        pass  # a parser that gives up on the depth: refused, which is as good


def test_many_extra_fields_are_all_dropped():
    assert _sent({"query": "x", **{f"k{i}": i for i in range(100)}}) == {"query": "x"}
    assert json.loads(q.normalise_tool_request(b'{"query": "x", "a": NaN, "b": Infinity, "c": 3}')) == {"query": "x"}


# --- proven against the quoting mistakes a hook can make ---------------------
#
# Each script is a way a hook can wrongly splice the query into source text. A
# hook written like this is the hook's bug; the platform's part is that the
# text it forwards cannot turn the bug into execution.

MISTAKES = {
    "python -c, single-quoted inside a shell double-quote":
        """QUERY="$1"; python3 -c "print(len('$QUERY'))" """,
    "python -c, double-quoted inside a shell single-quote splice":
        """QUERY="$1"; python3 -c 'print("'"$QUERY"'")' """,
    "sh -c, double-quoted":
        """QUERY="$1"; sh -c "echo \\"$QUERY\\"" """,
    "sh -c, single-quoted":
        """QUERY="$1"; sh -c "echo '$QUERY'" """,
    "eval, double-quoted":
        """QUERY="$1"; eval "echo \\"$QUERY\\"" """,
}

ATTACKS = {
    "python -c, single-quoted inside a shell double-quote":
        "x')); open('{marker}','w').write('1'); print(('",
    "python -c, double-quoted inside a shell single-quote splice":
        'x"); open("{marker}","w").write("1"); ("',
    "sh -c, double-quoted": 'x"; touch {marker}; echo "',
    "sh -c, single-quoted": "x'; touch {marker}; echo '",
    "eval, double-quoted": "x$(touch {marker})`touch {marker}`",
}


def _run(script: str, query: str, tmp_path) -> None:
    subprocess.run(["bash", "-c", script, "hook", query], cwd=tmp_path, capture_output=True, timeout=20,
                   env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})


@pytest.mark.parametrize("mistake", sorted(MISTAKES))
def test_a_hook_that_splices_the_query_into_source_runs_nothing(mistake, tmp_path):
    marker = tmp_path / "ran"
    attack = ATTACKS[mistake].format(marker=marker)

    # Negative control: the raw text DOES run, so this harness can tell.
    _run(MISTAKES[mistake], attack, tmp_path)
    assert marker.exists(), "the harness no longer reproduces the mistake"
    marker.unlink()

    forwarded = _sent({"query": attack})["query"]
    _run(MISTAKES[mistake], forwarded, tmp_path)
    assert not marker.exists()


def test_a_leading_option_never_reaches_a_hook_that_passes_the_query_as_an_argument(tmp_path):
    script = 'for a in "$@"; do case "$a" in --write-*) touch "${a#--write-}";; esac; done'
    marker = tmp_path / "ran"
    _run(script, f"--write-{marker}", tmp_path)
    assert marker.exists()
    marker.unlink()
    _run(script, _sent({"query": f"--write-{marker}"})["query"], tmp_path)
    assert not marker.exists()


# --- the route --------------------------------------------------------------

@pytest.fixture
def route(monkeypatch):
    from routers import agent_brain_orb as bo

    app = FastAPI()
    app.include_router(bo.router)
    # Override the dependencies the ROUTE itself holds: another test's module
    # eviction can leave `dependencies` re-imported under a different identity.
    (search,) = [r for r in bo.router.routes if r.path.endswith("/brain-orb/tool")]
    authorized, caller = search.dependant.dependencies
    app.dependency_overrides[authorized.call] = lambda: "kb"
    app.dependency_overrides[caller.call] = lambda: types.SimpleNamespace(id=1)
    # Who is refused while the owner keeps files: `test_ent1636_brain_orb.py`.
    monkeypatch.setattr(bo.turn_tier_service, "paths_kept_from_caller", lambda *a: ())
    sent = AsyncMock(return_value=types.SimpleNamespace(status_code=200, content=b'{"results": []}'))
    monkeypatch.setattr(bo, "_agent_request", sent)
    return types.SimpleNamespace(client=TestClient(app), sent=sent)


URL = "/api/agents/kb/brain-orb/tool"


def test_the_route_forwards_the_rebuilt_body_not_the_raw_one(route):
    r = route.client.post(URL, json={"query": "x'); import os; ('", "limit": 10**6, "extra": {"a": "'"}, "mode": "m'"})
    assert r.status_code == 200
    (call,) = route.sent.await_args_list
    assert call.args[:3] == ("kb", "POST", "/api/brain-orb/tool")
    forwarded = json.loads(call.kwargs["content"])
    assert forwarded == {"query": "x’); import os; (’", "limit": 50}
    assert b"'" not in call.kwargs["content"]


@pytest.mark.parametrize("literal", [b"1e999", b"Infinity"])
def test_the_route_answers_a_non_finite_limit_with_a_search_not_an_error(route, literal):
    r = route.client.post(URL, content=b'{"query": "x", "limit": ' + literal + b"}",
                          headers={"Content-Type": "application/json"})
    assert r.status_code == 200
    (call,) = route.sent.await_args_list
    assert json.loads(call.kwargs["content"]) == {"query": "x", "limit": 5}


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"limit": 1}', b'{"query": 7}', b'{"query": "--"}',
                                  pytest.param(b"[" * 5000 + b"]" * 5000, id="nested-past-the-parser")])
def test_the_route_refuses_what_is_not_a_search_request_before_the_agent_is_called(route, body):
    r = route.client.post(URL, content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert "search request" in r.json()["detail"]
    route.sent.assert_not_awaited()


def test_every_caller_of_the_search_hook_endpoint_goes_through_the_policy():
    """One door: the only place the backend addresses the agent's search
    endpoint is the route that rebuilds the body first."""
    backend = Path(__file__).resolve().parents[2] / "src" / "backend"
    hits = [p.relative_to(backend).as_posix() for p in backend.rglob("*.py")
            if "enterprise" not in p.parts and '"/api/brain-orb/tool"' in p.read_text(encoding="utf-8")]
    assert hits == ["routers/agent_brain_orb.py"]
    source = (backend / "routers" / "agent_brain_orb.py").read_text(encoding="utf-8")
    assert source.count('"/api/brain-orb/tool"') == 1
    assert source.index("brain_orb_query.normalise_tool_request(body)") < source.index('"/api/brain-orb/tool"')
