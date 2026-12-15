"""Preview answers for any file name the workspace can hold (#5148).

A response header is encoded as Latin-1, so a raw file name in
Content-Disposition failed the preview with a 500 for Cyrillic or CJK names.
Drives the SHIPPED router, loaded by path (it must stay
standalone-importable, #1795).
"""
import importlib.util
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ROUTER = _REPO_ROOT / "docker/base-image/agent_server/routers/files.py"


@pytest.fixture
def home(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("_test5148_agent_files", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    base = (tmp_path / "home").resolve()
    base.mkdir()
    monkeypatch.setattr(mod, "_HOME", base)
    app = FastAPI()
    app.include_router(mod.router)
    return base, TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "name, ascii_name",
    [
        ("plain ascii.txt", "plain ascii.txt"),
        ("naïve.txt", "na?ve.txt"),
        ("звіт.txt", "????.txt"),
        ("报告.txt", "??.txt"),
        ("звіт é 日本 report.txt", "???? ? ?? report.txt"),
        ('say "hi".txt', "say hi.txt"),
        ("back\\slash.txt", "backslash.txt"),
        ("line\r\nbreak.txt", "line??break.txt"),
        ("100% done.txt", "100% done.txt"),
    ],
)
def test_preview_answers_for_any_file_name(home, name, ascii_name):
    base, client = home
    (base / name).write_bytes(b"content\n")

    r = client.get("/api/files/preview", params={"path": name})

    assert r.status_code == 200
    assert r.content == b"content\n"
    quoted, _, encoded = r.headers["content-disposition"].partition("; filename*=UTF-8''")
    assert quoted == f'inline; filename="{ascii_name}"'
    assert unquote(encoded, errors="strict") == name
