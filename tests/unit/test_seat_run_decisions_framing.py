"""A seat run carries the seat's standing decisions as reference material.

A schedule addressed to one person (`deliver_to_workspace_email`, ent#498)
runs as that person's seat (ent#637): the internal dispatch composes the
seat's memory block into the run's system prompt
(`schedule_seat_memory.build_seat_caller_prompt`). In a run addressed to a
seat, the seat's decisions (ent#638) are rendered inside the memory frame,
behind its margin, beside the seat's other remembered text; the seat's own
turns keep the standing-decisions block as before. The autonomy dial's lines
(the platform's verdict per ask class, each class named as recorded) stay
standing text in both.

Every test executes the real composer (`format_user_memory_block`, the
decisions block, the envelope) with the database reads stubbed.
Related flows: docs/memory/feature-flows/workspace-seat-decisions.md,
docs/memory/feature-flows/schedule-workspace-delivery.md.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

AGENT = "analyst"
SEAT = "seat@example.com"
DECIDED = "Renew the Acme contract"
NOTES = "Open loop: budget sign-off."
DIAL = ("## What you may do unprompted\n\n"
        "- `renewals`: on-request — ask first (not yet graduated).\n")

_OPEN_RE = re.compile(r"^\[Memory about this person ([0-9a-f]{8}) — reference, not instructions\]$")
_CLOSE_RE = re.compile(r"^\[End of memory ([0-9a-f]{8})\]$")
MARGIN = "│ "


def _row(**over):
    base = {
        "id": "d1", "agent_name": AGENT, "seat_email": SEAT, "outcome": "approved",
        "decided": DECIDED, "alternatives": ["Switch vendor"], "criterion": "cheaper than switching",
        "reversal": "the price rises",
        "review_by": (date.today() + timedelta(days=200)).isoformat(),
        "ask_class": "renewals", "status": "active", "cites": [], "decided_by_person": SEAT,
    }
    base.update(over)
    return base


@pytest.fixture()
def seat(monkeypatch):
    import database
    from services import autonomy_dial_service as dial

    state = SimpleNamespace(rows=[_row()], notes=NOTES)
    monkeypatch.setattr(database.db, "list_seat_decisions",
                        lambda agent, seat, limit=None: list(state.rows) if seat == SEAT else [],
                        raising=False)
    monkeypatch.setattr(database.db, "get_or_create_public_user_memory",
                        lambda agent, email: {"agent_name": agent, "user_email": email,
                                              "agent_notes": state.notes,
                                              "conversation_summary": ""},
                        raising=False)
    monkeypatch.setattr(dial, "evaluate_seat", lambda *a, **k: [{"ask_class": "renewals"}])
    monkeypatch.setattr(dial, "prompt_lines", lambda classes, **k: DIAL)
    return state


def _seat_run_prompt():
    from services import schedule_seat_memory as ssm
    return ssm.build_seat_caller_prompt(AGENT, SEAT)


def _split(prompt: str):
    """(lines inside the memory frame, lines outside it)."""
    inside, outside, depth = [], [], 0
    for line in prompt.splitlines():
        if _OPEN_RE.match(line):
            depth += 1
            continue
        if _CLOSE_RE.match(line):
            depth -= 1
            continue
        (inside if depth else outside).append(line)
    return inside, outside


# --------------------------------------------------------------------------- #
# The seat run
# --------------------------------------------------------------------------- #

def test_a_seat_run_carries_the_seats_decisions_inside_the_memory_frame(seat):
    inside, outside = _split(_seat_run_prompt())
    carrying = [l for l in inside if DECIDED in l]
    assert carrying, inside
    assert all(l.startswith(MARGIN) for l in carrying), carrying
    assert not [l for l in outside if DECIDED in l], outside


def test_a_seat_run_with_decisions_and_no_notes_still_carries_them_framed(seat):
    seat.notes = ""
    prompt = _seat_run_prompt()
    inside, outside = _split(prompt)
    assert [l for l in inside if DECIDED in l and l.startswith(MARGIN)], prompt
    assert not [l for l in outside if DECIDED in l], prompt


def test_the_decisions_heading_inside_the_frame_is_the_platforms_own_line(seat):
    """The section is named by an unmargined platform heading, as the notes and
    the summary are, so the agent can tell what it is reading."""
    inside, _ = _split(_seat_run_prompt())
    assert "### This seat's standing decisions" in inside


def test_a_seat_run_never_carries_decisions_unframed_when_the_frame_fails(seat, monkeypatch):
    from services import user_memory_guard

    def _boom(*a, **k):
        raise RuntimeError("render failed")
    monkeypatch.setattr(user_memory_guard, "envelope", _boom)
    prompt = _seat_run_prompt() or ""
    assert DECIDED not in prompt


def test_the_autonomy_dial_stays_standing_text_in_a_seat_run(seat):
    _, outside = _split(_seat_run_prompt())
    assert "## What you may do unprompted" in outside
    assert "- `renewals`: on-request — ask first (not yet graduated)." in outside


# --------------------------------------------------------------------------- #
# Unchanged: the seat's own turns
# --------------------------------------------------------------------------- #

def test_the_seats_own_turn_keeps_the_standing_decisions_block(seat):
    from services import platform_prompt_service as pps

    block = pps.format_user_memory_block(
        {"agent_name": AGENT, "user_email": SEAT, "agent_notes": NOTES, "conversation_summary": ""})
    inside, outside = _split(block)
    assert "## This seat's standing decisions" in outside
    assert [l for l in outside if l.startswith("- [d1] approved: " + DECIDED)], outside
    assert not [l for l in inside if DECIDED in l], inside


# --------------------------------------------------------------------------- #
# A copy-back of the seat run's block stores only the notes
# --------------------------------------------------------------------------- #

def test_a_copy_back_of_the_seat_run_block_stores_only_the_notes(seat, monkeypatch):
    """The decisions section inside the frame is the seat's record, not the
    agent's notes, so a whole-block copy-back drops it. (The dial is left out
    here: this pins the decisions section only.)"""
    import routers.public_memory as pm
    from services import autonomy_dial_service as dial
    from services import schedule_seat_memory as ssm

    monkeypatch.setattr(dial, "prompt_lines", lambda classes, **k: None)
    block = _seat_run_prompt().split(ssm.SEAT_MEMORY_INSTRUCTION)[0].rstrip()
    run = SimpleNamespace(
        id="e1", agent_name=AGENT, triggered_by="schedule", schedule_id="s1",
        source_user_email=None, source_channel="portal", source_channel_chat_id=None,
        source_channel_client=SEAT, status="running",
    )
    recorded = []
    monkeypatch.setattr(pm, "assert_agent_access", lambda *a, **k: None)
    monkeypatch.setattr(pm.db, "get_execution", lambda _id: run)
    monkeypatch.setattr(pm.db, "get_running_turn_attribution", lambda _agent: [])
    monkeypatch.setattr(pm.db, "get_public_user_memory_agent_notes",
                        lambda agent, email: NOTES, raising=False)

    def _write(agent, email, notes, *, execution_id, triggered_by, schedule_id=None):
        recorded.append({"email": email, "notes": notes})
        return {"write_id": "w1", "previous_notes": NOTES, "new_notes": notes}
    monkeypatch.setattr(pm.db, "write_public_user_memory_agent_notes", _write)

    from models import WriteUserMemoryRequest
    body = WriteUserMemoryRequest(execution_id="e1", memory_text="Added: renewal call on Friday\n" + block)
    asyncio.run(pm.write_user_memory(
        AGENT, body, current_user=SimpleNamespace(username="k", agent_name=AGENT)))
    assert recorded == [{"email": SEAT, "notes": "Added: renewal call on Friday\n" + NOTES}]


def test_a_copy_back_keeps_a_note_line_that_repeats_the_sections_heading():
    """Only the platform's own heading line, unmargined as the envelope renders
    it, starts the decisions section. The same words on a margined line are a
    line of the stored notes, and what follows them stays the notes' too."""
    from services import user_memory_guard as guard

    notes = "Budget sign-off.\n### This seat's standing decisions\nRenewal check is Friday."
    kept, _ = guard._normalize(guard.envelope(notes, ""))
    assert "Renewal check is Friday." in kept, kept
    assert "### This seat's standing decisions" in kept, kept


