"""A dashboard `link` widget's `url` is a web address, a path in the app, or a
`mailto:`/`tel:` address.

The agent server's `validate_widget` is where `dashboard.yaml` is checked on
its way to the Dashboard tab: a widget it refuses is stripped and named in the
tab's warning banner, and the rest of the dashboard still renders. The panel
applies the same rule when it renders (`src/frontend/src/utils/webLink.js::
linkHref`), because cached dashboards and agents on older base images never
passed through this check. The frontend rule is the specification; this
validator mirrors it, and both read `tests/fixtures/link_addresses.json`:
the cases, and a generated corpus whose accepted members both sides must agree
on (count and SHA-256 of the accepted strings, in order).

The module is the REAL one from `docker/base-image/` (Invariant #5: the agent
image cannot import the backend, so the rule is tested where it runs).
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_TABLE = json.loads(
    (_ROOT / "tests" / "fixtures" / "link_addresses.json").read_text(encoding="utf-8")
)


def _dashboard_module() -> Any:
    base = str(_ROOT / "docker" / "base-image")
    if base not in sys.path:
        sys.path.insert(0, base)
    try:
        return importlib.import_module("agent_server.routers.dashboard")
    except Exception as e:  # noqa: BLE001 — the agent image has its own deps
        pytest.skip(f"agent server module not importable here: {e}")


def _link(url: object) -> dict[str, object]:
    return {"type": "link", "label": "Open", "url": url}


_ACCEPTED = [c["value"] for c in _TABLE["cases"] if c["lands"] is not None]
_REFUSED = [c["value"] for c in _TABLE["cases"] if c["lands"] is None]


@pytest.mark.parametrize("url", _ACCEPTED)
def test_an_address_the_panel_links_is_a_valid_link(url: str) -> None:
    assert _dashboard_module().validate_widget(_link(url), 0) is None


@pytest.mark.parametrize("url", _REFUSED)
def test_an_address_the_panel_does_not_link_makes_the_link_invalid(url: str) -> None:
    error = _dashboard_module().validate_widget(_link(url), 3)
    assert error is not None
    assert "Widget 3 (link)" in error
    assert "url" in error


@pytest.mark.parametrize(
    "url", [None, 42, True, ["https://example.com"], {"href": "/"}]
)
def test_a_url_that_is_not_text_makes_the_link_invalid(url: object) -> None:
    assert _dashboard_module().validate_widget(_link(url), 0) is not None


def test_addresses_are_taken_up_to_2048_characters() -> None:
    validate = _dashboard_module().validate_widget
    assert validate(_link("/" + "a" * 2047), 0) is None
    assert validate(_link("/" + "a" * 2048), 0) is not None


def test_a_link_without_url_still_names_the_missing_field() -> None:
    error = _dashboard_module().validate_widget({"type": "link", "label": "Open"}, 0)
    assert error == "Widget 0 (link): missing required 'url' field"


def test_only_the_link_is_stripped_and_the_tab_says_so() -> None:
    module = _dashboard_module()
    widgets: list[dict[str, object]] = [
        _link("data:text/plain,hello"),
        _link("https://example.com/runbook"),
        {"type": "text", "content": "hello"},
    ]
    section: dict[str, Any] = {"title": "Links", "widgets": widgets}
    config: dict[str, Any] = {"title": "Ops", "sections": [section]}
    before = copy.deepcopy(widgets[1:])
    warnings = module.validate_dashboard(config)
    assert config["sections"][0]["widgets"] == before
    assert len(warnings) == 1
    assert warnings[0].startswith("Section 0, Widget 0 (link)")
    assert warnings[0].endswith("(widget stripped)")


def _corpus(spec: dict[str, Any]) -> list[str]:
    """Built exactly as `webLink.spec.js::corpus` builds it."""
    state = spec["seed"]
    prefixes = spec["prefixes"]
    tokens = spec["tokens"]
    out = []
    for _ in range(spec["count"]):
        state = (state * 48271) % 2147483647
        n = 1 + state % spec["max_tokens"]
        state = (state * 48271) % 2147483647
        parts = [prefixes[state % len(prefixes)]]
        for _ in range(n):
            state = (state * 48271) % 2147483647
            parts.append(tokens[state % len(tokens)])
        out.append("".join(parts))
    return out


def test_the_validator_accepts_exactly_the_set_the_panel_accepts() -> None:
    validate = _dashboard_module().validate_widget
    accepted = [s for s in _corpus(_TABLE["corpus"]) if validate(_link(s), 0) is None]
    digest = hashlib.sha256("\n".join(accepted).encode("utf-8")).hexdigest()
    assert {"count": len(accepted), "sha256": digest} == {
        "count": _TABLE["corpus"]["accepted_count"],
        "sha256": _TABLE["corpus"]["accepted_sha256"],
    }
