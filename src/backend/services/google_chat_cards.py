"""Structured Google Chat cards for webhook posts (GCHAT-CARDS).

An agent that posts through a Google Chat webhook binding can send a
`GoogleChatCard` block (models.py) instead of bare text. This module renders it
to `cardsV2`, the card format incoming webhooks accept, and builds the short
notification text that rides with it.

Design (Operate mode: the reader is deciding whether to act, on a phone or in a
busy space):

- header: what it is in one line (`P1 · <title>`, `Resolved · <title>`) and
  where it comes from (`<agent> · <environment>`). No header image: Google
  fetches header images itself, and a private Trinity host is not reachable.
- a status row with a Material icon and the severity word in its colour, so
  colour is never the only carrier of meaning;
- "What's happening" (the summary), "Details" (labelled rows with icons),
  "Recommendation" (the one next step, and who takes it);
- at most two buttons: a filled primary ("Open in Trinity") and an outlined
  secondary;
- test mode says so in the header subtitle and in a muted closing note.

Every caller string is HTML-escaped. The only markup in a card is the
renderer's own: `<b>`, `<i>`, `<br>` and `<font color>` from the palette
below (validated #RRGGBB values only).

Colours: every status colour reaches 4.5:1 on white (WCAG AA, Chat's light
theme) and at least 3:1 on Chat's dark theme (#1F1F1F). No colour can reach
4.5:1 on both, which is why the tinted words are bold and always sit next to
an icon and a status word. A deployment can override any role with
`GOOGLE_CHAT_CARD_COLORS`, e.g. `alert=#B3261E,ok=#00696F`; roles: alert,
warn, ok, info, muted, button (the filled primary button, white label). Links are checked by the caller (the binding service requires
them to sit under FRONTEND_URL).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from html import escape
from typing import Optional

from models import GoogleChatCard

logger = logging.getLogger(__name__)

# Palette by role. Severity colours tint one or two bold words next to an icon;
# body text keeps Chat's own ink in both themes. Contrast (white / #1F1F1F):
DEFAULT_PALETTE = {
    "alert": "#CC2936",   # P1, needs a person now     5.33 / 3.09
    "warn": "#A15C00",    # P2, today                  5.19 / 3.18
    "ok": "#1E7B34",      # resolved / OK              5.33 / 3.09
    "info": "#2563EB",    # informational              5.17 / 3.19
    "muted": "#6B7280",   # test-mode note             4.83 / 3.41
    "button": "#374151",  # filled primary button (white label 10.3)
}
PALETTE_ENV = "GOOGLE_CHAT_CARD_COLORS"
_HEX = re.compile(r"#[0-9A-Fa-f]{6}")


def palette() -> dict:
    """DEFAULT_PALETTE with any valid `role=#RRGGBB` overrides from the environment."""
    colors = dict(DEFAULT_PALETTE)
    raw = os.environ.get(PALETTE_ENV, "")
    for entry in raw.split(","):
        if not entry.strip():
            continue
        role, sep, value = (p.strip() for p in entry.partition("="))
        if sep and role in colors and _HEX.fullmatch(value):
            colors[role] = value.upper()
        else:
            logger.warning("[gchat-cards] ignoring %s entry %r (want role=#RRGGBB; roles: %s)",
                           PALETTE_ENV, entry.strip()[:40], ", ".join(DEFAULT_PALETTE))
    return colors


def _button_color(hex_color: str) -> dict:
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return {"red": round(r / 255, 4), "green": round(g / 255, 4), "blue": round(b / 255, 4), "alpha": 1}


# (role, icon, words)
SEVERITY = {
    "P1": ("alert", "error", "Needs a person now"),
    "P2": ("warn", "warning", "Needs attention today"),
    "P3": ("info", "info", "For the digest"),
    "info": ("info", "info", "For your information"),
}
TONE = {"alert": ("alert", "error"), "warn": ("warn", "warning"), "ok": ("ok", "check_circle"),
        "info": ("info", "info")}
DETAIL_ICONS = {"agent": "smart_toy", "environment": "dns"}
TEST_LABEL = "TEST — please ignore"
DEFAULT_TEST_NOTE = "Test message from Trinity. No action needed."
# Announcements: (role, icon, status word). Words a service's users read, no jargon.
ANNOUNCE = {
    "scheduled": ("info", "event", "Planned maintenance"),
    "complete": ("ok", "check_circle", "Complete"),
    "incident": ("alert", "error", "Service disruption"),
    "all_clear": ("ok", "check_circle", "Back to normal"),
}


def _e(text: Optional[str]) -> str:
    return escape(text or "", quote=False)


def _tint(role: str, text: str) -> str:
    return f'<font color="{palette()[role]}"><b>{text}</b></font>'


def _icon(name: str) -> dict:
    return {"materialIcon": {"name": name}}


def _row(text: str, *, icon: Optional[str] = None, top: Optional[str] = None,
         bottom: Optional[str] = None) -> dict:
    d: dict = {}
    if icon:
        d["startIcon"] = _icon(icon)
    if top:
        d["topLabel"] = _e(top)
    d["text"] = text
    if bottom:
        d["bottomLabel"] = _e(bottom)
    d["wrapText"] = True
    return {"decoratedText": d}


def _origin(card: GoogleChatCard) -> str:
    parts = [p for p in ((TEST_LABEL if card.test else None), card.agent, card.environment) if p]
    return " · ".join(parts)


def _header(card: GoogleChatCard) -> dict:
    lead = {"alert": card.severity if card.severity != "info" else "Info", "resolved": "Resolved", "digest": None,
            "announcement": None}
    prefix = lead[card.kind]
    header = {"title": _e(f"{prefix} · {card.title}" if prefix else card.title)[:200]}
    origin = _origin(card)
    if origin:
        header["subtitle"] = _e(origin)[:200]
    return header


def _buttons(card: GoogleChatCard) -> Optional[dict]:
    if not card.links:
        return None
    buttons = []
    for i, link in enumerate(card.links):
        b = {"text": _e(link.label), "onClick": {"openLink": {"url": link.url}}}
        if i == 0:
            b["type"] = "FILLED"
            b["color"] = _button_color(palette()["button"])
        else:
            b["type"] = "OUTLINED"
        buttons.append(b)
    return {"buttonList": {"buttons": buttons}}


def _test_note(card: GoogleChatCard) -> Optional[dict]:
    if not card.test:
        return None
    return {"textParagraph": {"text": f'<font color="{palette()["muted"]}"><i>{_e(card.test_note or DEFAULT_TEST_NOTE)}</i></font>'}}


def _signature(card: GoogleChatCard) -> Optional[dict]:
    if not card.signature:
        return None
    return {"textParagraph": {"text": _e(card.signature)}}


def _closing(card: GoogleChatCard) -> Optional[dict]:
    widgets = [w for w in (_signature(card), _test_note(card), _buttons(card)) if w]
    return {"widgets": widgets} if widgets else None


def _alert_sections(card: GoogleChatCard) -> list:
    role, icon, words = SEVERITY[card.severity]
    sections = [{"widgets": [_row(f"{_tint(role, _e(card.severity.upper() if card.severity != 'info' else 'Info'))}"
                                  f" · {_e(words)}", icon=icon)]}]
    if card.summary:
        sections.append({"header": "What's happening", "widgets": [{"textParagraph": {"text": _e(card.summary)}}]})
    details = []
    if card.agent:
        details.append(_row(_e(card.agent), icon=DETAIL_ICONS["agent"], top="Agent"))
    if card.environment:
        details.append(_row(_e(card.environment), icon=DETAIL_ICONS["environment"], top="Environment"))
    details += [_row(_e(f.value), icon=f.icon, top=f.label) for f in card.fields]
    if details:
        sections.append({"header": "Details", "widgets": details})
    if card.recommendation:
        sections.append({"header": "Recommendation",
                         "widgets": [_row(f"<b>{_e(card.recommendation)}</b>", icon="task_alt", bottom=card.actor)]})
    return sections


def _resolved_sections(card: GoogleChatCard) -> list:
    sections = [{"widgets": [_row(f"{_tint('ok', 'Resolved')} · No action needed", icon="check_circle")]}]
    if card.summary:
        sections.append({"header": "What changed", "widgets": [{"textParagraph": {"text": _e(card.summary)}}]})
    if card.fields:
        sections.append({"header": "Details", "widgets": [_row(_e(f.value), icon=f.icon, top=f.label)
                                                          for f in card.fields]})
    return sections


def _digest_sections(card: GoogleChatCard) -> list:
    sections = []
    if card.metrics:
        sections.append({"header": "At a glance", "widgets": [
            _row(f"<b>{_e(m.value)}</b>", icon=TONE[m.tone][1], top=m.label) for m in card.metrics]})
    if card.items:
        rows = []
        for item in card.items:
            tag = f"{_tint(SEVERITY[item.severity][0], _e(item.severity))} " if item.severity else ""
            row = _row(f"{tag}{_e(item.title)}", bottom=item.detail)
            if item.url:  # OPS-001-LINK: this row's own item
                row["decoratedText"]["button"] = {"text": _e(item.url_label or "Open"),
                                                  "onClick": {"openLink": {"url": item.url}}}
            rows.append(row)
        sections.append({"header": "Top items", "widgets": rows})
    if card.summary:
        sections.append({"widgets": [{"textParagraph": {"text": _e(card.summary)}}]})
    return sections


def _announcement_sections(card: GoogleChatCard) -> list:
    role, icon, word = ANNOUNCE[card.tone]
    sections = [{"widgets": [_row(_tint(role, word), icon=icon)]}]
    if card.summary:
        sections.append({"header": "What's happening", "widgets": [{"textParagraph": {"text": _e(card.summary)}}]})
    if card.fields:
        sections.append({"header": "Details", "widgets": [_row(_e(f.value), icon=f.icon, top=f.label)
                                                          for f in card.fields]})
    if card.recommendation:
        sections.append({"header": "What you can do",
                         "widgets": [_row(f"<b>{_e(card.recommendation)}</b>", icon="task_alt")]})
    return sections


def render(card: GoogleChatCard) -> dict:
    """`{"cardsV2": [...]}` for one validated block."""
    body = {"alert": _alert_sections, "resolved": _resolved_sections, "digest": _digest_sections,
            "announcement": _announcement_sections}[card.kind](card)
    closing = _closing(card)
    if closing:
        body.append(closing)
    if not body:
        body = [{"widgets": [{"textParagraph": {"text": _e(card.title)}}]}]
    digest = hashlib.sha256(f"{card.kind}:{card.agent}:{card.title}".encode()).hexdigest()[:12]
    return {"cardsV2": [{"cardId": f"trinity-{card.kind}-{digest}",
                         "card": {"header": _header(card), "sections": body}}]}


def render_approval_notice(*, agent_name: str, space_label: str, preview: str, review_url: Optional[str],
                           expires_at: Optional[str], test: bool = False) -> dict:
    """The card a person sees when a post to an approval-gated binding waits
    for them (GCHAT-APPROVAL). Webhook cards cannot approve inline, so its one
    button opens the ask in Trinity."""
    origin = " · ".join(p for p in ((TEST_LABEL if test else None), agent_name) if p)
    sections = [
        {"widgets": [_row(f"{_tint('warn', 'Waiting for approval')} · Nothing is posted until a person approves",
                          icon="notifications")]},
        {"header": "Preview", "widgets": [{"textParagraph": {"text": _e(preview).replace(chr(10), "<br>")}}]},
        {"header": "Details", "widgets": [
            _row(_e(agent_name), icon="smart_toy", top="Asked by"),
            _row(_e(space_label), icon="group", top="Posts to"),
            *([_row(_e(expires_at), icon="schedule", top="Expires")] if expires_at else []),
        ]},
    ]
    closing = []
    if test:
        closing.append({"textParagraph": {"text": f'<font color="{palette()["muted"]}"><i>Test message from Trinity. No action needed.</i></font>'}})
    if review_url:
        closing.append({"buttonList": {"buttons": [{"text": "Review in Trinity", "onClick": {"openLink": {"url": review_url}},
                                                    "type": "FILLED", "color": _button_color(palette()["button"])}]}})
    if closing:
        sections.append({"widgets": closing})
    digest = hashlib.sha256(f"approval:{agent_name}:{space_label}:{preview}".encode()).hexdigest()[:12]
    header = {"title": _e(f"Approval needed · post to {space_label}")[:200], "subtitle": _e(origin)[:200]}
    return {"cardsV2": [{"cardId": f"trinity-approval-{digest}", "card": {"header": header, "sections": sections}}]}


def preview_text(card: GoogleChatCard, limit: Optional[int] = 900) -> str:
    """The card as plain lines, for an approval ask and its notice (`limit=None`: all of it)."""
    lines = [fallback_text(card) if card.kind != "digest" else card.title]
    if card.environment:
        lines.append(card.environment)
    if card.summary:
        lines.append(card.summary)
    lines += [f"{f.label}: {f.value}" for f in card.fields]
    lines += [f"{m.label}: {m.value}" for m in card.metrics]
    lines += [f"- {i.title}" + (f" ({i.detail})" if i.detail else "") + (f" {i.url}" if i.url else "")
              for i in card.items]
    if card.recommendation:
        lines.append(card.recommendation)
    if card.actor:
        lines.append(card.actor)
    if card.signature:
        lines.append(card.signature)
    lines += [f"[{link.label}] {link.url}" for link in card.links]
    text = "\n".join(lines)
    return text if limit is None or len(text) <= limit else text[:limit - 1] + "…"


def fallback_text(card: GoogleChatCard) -> str:
    """The notification line that rides with the card: short, never the whole card."""
    if card.kind == "digest":
        return card.title
    if card.kind == "announcement":
        return f"{ANNOUNCE[card.tone][2]}: {card.title}"
    lead = "Resolved" if card.kind == "resolved" else ("Info" if card.severity == "info" else card.severity)
    return f"{lead} {card.agent}: {card.title}" if card.agent else f"{lead}: {card.title}"
