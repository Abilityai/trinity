"""
Gated skills: the hook and the platform read names as the CLI does.

Targets, each driven at its own layer:
* the real in-container hook in its own process (`_ent752_hook_harness.HookWorld`),
  asserting the question it sends the platform;
* the real `POST /api/skill-gate/check` route over the per-test database, for
  the gate rule and the peer rule.

The platform reads a reported name itself as well.
Related flow: docs/memory/feature-flows/skill-gate.md
"""
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import _ent752_hook_harness as H  # noqa: E402
from db_harness import db_backend  # noqa: E402,F401
from test_ent752_check_endpoint import (  # noqa: E402,F401
    COULD_NOT_TELL, FIN, _approved, _post, _run, gate)
from utils.skill_invocation import cli_skill_name  # noqa: E402

pytestmark = pytest.mark.unit

# What the CLI trims from a name: the hook and the platform each hold a copy,
# and both are compared with this one.
_TRIMMED = [0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, *range(0x2000, 0x200B),
            0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF]
_KEPT = [0x1C, 0x1D, 0x1E, 0x1F, 0x85, 0xAD, 0x180E, 0x200B, 0x2060]
_ids = lambda code: "character"                                # noqa: E731

hook = H.load_module()


@pytest.fixture
def world(tmp_path):
    w = H.HookWorld(tmp_path)
    yield w
    w.close()


def _asked(world, payload):
    out = world.run(payload)
    assert out.returncode == 0, out.stderr
    return world.backend.bodies()


# ---------------------------------------------------------------------------
# One definition of a trimmed name, on both sides
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("read", [hook._invoked_name, cli_skill_name], ids=["hook", "platform"])
@pytest.mark.parametrize("code", _TRIMMED, ids=_ids)
def test_a_name_is_trimmed_at_both_ends(read, code):
    ch = chr(code)
    assert read(f"{ch}pay-invoice{ch}") == "pay-invoice"
    assert read(f"{ch}/pay-invoice{ch}") == "pay-invoice"


@pytest.mark.parametrize("read", [hook._invoked_name, cli_skill_name], ids=["hook", "platform"])
@pytest.mark.parametrize("code", _KEPT, ids=_ids)
def test_a_character_the_cli_keeps_stays_part_of_the_name(read, code):
    assert read(f"pay-invoice{chr(code)}") == f"pay-invoice{chr(code)}"


# ---------------------------------------------------------------------------
# The hook
# ---------------------------------------------------------------------------

def test_the_hook_asks_about_the_trimmed_skill_and_its_other_names(world):
    world.skill("pay-invoice", "name: settle\ndescription: d")
    for sent in ("pay-invoice\ufeff", "\ufeffsettle"):
        body = _asked(world, H.skill_payload(sent))[-1]
        assert body["resolved"] is True
        assert {"pay-invoice", "settle"} <= set(body["names"])


def test_the_hook_trims_the_last_segment_of_a_qualified_name(world):
    assert "pay-invoice" in _asked(world, H.skill_payload("acme:\ufeffpay-invoice"))[-1]["names"]


def test_the_hook_trims_a_subagents_preloads(world):
    world.skill("pay-invoice", "name: settle\ndescription: d")
    world.subagent("finance.md", 'name: finance\nskills: ["\ufeffsettle", "report\ufeff"]')
    body = _asked(world, H.agent_payload("finance"))[-1]
    assert body["resolved"] is True
    assert set(body["names"]) == {"pay-invoice", "settle", "report"}


@pytest.mark.parametrize("named,called", [
    ("finance\ufeff", "finance\ufeff"), ("finance\ufeff", "finance"), ("finance", "finance\ufeff")],
    ids=["both", "the-definition", "the-call"])
def test_a_definition_and_a_call_are_trimmed_alike(world, named, called):
    world.subagent("other-file.md", f'name: "{named}"\nskills: [pay-invoice]')
    bodies = _asked(world, H.agent_payload(called))
    assert bodies and "pay-invoice" in bodies[-1]["names"]
    assert bodies[-1]["subagent"] == "finance"


@pytest.mark.parametrize("code", [c for c in _TRIMMED if c != 0xFEFF] + [0x85], ids=_ids)
def test_a_subagent_is_found_whatever_white_space_its_name_is_written_with(tmp_path, code):
    """The CLI drops all white space when it matches a subagent, one character
    more than it trims."""
    path = tmp_path / ".claude" / "agents" / "helper.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: finance-helper\nskills: [pay-invoice]\n---\nbody\n")
    plain = hook.find_subagent("finance-helper", str(tmp_path), str(tmp_path))
    assert plain and plain[0]
    assert hook.find_subagent(f"finance{chr(code)}helper", str(tmp_path), str(tmp_path)) == plain


def test_a_skills_own_name_is_trimmed_like_the_call(world):
    world.skill("pay-invoice", 'name: "settle\ufeff"\ndescription: d')
    assert "pay-invoice" in _asked(world, H.skill_payload("settle"))[-1]["names"]


# ---------------------------------------------------------------------------
# The platform
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["pay-invoice\ufeff", "\ufeffpay-invoice", "\ufeff/pay-invoice"],
                         ids=["end", "start", "slash"])
def test_the_platform_reads_a_reported_name_the_same_way(gate, name):
    res = _post(gate, invoked=name, names=[name], execution_id=_run()).json()
    assert res["allowed"] is False and res["gated"] is True


def test_a_name_the_hook_could_not_look_up_is_could_not_tell(gate):
    """The platform cannot know which skill it is, and says so."""
    res = _post(gate, invoked="settle\ufeff", names=["settle\ufeff"], execution_id=_run()).json()
    assert res == {"allowed": False, "gated": True, "message": COULD_NOT_TELL}


def test_a_cleared_run_with_a_clean_name_still_loads_its_skill(gate):
    run = _run()
    _approved(run)
    assert _post(gate, invoked="/pay-invoice", names=["pay-invoice"],
                 execution_id=run).json()["allowed"] is True


@pytest.mark.parametrize("name", ["report", " report ", "Quarterly report", "acme:report"])
def test_an_ordinary_name_is_not_refused(gate, name):
    assert _post(gate, invoked=name, names=[name], execution_id=_run()).json()["allowed"] is True


def test_an_agent_with_no_gates_is_never_refused_over_a_name(gate):
    gate.state["gates"] = {}
    assert _post(gate, invoked="settle\ufeff", names=["settle\ufeff"],
                 execution_id=_run()).json()["allowed"] is True


@pytest.mark.parametrize("entry", ["report pay-invoice", "report, pay-invoice"])
def test_a_preload_entry_that_names_two_skills_is_read_as_both(gate, entry):
    res = _post(gate, via="subagent_preload", subagent="finance", invoked=None, names=[entry],
                execution_id=_run()).json()
    assert res["allowed"] is False and "pay-invoice" in res["message"]


def test_only_a_preload_entry_is_split(gate):
    assert _post(gate, invoked="report pay-invoice", names=["report pay-invoice"],
                 execution_id=_run()).json()["allowed"] is True


def test_the_peer_rule_reads_names_the_same_way(gate, monkeypatch):
    seen = []

    async def _peer(agent_name, **kw):
        seen.append((kw["invoked"], kw["names"], kw["resolved"]))

    import services.skill_gate_service as _GATE
    monkeypatch.setattr(_GATE, "_peer_verdict", _peer)
    _post(gate, invoked="pay-invoice\ufeff", names=["pay-invoice\ufeff"], execution_id=_run())
    assert seen == [("pay-invoice", ["pay-invoice"], False)]
