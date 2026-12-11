"""GCHAT-CARDS — structured alert cards for Google Chat webhook posts (no network).

`services/google_chat_cards.py` renders a validated `GoogleChatCard` block to
Google Chat `cardsV2`. Proves:

- alert, digest and resolved cards match their reviewed snapshots
  (`fixtures/google_chat_cards/*.json`; regenerate with
  `UPDATE_CARD_SNAPSHOTS=1` and review the diff);
- every rendered card stays inside Google's card schema and limits: one widget
  kind per widget, at most 100 widgets, at most two buttons, a 64-character
  card id, header text within 200 characters;
- every caller-supplied string is HTML-escaped, and the only markup in the
  card is the renderer's own (`<b>`, `<i>`, `<font color>` from a fixed
  palette);
- test mode says so in the header subtitle and in a muted note;
- the fallback text is short (`P1 <agent>: <title>`), never the whole card;
- the block is validated: unknown kind, severity or icon, too many fields,
  links or items, and over-long text are refused.
"""

import json
import os
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

pytestmark = pytest.mark.unit

SNAPSHOTS = Path(__file__).parent / "fixtures" / "google_chat_cards"
WIDGET_KINDS = {"textParagraph", "decoratedText", "buttonList", "divider", "columns"}
ALLOWED_TAG = re.compile(r'</?(?:b|i|br)>|<font color="#[0-9A-F]{6}">|</font>')

ALERT = {
    "kind": "alert",
    "severity": "P1",
    "title": "Staging coordinator not answering for 15 min",
    "agent": "db-ops",
    "environment": "staging",
    "summary": "The staging coordinator has not answered health checks for 15 minutes. "
               "3 queued jobs are waiting.",
    "fields": [
        {"label": "Open since", "value": "19:31 UTC", "icon": "schedule"},
        {"label": "Queued jobs", "value": "3", "icon": "list"},
        {"label": "Item", "value": "oq-42", "icon": "tag"},
    ],
    "recommendation": "Approve the coordinator restart proposal in Trinity.",
    "actor": "A person approves; agents never restart prod or staging on their own.",
    "links": [
        {"label": "Open in Trinity", "url": "https://trinity.example.com/operations?tab=needs-response&item=oq-42"},
        {"label": "View agent", "url": "https://trinity.example.com/agents/db-ops"},
    ],
}

DIGEST = {
    "kind": "digest",
    "title": "Fleet Monitor digest · 2026-12-07",
    "agent": "fleet-monitor",
    "environment": "dev",
    "metrics": [
        {"label": "Needs you", "value": "2", "tone": "alert"},
        {"label": "Done by Fleet Monitor", "value": "1", "tone": "ok"},
        {"label": "Noise (recorded only)", "value": "14", "tone": "info"},
    ],
    "items": [
        {"severity": "P1", "title": "db-ops: staging coordinator not answering", "detail": "open 15 min"},
        {"severity": "P2", "title": "catalog-ops: sync failed twice", "detail": "open 3 h"},
    ],
    "links": [{"label": "Open digest", "url": "https://trinity.example.com/agents/fleet-monitor?tab=reports"}],
}

RESOLVED = {
    "kind": "resolved",
    "title": "Staging coordinator not answering for 15 min",
    "agent": "db-ops",
    "environment": "staging",
    "summary": "Cleared at 19:58 UTC after the approved restart.",
    "links": [{"label": "Open in Trinity", "url": "https://trinity.example.com/operations?tab=resolved"}],
}


@pytest.fixture
def cards():
    from services import google_chat_cards
    return google_chat_cards


def _model(block):
    from models import GoogleChatCard
    return GoogleChatCard.model_validate(block)


def _widgets(card):
    for section in card["cardsV2"][0]["card"]["sections"]:
        for w in section["widgets"]:
            if "columns" in w:
                for col in w["columns"]["columnItems"]:
                    yield from col["widgets"]
            yield w


