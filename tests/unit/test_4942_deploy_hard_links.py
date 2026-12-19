"""#4942: `trinity deploy` packaged hard links as hard-link members.

The backend refuses every hard-link member before extraction (#4939), so an
agent directory with two names for one file could not deploy from the CLI.
`_create_archive` now writes the second name as a regular file with the same
content; symlinks are unchanged.
"""

import io
import os
import sys
import tarfile
from pathlib import Path

import pytest

pytest.importorskip("click")
pytest.importorskip("yaml")
pytest.importorskip("httpx")

CLI = Path(__file__).resolve().parents[2] / "src" / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from trinity_cli.commands.deploy import _create_archive  # noqa: E402

pytestmark = pytest.mark.unit


def _members(data: bytes) -> dict:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return {
            m.name: (m, tar.extractfile(m).read() if m.isfile() else None)
            for m in tar.getmembers()
        }


def test_hard_link_is_archived_as_regular_file(tmp_path):
    (tmp_path / "template.yaml").write_text("name: a\n")
    (tmp_path / "a.txt").write_text("same content\n")
    os.link(tmp_path / "a.txt", tmp_path / "b.txt")
    os.symlink("a.txt", tmp_path / "c.txt")

    members = _members(_create_archive(tmp_path))

    assert not any(m.islnk() for m, _ in members.values())
    for name in ("a.txt", "b.txt"):
        member, content = members[name]
        assert member.isreg()
        assert content == b"same content\n"
    link, _ = members["c.txt"]
    assert link.issym() and link.linkname == "a.txt"


def test_hard_linked_directory_passes_the_server_checks(tmp_path):
    from services.agent_service import deploy as server

    src = tmp_path / "agent"
    src.mkdir()
    (src / "template.yaml").write_text("name: a\n")
    (src / "a.txt").write_text("same content\n")
    os.link(src / "a.txt", src / "b.txt")

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(_create_archive(src)), mode="r:gz") as tar:
        server._safe_extract_tar(tar, dest, max_files=100)

    entries = server._load_manifest(dest)
    assert {e.path for e in entries} >= {"a.txt", "b.txt"}
    assert not server._verify_manifest(dest, entries, check_extras=True).any()
