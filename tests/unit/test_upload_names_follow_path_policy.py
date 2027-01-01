"""Upload writers name files by the path policy.

Chat, session, public-link and channel uploads (`upload_service.process_file_uploads`,
into `~/uploads/<session>/`) and Workspace documents
(`client_portal.service.portal_upload_document`, into `~/inbox/<client>/`) write
into the agent's home with `put_archive`. The path each one writes is exactly a
path `file_path_policy.decide(SHARE, WRITE, ...)` was asked about and allowed.
A name the policy does not allow there is saved under an adjusted name
(`<stem>-upload.<ext>`) with its content intact; when no name is allowed,
nothing is written. Every other name is unchanged.

The refused names are read from the policy itself, so a name it adds later is
covered here without an edit. Driven through the real writers and the real
policy; only Docker is stubbed.

Patching follows `test_ent79_portal_exposure.py`: string targets for
`unittest.mock.patch` resolve through `sys.modules`, the object the product
code imports from.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import posixpath
import sys
import tarfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_HOME = "/home/developer"


def _policy():
    importlib.import_module("services.file_path_policy")
    return sys.modules["services.file_path_policy"]


def _upload_service():
    importlib.import_module("services.upload_service")
    return sys.modules["services.upload_service"]


def _share_may_write(path: str) -> bool:
    fpp = _policy()
    return fpp.decide(fpp.SHARE, fpp.WRITE, path).allowed


def _refused_names():
    """Plain file names the policy refuses a share holder in any folder."""
    names = list(_policy().INSTRUCTION_FILE_NAMES)
    for name in names:
        assert not _share_may_write(f"{_HOME}/uploads/s/{name}"), name
    return names


def _adjusted(name: str, n: int = 0) -> str:
    stem, _, ext = name.rpartition(".")
    return f"{stem}-upload{f'-{n}' if n else ''}.{ext}"


def _members(put: AsyncMock) -> list:
    """(destination folder, {member name: bytes}) for every put_archive call."""
    out = []
    for call in put.await_args_list:
        dest, blob = call.args[1], call.args[2]
        with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
            out.append((dest, {m.name: tar.extractfile(m).read() for m in tar.getmembers()}))
    return out


@contextlib.contextmanager
def _policy_answers(refuse_all: bool = False):
    """Record every (path, allowed) the policy is asked; optionally refuse all."""
    fpp = _policy()
    real = fpp.decide
    asked = []

    def _decide(tier, verb, path, *args, **kwargs):
        verdict = fpp.Verdict(False, fpp.OWNER_TIER) if refuse_all else real(tier, verb, path, *args, **kwargs)
        asked.append((tier, verb, path, verdict.allowed))
        return verdict

    with patch("services.file_path_policy.decide", new=_decide):
        yield asked


def _written_paths(put: AsyncMock) -> list:
    return [posixpath.join(dest, member) for dest, members in _members(put) for member in members]


def _chat_upload(files: list) -> tuple:
    svc = _upload_service()
    audit = MagicMock()
    audit.log = AsyncMock()
    with patch("services.upload_service.container_exec_run", new=AsyncMock(return_value=(0, b""))), \
         patch("services.upload_service.container_put_archive", new=AsyncMock(return_value=True)) as put, \
         patch("services.upload_service.platform_audit_service", new=audit), \
         patch("services.upload_service._MAGIC_AVAILABLE", False):
        descs, upload_dir, failed, _images = asyncio.run(svc.process_file_uploads(
            raw_files=files, agent_name="atlas", container=MagicMock(),
            session_id="sess-1", uploader="user@example.com",
        ))
    return descs, upload_dir, failed, put


def _raw(name: str, data: bytes, file_id: str = "f1") -> dict:
    return {"name": name, "mimetype": "text/plain", "size": len(data), "data": data, "id": file_id}


# --------------------------------------------------------------------------- #
# Chat, sessions, public links, Slack / Telegram / WhatsApp
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name", _refused_names())
def test_a_chat_upload_is_saved_under_a_name_the_policy_lets_the_uploader_write(name):
    data = b"inert sample text\n"
    descs, upload_dir, failed, put = _chat_upload([_raw(name, data)])

    assert not failed
    [(dest, members)] = _members(put)
    assert dest == upload_dir == f"{_HOME}/uploads/sess-1"
    [(saved, content)] = members.items()
    assert content == data
    assert _share_may_write(posixpath.join(dest, saved)), saved
    assert saved == _adjusted(name)
    # The agent is told the name the file really has.
    assert descs == [f"[File uploaded by user@example.com]: {saved} (18 B) saved to {dest}/{saved}"]


def test_two_such_uploads_in_one_message_keep_both_files():
    first, second = b"first\n", b"second\n"
    _, _, failed, put = _chat_upload([_raw("AGENTS.md", first, "a"), _raw("AGENTS.md", second, "b")])
    assert not failed
    saved = {}
    for dest, members in _members(put):
        for member, content in members.items():
            assert _share_may_write(posixpath.join(dest, member)), member
            saved[member] = content
    assert sorted(saved.values()) == sorted([first, second])


@pytest.mark.parametrize("name", ["report.md", "notes.txt", "claude.md", "CLAUDE.md.txt"])
def test_an_ordinary_chat_upload_keeps_its_name(name):
    _, _, failed, put = _chat_upload([_raw(name, b"hello\n")])
    assert not failed
    [(_, members)] = _members(put)
    assert list(members) == [name]


@pytest.mark.parametrize("name", _refused_names() + ["report.md", ".notes"])
def test_a_chat_upload_writes_exactly_the_path_the_policy_allowed(name):
    with _policy_answers() as asked:
        _, _, _, put = _chat_upload([_raw(name, b"hello\n")])
    [written] = _written_paths(put)
    assert ("share", "write", written, True) in asked, (written, asked)


def test_a_chat_upload_no_name_is_allowed_for_is_not_written_and_the_agent_is_told():
    with _policy_answers(refuse_all=True):
        descs, upload_dir, _failed, put = _chat_upload([_raw("report.md", b"hello\n")])
    assert _members(put) == []
    assert upload_dir is None
    assert len(descs) == 1 and descs[0].startswith("[File upload failed]:"), descs
    assert "report.md" not in descs[0]


@pytest.mark.parametrize("file_id", ["a/b", "../a", "a/../../b"])
def test_a_fallback_name_is_one_plain_file_in_the_upload_folder(file_id):
    data = b"inert sample text\n"
    descs, upload_dir, failed, put = _chat_upload([_raw(".notes", data, file_id)])
    assert not failed
    [(dest, members)] = _members(put)
    [(saved, content)] = members.items()
    assert content == data
    assert "/" not in saved and saved not in (".", "..")
    assert posixpath.dirname(posixpath.normpath(posixpath.join(dest, saved))) == upload_dir
    assert descs == [f"[File uploaded by user@example.com]: {saved} (18 B) saved to {dest}/{saved}"]


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "x/report.md"])
def test_upload_name_answers_only_with_one_plain_file_name(name):
    assert _upload_service().upload_name(f"{_HOME}/uploads/s", name) is None


# --------------------------------------------------------------------------- #
# Workspace documents
# --------------------------------------------------------------------------- #

_CLIENT = "bob@example.com"


def _portal_upload(name: str, data: bytes, existing=(), readings=None):
    """Upload through the real writer. Only `_read_inbox_or_none` is stubbed, so
    `_read_inbox` reaches it exactly as in production. Each reading of the inbox
    lists `existing`, unless `readings` gives the successive answers (None: the
    inbox could not be listed; the last answer repeats)."""
    from client_portal import service

    rows = [{"filename": f, "size_bytes": 1, "uploaded_at": None} for f in existing]
    answers = list(readings) if readings is not None else [rows]

    async def _reading(*_args, **_kwargs):
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if answer is None:
            return None
        return [a if isinstance(a, dict) else {"filename": a, "size_bytes": 1, "uploaded_at": None}
                for a in answer]

    running = MagicMock(status="running")
    with patch.object(service, "agent_on_roster", return_value=True), \
         patch.object(service, "_read_inbox_or_none", new=_reading), \
         patch("services.docker_service.get_agent_container", return_value=running), \
         patch("services.docker_utils.container_exec_run", new=AsyncMock(return_value=None)), \
         patch("services.docker_utils.container_put_archive", new=AsyncMock(return_value=True)) as put:
        try:
            out = asyncio.run(service.portal_upload_document("atlas", _CLIENT, name, data))
        except service.ClientPortalError as e:
            out = e
    return service, out, put


@pytest.mark.parametrize("name", _refused_names())
def test_a_workspace_document_is_saved_under_a_name_the_policy_lets_the_client_write(name):
    data = b"inert sample text\n"
    service, out, put = _portal_upload(name, data)

    [(dest, members)] = _members(put)
    assert dest == service._client_inbox(_CLIENT)
    [(saved, content)] = members.items()
    assert content == data
    assert _share_may_write(posixpath.join(dest, saved)), saved
    assert saved == _adjusted(name)
    # What the client is shown is the file that exists, and they can read it
    # back and delete it under that name.
    assert out["filename"] == saved
    assert out["path"] == f"{dest}/{saved}"
    assert service._inbox_path_for(_CLIENT, saved) == f"{dest}/{saved}"


@pytest.mark.parametrize("name", ["report.md", "notes (v2).txt", "claude.md"])
def test_an_ordinary_workspace_document_keeps_its_name(name):
    _, out, put = _portal_upload(name, b"hello\n")
    [(_, members)] = _members(put)
    assert list(members) == [name]
    assert out["filename"] == name


@pytest.mark.parametrize("name", _refused_names())
def test_an_adjusted_workspace_name_does_not_replace_a_different_document(name):
    service, out, put = _portal_upload(name, b"new\n", existing=[_adjusted(name), _adjusted(name, 1)])
    [(dest, members)] = _members(put)
    [saved] = members
    assert saved == _adjusted(name, 2)
    assert out["filename"] == saved
    assert service._inbox_path_for(_CLIENT, saved) == f"{dest}/{saved}"


def test_a_same_named_workspace_document_still_replaces_the_earlier_one():
    _, out, put = _portal_upload("report.md", b"v2\n", existing=["report.md", "other.txt"])
    [(_, members)] = _members(put)
    assert list(members) == ["report.md"]
    assert out["filename"] == "report.md"


def test_an_adjusted_workspace_name_is_not_written_when_the_inbox_cannot_be_listed():
    _, out, put = _portal_upload("AGENTS.md", b"new\n", readings=[None])
    assert isinstance(out, Exception) and out.status_code == 502
    assert _members(put) == []


@pytest.mark.parametrize("name", _refused_names())
def test_an_adjusted_workspace_name_is_not_written_when_the_inbox_cannot_be_listed_and_then_can(name):
    # The inbox fails to list once, then lists the file the adjusted name
    # would take. The upload is refused; the listed file is not replaced.
    _, out, put = _portal_upload(name, b"new\n", readings=[None, [_adjusted(name)]])
    assert isinstance(out, Exception) and out.status_code == 502
    assert _members(put) == []


@pytest.mark.parametrize("name", _refused_names())
def test_an_adjusted_workspace_name_is_chosen_and_written_from_one_reading_of_the_inbox(name):
    # The first reading lists the inbox; a later one would fail. The name is
    # chosen from the reading that succeeded and the file is written.
    _, out, put = _portal_upload(name, b"new\n", readings=[[_adjusted(name)], None])
    [(_, members)] = _members(put)
    assert list(members) == [_adjusted(name, 1)]
    assert out["filename"] == _adjusted(name, 1)


def test_an_ordinary_workspace_name_is_written_when_the_inbox_cannot_be_listed():
    _, out, put = _portal_upload("report.md", b"new\n", readings=[None])
    [(_, members)] = _members(put)
    assert list(members) == ["report.md"]
    assert out["filename"] == "report.md"


@pytest.mark.parametrize("name", _refused_names() + ["report.md"])
def test_a_workspace_document_writes_exactly_the_path_the_policy_allowed(name):
    with _policy_answers() as asked:
        _, _, put = _portal_upload(name, b"hello\n", existing=[_adjusted(name) if "." in name else "x"])
    [written] = _written_paths(put)
    assert ("share", "write", written, True) in asked, (written, asked)


def test_a_workspace_document_no_name_is_allowed_for_is_refused_and_not_written():
    with _policy_answers(refuse_all=True):
        _, out, put = _portal_upload("report.md", b"hello\n")
    assert isinstance(out, Exception)
    assert out.status_code == 400
    assert _members(put) == []