def _texts(card):
    c = card["cardsV2"][0]["card"]
    yield c["header"]["title"]
    yield c["header"].get("subtitle", "")
    for s in c["sections"]:
        yield s.get("header", "")
    for w in _widgets(card):
        if "textParagraph" in w:
            yield w["textParagraph"]["text"]
        if "decoratedText" in w:
            d = w["decoratedText"]
            yield d["text"]
            yield d.get("topLabel", "")
            yield d.get("bottomLabel", "")
        if "buttonList" in w:
            for b in w["buttonList"]["buttons"]:
                yield b["text"]


def _assert_within_schema(card):
    assert set(card) == {"cardsV2"} and len(card["cardsV2"]) == 1
    entry = card["cardsV2"][0]
    assert 1 <= len(entry["cardId"]) <= 64
    header = entry["card"]["header"]
    assert 1 <= len(header["title"]) <= 200 and len(header.get("subtitle", "")) <= 200
    assert "imageUrl" not in header  # the Trinity host is not fetchable by Google
    widgets = list(_widgets(card))
    assert 1 <= len(widgets) <= 100
    buttons = 0
    for w in widgets:
        assert len(w) == 1 and set(w) <= WIDGET_KINDS, w
        if "buttonList" in w:
            for b in w["buttonList"]["buttons"]:
                buttons += 1
                assert b["onClick"]["openLink"]["url"].startswith("https://")
                assert b["type"] in ("FILLED", "OUTLINED")
        if "decoratedText" in w and "startIcon" in w["decoratedText"]:
            icon = w["decoratedText"]["startIcon"]
            assert set(icon) == {"materialIcon"} and re.fullmatch(r"[a-z_]+", icon["materialIcon"]["name"])
    assert buttons <= 2
    for s in entry["card"]["sections"]:
        assert s["widgets"], "a section needs at least one widget"
    for t in _texts(card):
        assert len(t) <= 2000
        stripped = ALLOWED_TAG.sub("", t)
        assert "<" not in stripped and ">" not in stripped, t


