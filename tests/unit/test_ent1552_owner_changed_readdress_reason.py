"""trinity-enterprise#1552 (A6): ``owner_changed`` is a platform re-address
reason, added beside the existing three without changing what they do.

An edition module that names who a pending row of its own family reaches
(a workflow's stop owner) re-addresses that row through ``readdress_item``
when the person or role it names changes. Before this the closed list refused
the call with ``ValueError``.
"""
from __future__ import annotations

import pytest


def test_owner_changed_is_accepted_by_readdress_item(monkeypatch):
    from services import ask_service
    monkeypatch.setattr(ask_service.db, "read_operator_queue_address", lambda ask_id: None)
    # A row that is gone is "nothing changed" — the reason is accepted, not refused.
    assert ask_service.readdress_item("gone", ["p@example.com"], "p@example.com",
                                      reason=ask_service.OWNER_CHANGED) is False


def test_the_existing_reasons_are_unchanged_and_an_unknown_one_is_still_refused(monkeypatch):
    from services import ask_service
    assert ask_service.OWNER_CHANGED == "owner_changed"
    assert ask_service.PLATFORM_READDRESS_REASONS[:3] == (
        "assignment_changed", "project_steward_changed", "admin_readdressed")
    monkeypatch.setattr(ask_service.db, "read_operator_queue_address", lambda ask_id: None)
    with pytest.raises(ValueError):
        ask_service.readdress_item("gone", [], None, reason="owner_moved")
