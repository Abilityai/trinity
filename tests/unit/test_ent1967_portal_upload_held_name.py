"""A Workspace upload of a name a build or test tool loads (abilityai/trinity-enterprise#1967).

Such a name is saved in the client's inbox as `<name>.upload`. Choosing that
name needs a reading of the inbox; when the inbox cannot be listed the upload
is not written and the client is told why, with a 409 and the name it would
have been saved under, never a 502 that says the agent may be offline.

Driven through the real writer (`client_portal.service.portal_upload_document`)
and the real path policy; only the listing call and Docker are faked.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_CLIENT = "bob@example.com"


def _upload(name: str, listing):
    from client_portal import service

    async def _reading(*_args, **_kwargs):
        return listing

    running = MagicMock(status="running")
    with patch.object(service, "agent_on_roster", return_value=True), \
         patch.object(service, "_read_inbox_or_none", new=_reading), \
         patch("services.docker_service.get_agent_container", return_value=running), \
         patch("services.docker_utils.container_exec_run", new=AsyncMock(return_value=None)), \
         patch("services.docker_utils.container_put_archive", new=AsyncMock(return_value=True)) as put:
        try:
            out = asyncio.run(service.portal_upload_document("atlas", _CLIENT, name, b"data\n"))
        except service.ClientPortalError as e:
            out = e
    return service, out, put


@pytest.mark.parametrize("name", ["Makefile", "conftest.py", "package.json", "test_report.py"])
def test_a_held_name_with_an_unreadable_inbox_is_told_the_reason(name):
    service, out, put = _upload(name, None)
    assert isinstance(out, service.ClientPortalError)
    assert out.status_code == 409, (out.status_code, out.detail)
    assert f"{name}.upload" in out.detail
    assert "offline" not in out.detail
    assert put.await_count == 0


@pytest.mark.parametrize("name", ["Makefile", "conftest.py"])
def test_a_held_name_with_a_readable_inbox_is_saved_as_dot_upload(name):
    _, out, put = _upload(name, [])
    assert out["filename"] == f"{name}.upload"
    assert put.await_count == 1
