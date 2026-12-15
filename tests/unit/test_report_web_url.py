"""Report deep links in the API (`web_url`).

A report is opened in the UI at `/agents/<name>?tab=reports&report=<id>`. The
API hands that link back, absolute, under `FRONTEND_URL`, so an agent that
publishes a report (and then links it from a chat card or an email) uses the
platform's link instead of building its own. Without a usable `FRONTEND_URL`
the field is None: never a guessed host.

Router functions are invoked directly, as in test_918_report_endpoint.py.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)


def _load():
    try:
        from models import ReportCreate
        from routers import reports
        from services import report_service
    except ImportError:
        pytest.skip("backend venv required")
    return ReportCreate, reports, report_service


def _user(agent_name=None):
    return SimpleNamespace(id=1, agent_name=agent_name, username="u", mcp_scope=None)


def _row(rid="r-1", agent="a1"):
    return {
        "id": rid, "agent_name": agent, "user_id": 1, "report_type": "ops.daily_health",
        "title": "t", "payload": {"k": 1}, "display_hint": None, "schema_version": 1,
        "period_start": None, "period_end": None, "created_at": "2026-12-01T00:00:00Z",
    }


@pytest.mark.parametrize("base", ["https://trinity.example.com", "https://trinity.example.com/"])
def test_web_url_is_the_agent_reports_tab_link(monkeypatch, base):
    _, _, report_service = _load()
    monkeypatch.setenv("FRONTEND_URL", base)
    assert report_service.report_web_url("a1", "cac4ec11-9e16-4828-b1bc-4c98435b6c0c") == (
        "https://trinity.example.com/agents/a1?tab=reports&report=cac4ec11-9e16-4828-b1bc-4c98435b6c0c"
    )


def test_web_url_encodes_name_and_id(monkeypatch):
    _, _, report_service = _load()
    monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com")
    assert report_service.report_web_url("a b", "x/y&z") == (
        "https://trinity.example.com/agents/a%20b?tab=reports&report=x%2Fy%26z"
    )


@pytest.mark.parametrize("base", ["", "   ", "trinity.example.com", "ftp://trinity.example.com", "https://"])
def test_no_usable_frontend_url_means_no_link(monkeypatch, base):
    _, _, report_service = _load()
    monkeypatch.setenv("FRONTEND_URL", base)
    assert report_service.report_web_url("a1", "r-1") is None


def test_missing_name_or_id_means_no_link(monkeypatch):
    _, _, report_service = _load()
    monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com")
    assert report_service.report_web_url("", "r-1") is None
    assert report_service.report_web_url("a1", "") is None


def test_create_response_carries_web_url(monkeypatch):
    ReportCreate, reports, report_service = _load()
    monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com")

    async def _fake_create_report(**kwargs):
        return _row("r-9", kwargs["agent_name"])

    monkeypatch.setattr(reports.report_service, "create_report", _fake_create_report)
    data = ReportCreate(report_type="ops.daily_health", title="t", payload={"k": 1})
    result = asyncio.run(reports.create_report(data, name="a1", current_user=_user(agent_name="a1")))
    assert result.web_url == "https://trinity.example.com/agents/a1?tab=reports&report=r-9"


def test_read_routes_carry_web_url(monkeypatch):
    _, reports, _ = _load()
    monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com")
    monkeypatch.setattr(reports, "_report_or_404", lambda rid, user: _row(rid, "a1"))
    monkeypatch.setattr(reports.db, "get_reports_for_agent", lambda *a, **k: [_row("r-1"), _row("r-2")])
    monkeypatch.setattr(reports.db, "get_fleet_reports", lambda *a, **k: [_row("r-3", "a2")])
    monkeypatch.setattr(reports, "accessible_agent_names", lambda user: None)

    detail = asyncio.run(reports.get_report("r-7", current_user=_user()))
    assert detail.web_url.endswith("/agents/a1?tab=reports&report=r-7")

    listed = asyncio.run(reports.list_agent_reports(
        "a1", report_type=None, hours=168, search=None, limit=50, offset=0, current_user=_user()))
    assert [r.web_url.rsplit("=", 1)[1] for r in listed] == ["r-1", "r-2"]

    fleet = asyncio.run(reports.list_fleet_reports(
        report_type=None, hours=168, search=None, agent=None, limit=50, offset=0,
        agent_names=None, current_user=_user()))
    assert fleet[0].web_url == "https://trinity.example.com/agents/a2?tab=reports&report=r-3"


def test_web_url_is_none_without_frontend_url(monkeypatch):
    _, reports, _ = _load()
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.setattr(reports, "_report_or_404", lambda rid, user: _row(rid, "a1"))
    assert asyncio.run(reports.get_report("r-7", current_user=_user())).web_url is None