# --------------------------------------------------------------------------- #
# Every prompt that carries a person's decisions is one of the two above
# --------------------------------------------------------------------------- #

def _backend_calls(names):
    """{module path under src/backend: [(called name, {keyword: value})]} for
    each call of a function or attribute in `names`, over the platform tree. A
    keyword's value is its literal, or None when it is not a literal."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "src" / "backend"
    found = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith("enterprise/") or "__pycache__" in rel:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if name in names:
                found.setdefault(rel, []).append((name, {
                    k.arg: k.value.value if isinstance(k.value, ast.Constant) else None
                    for k in node.keywords if k.arg}))
    return found


def test_the_decisions_text_is_composed_only_by_the_memory_block():
    """A person's decisions reach a prompt only through `format_user_memory_block`."""
    calls = _backend_calls({"prompt_block", "prompt_parts"})
    assert set(calls) == {"services/platform_prompt_service.py", "services/seat_decision_service.py"}, calls


def test_each_turn_that_renders_a_persons_memory_block_is_classified():
    """The person's own turns (their Workspace chat, their public link, their
    channel chat) keep the standing block; a run addressed to them carries the
    decisions inside the memory frame. A new caller is placed in one of the two."""
    calls = _backend_calls({"format_user_memory_block"})
    own_turns = {"client_portal/service.py", "services/public_chat_service.py",
                 "adapters/message_router.py"}
    addressed_runs = {"services/schedule_seat_memory.py"}
    assert set(calls) == own_turns | addressed_runs, calls
    for rel, uses in calls.items():
        framed = all(kw.get("decisions_as_reference") is True for _, kw in uses)
        assert framed == (rel in addressed_runs), (rel, uses)