def _snapshot(name, card):
    path = SNAPSHOTS / f"{name}.json"
    rendered = json.dumps(card, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("UPDATE_CARD_SNAPSHOTS"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered)
    assert path.is_file(), f"missing snapshot {path}; run with UPDATE_CARD_SNAPSHOTS=1 and review it"
    assert rendered == path.read_text()


@pytest.mark.parametrize("name,block", [("alert_p1", ALERT), ("digest", DIGEST), ("resolved", RESOLVED),
                                        ("alert_p1_test", {**ALERT, "test": True})])
def test_cards_match_their_snapshots_and_the_schema(cards, name, block):
    card = cards.render(_model(block))
    _assert_within_schema(card)
    _snapshot(name, card)


def test_alert_layout(cards):
    card = cards.render(_model(ALERT))
    c = card["cardsV2"][0]["card"]
    assert c["header"]["title"] == "P1 · Staging coordinator not answering for 15 min"
    assert c["header"]["subtitle"] == "db-ops · staging"
    headers = [s.get("header") for s in c["sections"]]
    assert headers == [None, "What's happening", "Details", "Recommendation", None]
    status = c["sections"][0]["widgets"][0]["decoratedText"]
    assert '<font color="#CC2936">' in status["text"] and status["startIcon"]["materialIcon"]["name"] == "error"
    labels = [w["decoratedText"]["topLabel"] for w in c["sections"][2]["widgets"]]
    assert labels == ["Agent", "Environment", "Open since", "Queued jobs", "Item"]
    buttons = c["sections"][-1]["widgets"][0]["buttonList"]["buttons"]
    assert [(b["text"], b["type"]) for b in buttons] == [("Open in Trinity", "FILLED"), ("View agent", "OUTLINED")]
    assert buttons[0]["color"] == {"red": 0.2157, "green": 0.2549, "blue": 0.3176, "alpha": 1}


def test_test_mode_is_unmistakable(cards):
    c = cards.render(_model({**ALERT, "test": True}))["cardsV2"][0]["card"]
    assert c["header"]["subtitle"] == "TEST — please ignore · db-ops · staging"
    notes = [w["textParagraph"]["text"] for s in c["sections"] for w in s["widgets"] if "textParagraph" in w]
    assert any("Test message" in n and "<i>" in n for n in notes)


@pytest.mark.parametrize("severity,color,icon", [("P1", "#CC2936", "error"), ("P2", "#A15C00", "warning"),
                                                 ("P3", "#2563EB", "info"), ("info", "#2563EB", "info")])
def test_severity_colour_and_icon(cards, severity, color, icon):
    c = cards.render(_model({**ALERT, "severity": severity}))["cardsV2"][0]["card"]
    status = c["sections"][0]["widgets"][0]["decoratedText"]
    assert f'<font color="{color}">' in status["text"] and status["startIcon"]["materialIcon"]["name"] == icon


def test_resolved_is_teal_with_a_check(cards):
    c = cards.render(_model(RESOLVED))["cardsV2"][0]["card"]
    assert c["header"]["title"] == "Resolved · Staging coordinator not answering for 15 min"
    status = c["sections"][0]["widgets"][0]["decoratedText"]
    assert '<font color="#1E7B34">' in status["text"] and status["startIcon"]["materialIcon"]["name"] == "check_circle"


def test_digest_counts_and_items(cards):
    c = cards.render(_model(DIGEST))["cardsV2"][0]["card"]
    assert c["header"]["title"] == "Fleet Monitor digest · 2026-12-07"
    at_a_glance = c["sections"][0]
    assert at_a_glance["header"] == "At a glance"
    rows = [(w["decoratedText"]["topLabel"], w["decoratedText"]["text"]) for w in at_a_glance["widgets"]]
    assert rows[0] == ("Needs you", "<b>2</b>")
    top = c["sections"][1]
    assert top["header"] == "Top items"
    assert '<font color="#CC2936"><b>P1</b></font>' in top["widgets"][0]["decoratedText"]["text"]


def test_everything_a_caller_writes_is_escaped(cards):
    evil = "<script>x</script> & <font color=\"#000000\">"
    block = {**ALERT, "title": evil, "agent": "db-ops", "summary": evil, "recommendation": evil,
             "actor": evil, "fields": [{"label": evil[:40], "value": evil}],
             "links": [{"label": evil[:30], "url": ALERT["links"][0]["url"]}]}
    card = cards.render(_model(block))
    _assert_within_schema(card)
    blob = json.dumps(card)
    assert "<script>" not in blob and "&lt;script&gt;" in blob


@pytest.mark.parametrize("block,expected", [
    (ALERT, "P1 db-ops: Staging coordinator not answering for 15 min"),
    ({**ALERT, "agent": None}, "P1: Staging coordinator not answering for 15 min"),
    (RESOLVED, "Resolved db-ops: Staging coordinator not answering for 15 min"),
    (DIGEST, "Fleet Monitor digest · 2026-12-07"),
])
def test_fallback_text_is_short(cards, block, expected):
    assert cards.fallback_text(_model(block)) == expected


@pytest.mark.parametrize("change", [
    {"kind": "banner"},
    {"severity": "P0"},
    {"title": ""},
    {"title": "t" * 121},
    {"summary": "s" * 1001},
    {"fields": [{"label": "a", "value": "b", "icon": "skull"}]},
    {"fields": [{"label": "a", "value": "b"}] * 9},
    {"links": [{"label": "a", "url": "https://x.example/a"}] * 3},
    {"links": [{"label": "a", "url": "javascript:alert(1)"}]},
    {"items": [{"title": "a"}] * 11},
    {"metrics": [{"label": "a", "value": "1"}] * 5},
    {"agent": "Bad Agent"},
    {"unknown": 1},
])
def test_bad_blocks_are_refused(change):
    with pytest.raises(ValidationError):
        _model({**ALERT, **change})


# --- GCHAT-CARDS announcements: posts a team makes to the people who use a service ---

ANNOUNCE = {
    "kind": "announcement", "tone": "scheduled", "title": "Warehouse upgrade on Tuesday at 9 PM ET",
    "environment": "Warehouse",
    "summary": "We are upgrading the warehouse to a newer release. Queries may stop for about 15 minutes.",
    "fields": [{"label": "When", "value": "Tuesday, 9:00 to 9:15 PM ET", "icon": "event"},
               {"label": "Impact", "value": "Running queries may fail; retry after 9:15 PM", "icon": "timer"}],
    "recommendation": "Save your work and avoid starting long queries at that time.",
    "signature": "— Platform team",
}


@pytest.mark.parametrize("tone,color,icon,word", [
    ("scheduled", "#2563EB", "event", "Planned maintenance"),
    ("complete", "#1E7B34", "check_circle", "Complete"),
    ("incident", "#CC2936", "error", "Service disruption"),
    ("all_clear", "#1E7B34", "check_circle", "Back to normal"),
])
def test_announcement_tones(cards, tone, color, icon, word):
    card = cards.render(_model({**ANNOUNCE, "tone": tone}))
    _assert_within_schema(card)
    first = card["cardsV2"][0]["card"]["sections"][0]["widgets"][0]["decoratedText"]
    assert first["startIcon"]["materialIcon"]["name"] == icon
    assert f'<font color="{color}"><b>{word}</b></font>' in first["text"]
    header = card["cardsV2"][0]["card"]["header"]
    assert header["title"] == ANNOUNCE["title"]
    assert header["subtitle"] == "Warehouse"


def test_announcement_layout_and_signature(cards):
    card = cards.render(_model(ANNOUNCE))
    sections = card["cardsV2"][0]["card"]["sections"]
    assert [s.get("header") for s in sections] == [None, "What's happening", "Details", "What you can do", None]
    assert "— Platform team" in json.dumps(sections[-1], ensure_ascii=False)
    assert "smart_toy" not in json.dumps(card), "an announcement never names an agent"


def test_announcement_preview_note_and_fallback(cards):
    block = {**ANNOUNCE, "test": True, "test_note": "Preview of a Analytics Users post"}
    card = cards.render(_model(block))
    header = card["cardsV2"][0]["card"]["header"]
    assert header["subtitle"] == "TEST — please ignore · Warehouse"
    assert "Preview of a Analytics Users post" in json.dumps(card)
    assert cards.fallback_text(_model(ANNOUNCE)) == "Planned maintenance: Warehouse upgrade on Tuesday at 9 PM ET"


def test_announcement_needs_a_tone_and_no_agent(cards):
    with pytest.raises(Exception):
        _model({**ANNOUNCE, "tone": None})
    with pytest.raises(Exception):
        _model({**ANNOUNCE, "agent": "db-ops"})
    with pytest.raises(Exception):
        _model({**ANNOUNCE, "test_note": "x" * 81})


@pytest.mark.parametrize("name,tone", [("announce_scheduled", "scheduled"), ("announce_complete", "complete"),
                                       ("announce_incident", "incident"), ("announce_all_clear", "all_clear")])
def test_announcement_snapshots(cards, name, tone):
    card = cards.render(_model({**ANNOUNCE, "tone": tone}))
    _assert_within_schema(card)
    _snapshot(name, card)


def test_approval_notice_snapshot(cards):
    card = cards.render_approval_notice(
        agent_name="ops-agent", space_label="Users", preview="Planned maintenance: upgrade tonight\nAbout 15 minutes.",
        review_url="https://trinity.example.com/operations?tab=needs-response&item=oq-1",
        expires_at="2026-01-02 21:00 UTC", test=True)
    _assert_within_schema(card)
    _snapshot("approval_notice", card)


# --- Palette: readable status colours, configurable per deployment -------------

def _luminance(hex_color):
    def chan(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def _contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


CHAT_DARK_BACKGROUND = "#1F1F1F"


@pytest.mark.parametrize("role", ["alert", "warn", "ok", "info", "muted"])
def test_status_colours_are_readable_on_white_and_dark(cards, role):
    color = cards.palette()[role]
    # WCAG AA for normal text on Chat's light theme.
    assert _contrast(color, "#FFFFFF") >= 4.5, (role, color)
    # A colour cannot reach 4.5:1 on both white and Chat's dark theme; the tinted words
    # are bold and sit next to an icon and a status word, so 3:1 is the dark floor.
    assert _contrast(color, CHAT_DARK_BACKGROUND) >= 3.0, (role, color)


def test_primary_button_label_is_readable(cards):
    assert _contrast(cards.palette()["button"], "#FFFFFF") >= 4.5


def test_palette_is_configurable(cards, monkeypatch):
    monkeypatch.setenv("GOOGLE_CHAT_CARD_COLORS", "alert=#B3261E, ok = #00696f ,button=#123456")
    p = cards.palette()
    assert p["alert"] == "#B3261E" and p["ok"] == "#00696F" and p["button"] == "#123456"
    c = cards.render(_model(ALERT))["cardsV2"][0]["card"]
    assert '<font color="#B3261E">' in c["sections"][0]["widgets"][0]["decoratedText"]["text"]
    button = c["sections"][-1]["widgets"][0]["buttonList"]["buttons"][0]
    assert button["color"] == {"red": 0.0706, "green": 0.2039, "blue": 0.3373, "alpha": 1}


@pytest.mark.parametrize("bad", ["alert=red", "alert=#12345", "alert=#1234567", "nope=#FFFFFF",
                                 "alert=#FFFFFF\"><script>", "garbage"])
def test_bad_palette_entries_are_ignored(cards, monkeypatch, bad):
    monkeypatch.setenv("GOOGLE_CHAT_CARD_COLORS", bad)
    assert cards.palette() == cards.DEFAULT_PALETTE


# --- OPS-001-LINK: a digest row can open its own item --------------------------------------------

ROWS_WITH_LINKS = {
    **DIGEST,
    "items": [
        {"title": "Disable reflection b09c906", "detail": "Impact: low",
         "url": "https://trinity.example.com/operations?tab=needs-response&item=a1", "url_label": "Answer"},
        {"title": "Drop empty reflection 1c49", "url": "https://trinity.example.com/operations?item=a2"},
        {"title": "No link on this row"},
    ],
}


def test_a_row_with_a_url_gets_its_own_button_and_the_closing_buttons_stay_two(cards):
    card = cards.render(_model(ROWS_WITH_LINKS))
    _assert_within_schema(card)
    rows = [w["decoratedText"] for w in _widgets(card)
            if "decoratedText" in w and "Reflection" in w["decoratedText"]["text"].title()
            or "decoratedText" in w and "No link" in w["decoratedText"]["text"]]
    by_text = {r["text"]: r for r in rows}
    first = next(r for t, r in by_text.items() if "b09c906" in t)
    assert first["button"] == {"text": "Answer", "onClick": {"openLink": {
        "url": "https://trinity.example.com/operations?tab=needs-response&item=a1"}}}
    second = next(r for t, r in by_text.items() if "1c49" in t)
    assert second["button"]["text"] == "Open"
    third = next(r for t, r in by_text.items() if "No link" in t)
    assert "button" not in third


def test_a_row_url_is_in_the_preview_text(cards):
    text = cards.preview_text(_model(ROWS_WITH_LINKS), limit=None)
    assert "- Disable reflection b09c906 (Impact: low) https://trinity.example.com/operations?tab=needs-response&item=a1" in text


@pytest.mark.parametrize("item", [
    {"title": "t", "url": "javascript:alert(1)"},
    {"title": "t", "url": "https://x.example/a b"},
    {"title": "t", "url": "https://x.example/a", "url_label": "x" * 21},
    {"title": "t", "url_label": "Answer"},
])
def test_a_row_link_is_validated(item):
    with pytest.raises(ValidationError):
        _model({**DIGEST, "items": [item]})
