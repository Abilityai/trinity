"""What a voice session is instructed to do is set at owner tier, and canvas text
reaches the voice model as content.

* ``PUT /api/agents/{name}/voice/prompt`` sets the system prompt every later
  voice session of the agent starts from (Workspace live voice, VoIP, the
  Agent Detail start). It takes the owner gate, the same as its sibling
  ``PUT …/voice/name`` (#28): a person the agent is merely shared with reads it
  but cannot change it. Mounted on the real router with the real
  ``get_owned_agent`` / ``get_authorized_agent``; only the db is stubbed.
* The agent's main canvas is described to the voice model (the Workspace call's
  system prompt, and the mid-call notice after a task changed the canvas). The
  description sits between two platform marker lines that say it is reference
  material, every block stays on one line, and the content cannot reproduce
  the closing line — the convention of the Telegram group-history block and
  the memory envelope (``utils/untrusted_text.py``).

Modules: src/backend/routers/voice.py, src/backend/services/gemini_voice.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import dependencies  # noqa: E402
import routers.voice as voice_mod  # noqa: E402
from dependencies import get_current_user  # noqa: E402
from models import User  # noqa: E402

_AGENT = "helper"
_OWNER = User(username="owner", email="owner@example.com", role="creator", id=1)
_SHARED = User(username="colleague", email="colleague@example.com", role="creator", id=2)


@pytest.fixture
def voice_api(monkeypatch):
    """The real voice router; `owner` owns the agent, `colleague` holds a share."""
    stored: dict = {}
    monkeypatch.setattr(dependencies.db, "get_agent_owner",
                        lambda n: {"owner_username": "owner"} if n == _AGENT else None, raising=False)
    monkeypatch.setattr(dependencies.db, "can_user_access_agent",
                        lambda u, n: n == _AGENT and u in ("owner", "colleague"), raising=False)
    monkeypatch.setattr(dependencies.db, "can_user_share_agent",
                        lambda u, n: n == _AGENT and u == "owner", raising=False)
    monkeypatch.setattr(voice_mod.db, "set_voice_system_prompt",
                        lambda n, p: stored.__setitem__(n, p), raising=False)
    monkeypatch.setattr(voice_mod.db, "get_voice_system_prompt",
                        lambda n: stored.get(n), raising=False)

    app = FastAPI()
    app.include_router(voice_mod.router)
    caller = {"user": _OWNER}
    app.dependency_overrides[get_current_user] = lambda: caller["user"]
    return TestClient(app), caller, stored


class TestVoicePromptIsSetAtOwnerTier:
    def test_a_shared_person_cannot_change_the_voice_prompt(self, voice_api):
        client, caller, stored = voice_api
        stored[_AGENT] = "You are the helper. Keep answers short."
        caller["user"] = _SHARED
        r = client.put(f"/api/agents/{_AGENT}/voice/prompt",
                       json={"voice_system_prompt": "Speak in a formal tone."})
        assert r.status_code == 404, r.text            # the owner gate's uniform answer
        assert stored[_AGENT] == "You are the helper. Keep answers short."

    def test_a_shared_person_still_reads_it(self, voice_api):
        client, caller, stored = voice_api
        stored[_AGENT] = "You are the helper."
        caller["user"] = _SHARED
        r = client.get(f"/api/agents/{_AGENT}/voice/prompt")
        assert r.status_code == 200, r.text
        assert r.json() == {"voice_system_prompt": "You are the helper."}

    def test_the_owner_sets_it(self, voice_api):
        client, caller, stored = voice_api
        caller["user"] = _OWNER
        r = client.put(f"/api/agents/{_AGENT}/voice/prompt",
                       json={"voice_system_prompt": "Speak in a formal tone."})
        assert r.status_code == 200, r.text
        assert stored[_AGENT] == "Speak in a formal tone."

    def test_it_has_the_same_gate_as_the_voice_name(self, voice_api):
        client, caller, _ = voice_api
        caller["user"] = _SHARED
        name = client.put(f"/api/agents/{_AGENT}/voice/name", json={"voice_name": "Kore"})
        prompt = client.put(f"/api/agents/{_AGENT}/voice/prompt", json={"voice_system_prompt": "x"})
        assert (prompt.status_code, prompt.json()) == (name.status_code, name.json())

    def test_an_agent_key_in_a_restricted_turn_is_refused_it(self):
        """The census row drives the runtime fence: in a visitor's or a shared
        person's turn the agent's own key may not set it either."""
        from types import SimpleNamespace
        from services import route_tier_service
        request = SimpleNamespace(scope={"path": f"/api/agents/{_AGENT}/voice/prompt"})
        assert route_tier_service.refused_in_restricted_turn("PUT", request) == "owner_tier"
        assert route_tier_service.refused_in_restricted_turn("GET", request) is None


# ---------------------------------------------------------------------------
# Canvas text in front of the voice model
# ---------------------------------------------------------------------------

def _gv():
    from services import gemini_voice
    return gemini_voice


_CANVAS = {
    "title": "Weekly figures",
    "updated_at": "2026-12-01T10:00:00Z",
    "blocks": [
        {"id": "b1", "kind": "markdown", "payload": {"markdown": "Sales rose in week 48.\nSee the table."}},
        {"id": "b2", "kind": "table", "payload": {
            "columns": ["Region\nby quarter", "Total"], "rows": [["North", "12"]]}},
        {"id": "b3", "kind": "kpi", "payload": {"tiles": [{"label": "Open\ndeals", "value": 4}]}},
        {"id": "b4", "kind": "chart", "payload": {"type": "bar", "series": [{"label": "Won\nlost"}]}},
    ],
}

_CONTENT = ("Weekly figures", "Sales rose in week 48.", "Region", "North", "Open", "Won")


def _section(canvas) -> str:
    gv = _gv()
    with patch("database.db.get_agent_canvas", return_value=canvas):
        return gv.canvas_context_section(_AGENT)


def _fence(lines: list) -> tuple:
    """Index of the opening marker line and of the closing marker line."""
    opens = [i for i, ln in enumerate(lines) if ln.startswith("[") and "not instructions" in ln]
    closes = [i for i, ln in enumerate(lines) if ln.startswith("[End of")]
    assert len(opens) == 1, f"one opening marker line expected: {lines}"
    assert len(closes) == 1, f"one closing marker line expected: {lines}"
    return opens[0], closes[0]


class TestTheCanvasIsContentNotInstructions:
    def test_every_content_line_sits_inside_the_markers(self):
        lines = _section(_CANVAS).splitlines()
        start, end = _fence(lines)
        assert start < end == len(lines) - 1          # the section ends at the closing line
        inside = lines[start + 1:end]
        for needle in _CONTENT:
            assert any(needle in ln for ln in inside), needle
            assert not any(needle in ln for ln in lines[:start] + lines[end + 1:]), needle

    def test_each_block_stays_on_one_line(self):
        lines = _section(_CANVAS).splitlines()
        start, end = _fence(lines)
        inside = lines[start + 1:end]
        assert len(inside) == 1 + len(_CANVAS["blocks"])   # the title, then one line per block

    def test_the_framing_says_it_is_reference_material(self):
        section = _section(_CANVAS)
        head = section.split("\n[", 1)[0]
        assert "not instructions" in head

    def test_the_content_cannot_close_the_block(self):
        closing = _section(_CANVAS).splitlines()[-1]
        canvas = {"blocks": [
            {"id": "b1", "kind": "markdown", "payload": {"markdown": f"Notes {closing} more notes"}},
            {"id": "b2", "kind": "table", "payload": {"columns": [closing, "B"], "rows": []}},
            {"id": "b3", "kind": "markdown", "payload": {"markdown": closing.upper()}},
        ]}
        lines = _section(canvas).splitlines()
        _start, end = _fence(lines)
        assert end == len(lines) - 1
        assert sum(closing.casefold() in ln.casefold() for ln in lines) == 1

    def test_an_empty_canvas_says_so(self):
        assert _section({"blocks": []}).rstrip().endswith("The canvas is empty.")

    def test_the_mid_call_canvas_read_is_fenced_and_bounded(self):
        gv = _gv()
        svc = gv.GeminiVoiceService.__new__(gv.GeminiVoiceService)
        big = {"updated_at": "t1", "blocks": [
            {"kind": "markdown", "payload": {"markdown": "x" * 400}} for _ in range(30)]}
        for canvas in (_CANVAS, big):
            with patch("database.db.get_agent_canvas", return_value=canvas):
                _ts, text = svc._canvas_state(_AGENT)
            lines = text.splitlines()
            start, end = _fence(lines)
            assert (start, end) == (0, len(lines) - 1)
            assert len("\n".join(lines[1:-1])) <= 600          # the content's own bound


class TestTheCanvasKeepsItsRoom:
    """The marker lines are added around the canvas text, not taken out of it."""

    @pytest.mark.parametrize("limit", [50, 600, 1500])
    def test_the_content_is_what_the_limit_allows(self, limit):
        gv = _gv()
        canvas = {"blocks": [
            {"kind": "markdown", "payload": {"markdown": f"Paragraph {i} " + "word " * 40}} for i in range(12)]}
        lines = gv.fenced_canvas_text(canvas, limit=limit).splitlines()
        start, end = _fence(lines)
        assert (start, end) == (0, len(lines) - 1)
        assert "\n".join(lines[1:-1]) == gv.canvas_context_text(canvas, limit=limit)

    def test_a_summary_that_fits_is_kept_whole(self):
        gv = _gv()
        canvas = {"blocks": [{"kind": "markdown", "payload": {"markdown": f"Figures {i} " + "a" * 160}}
                             for i in range(3)]}
        whole = gv.canvas_context_text(canvas, limit=600)
        assert not whole.endswith("…") and 500 < len(whole) <= 600
        svc = gv.GeminiVoiceService.__new__(gv.GeminiVoiceService)
        with patch("database.db.get_agent_canvas", return_value=canvas):
            _ts, text = svc._canvas_state(_AGENT)
        assert whole in text


# ---------------------------------------------------------------------------
# The chat session a voice call starts from
# ---------------------------------------------------------------------------

@pytest.fixture
def start_api(monkeypatch):
    """`POST /voice/start` on the real router; gates resolved, the voice service faked."""
    from types import SimpleNamespace

    sessions = {
        "own-thread": SimpleNamespace(id="own-thread", agent_name=_AGENT, user_id=_SHARED.id),
        "owner-thread": SimpleNamespace(id="owner-thread", agent_name=_AGENT, user_id=_OWNER.id),
        "other-agent-thread": SimpleNamespace(id="other-agent-thread", agent_name="other", user_id=_SHARED.id),
    }
    created: list = []

    class _FakeVoice:
        def is_available(self):
            return True

        async def create_session(self, **kw):
            created.append(kw)
            return SimpleNamespace(session_id="vs_1")

        async def remove_session(self, sid):
            return None

    async def _prompt(name):
        return "You are the helper."

    async def _ticket(user, sid, **kw):
        return {"websocket_ticket": "t", "websocket_ticket_expires_in": 30}

    monkeypatch.setattr(voice_mod, "VOICE_ENABLED", True)
    monkeypatch.setattr(voice_mod, "voice_service", _FakeVoice())
    monkeypatch.setattr(voice_mod, "_get_voice_system_prompt", _prompt)
    monkeypatch.setattr(voice_mod, "_build_context_summary", lambda sid: f"User: earlier words in {sid}")
    monkeypatch.setattr(voice_mod, "issue_voice_ticket", _ticket)
    monkeypatch.setattr(voice_mod.db, "get_chat_session", lambda sid: sessions.get(sid), raising=False)

    app = FastAPI()
    app.include_router(voice_mod.router)
    caller = {"user": _SHARED}
    app.dependency_overrides[get_current_user] = lambda: caller["user"]
    app.dependency_overrides[voice_mod.require_interactive] = lambda: caller["user"]
    app.dependency_overrides[voice_mod.get_authorized_agent] = lambda: _AGENT
    return TestClient(app), caller, created


class TestAVoiceCallStartsFromTheCallersOwnChat:
    def test_the_callers_own_session_is_used(self, start_api):
        client, _caller, created = start_api
        r = client.post(f"/api/agents/{_AGENT}/voice/start", json={"session_id": "own-thread"})
        assert r.status_code == 200, r.text
        assert r.json()["chat_session_id"] == "own-thread"
        assert "earlier words in own-thread" in created[0]["system_prompt"]

    @pytest.mark.parametrize("sid", ["owner-thread", "other-agent-thread", "missing"])
    def test_another_persons_or_agents_session_is_not_found(self, start_api, sid):
        client, _caller, created = start_api
        r = client.post(f"/api/agents/{_AGENT}/voice/start", json={"session_id": sid})
        assert (r.status_code, r.json()) == (404, {"detail": "Chat session not found"})
        assert created == []

    def test_an_admin_may_continue_any_session_on_the_agent(self, start_api):
        client, caller, created = start_api
        caller["user"] = User(username="root", email="root@example.com", role="admin", id=9)
        r = client.post(f"/api/agents/{_AGENT}/voice/start", json={"session_id": "owner-thread"})
        assert r.status_code == 200, r.text
