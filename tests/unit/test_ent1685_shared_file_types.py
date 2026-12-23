"""The `Content-Type` that goes with a shared file (`GET` / `HEAD /api/files/{id}`).

A share link hands a file to whoever holds it. The stored type is the one
python-magic read from the file's bytes at share time; the route decides what
to call those bytes on the wire. Two halves:

* a JavaScript media type is delivered as `application/octet-stream` — the link
  is a file to save, with the same bytes and the same filename;
* every other stored type is delivered under its own (normalized) name, so the
  players and chat previews that open these links see what they saw before.

Driven through the mounted route on both verbs and on the ranged branch, since
the three build their responses separately.
"""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.unit

BODY = b"shared file body, line one\nline two\n"

# The JavaScript MIME type essences of the WHATWG MIME Sniffing standard —
# written out here, not imported, so the route is checked against the list
# rather than against itself.
JAVASCRIPT_TYPES = [
    "application/ecmascript",
    "application/javascript",
    "application/x-ecmascript",
    "application/x-javascript",
    "text/ecmascript",
    "text/javascript",
    "text/javascript1.0",
    "text/javascript1.1",
    "text/javascript1.2",
    "text/javascript1.3",
    "text/javascript1.4",
    "text/javascript1.5",
    "text/jscript",
    "text/livescript",
    "text/x-ecmascript",
    "text/x-javascript",
]

# The same type as a stored value can spell it: magic appends parameters, and
# nothing about a stored string promises a case.
SPELLINGS = [
    "Application/JavaScript",
    "TEXT/JAVASCRIPT",
    "text/javascript; charset=utf-8",
    "application/javascript;charset=us-ascii",
    "  application/x-javascript  ",
    "text/ecmascript ; charset=binary",
]


@pytest.fixture()
def share(tmp_path, monkeypatch):
    """Mount `/api/files` over one share on disk whose stored type is the argument."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import files as files_mod

    storage = tmp_path / "agent-files"
    storage.mkdir()
    (storage / "stored.bin").write_bytes(BODY)
    monkeypatch.setattr(files_mod, "STORAGE_ROOT", str(storage))

    row = {
        "id": "f1",
        "agent_name": "atlas",
        "filename": "module.js",
        "stored_filename": "stored.bin",
        "size_bytes": os.path.getsize(storage / "stored.bin"),
        "mime_type": None,
        "download_token": "tok",
        "created_at": "2026-09-01T00:00:00Z",
        "expires_at": "2099-01-01T00:00:00Z",
        "revoked_at": None,
    }

    class _DB:
        def get_agent_shared_file(self, file_id):
            return dict(row) if file_id == "f1" else None

        def mark_shared_file_downloaded(self, file_id):
            pass

    async def _log(**kw):
        return "evt"

    monkeypatch.setattr(files_mod, "db", _DB())
    monkeypatch.setattr(files_mod.platform_audit_service, "log", _log)
    # The IP limiter reaches Redis; the limit is not what is under test here.
    monkeypatch.setattr(files_mod, "_check_file_download_rate_limit", lambda ip: None)

    app = FastAPI()
    app.include_router(files_mod.router)
    client = TestClient(app)

    def _share(mime, filename="module.js"):
        row["mime_type"] = mime
        row["filename"] = filename
        return client

    return _share


def _essence(response) -> str:
    """The served type without parameters (Starlette adds a charset to `text/*`)."""
    return response.headers["content-type"].split(";", 1)[0].strip().lower()


# --------------------------------------------------------------------------- #
# JavaScript types — delivered as a generic download
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("stored", JAVASCRIPT_TYPES + SPELLINGS)
def test_a_javascript_type_is_served_as_octet_stream(share, stored):
    r = share(stored).get("/api/files/f1?sig=tok")
    assert r.status_code == 200
    assert _essence(r) == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("stored", JAVASCRIPT_TYPES + SPELLINGS)
def test_head_names_the_same_type_as_get(share, stored):
    r = share(stored).head("/api/files/f1?sig=tok")
    assert r.status_code == 200
    assert _essence(r) == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("stored", ["application/javascript", "text/javascript"])
def test_a_ranged_read_names_the_same_type(share, stored):
    r = share(stored).get("/api/files/f1?sig=tok", headers={"Range": "bytes=0-11"})
    assert r.status_code == 206
    assert _essence(r) == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content == BODY[:12]


def test_the_file_itself_is_delivered_unchanged(share):
    """Only the label changes: same bytes, same length, same filename."""
    r = share("application/javascript", filename="module.js").get("/api/files/f1?sig=tok")
    assert r.content == BODY
    assert r.headers["content-length"] == str(len(BODY))
    assert 'filename="module.js"' in r.headers["content-disposition"]


@pytest.mark.parametrize("query", ["&download=1", "&download=0", "&preview=1"])
def test_no_query_parameter_changes_the_served_type(share, query):
    r = share("application/javascript").get("/api/files/f1?sig=tok" + query)
    assert r.status_code == 200
    assert _essence(r) == "application/octet-stream"


# --------------------------------------------------------------------------- #
# Everything else — delivered under its own name, as before
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("stored,served,disposition", [
    ("audio/x-wav", "audio/wav", "inline;"),              # ent#461 alias, still inline
    ("audio/x-wav; charset=binary", "audio/wav", "inline;"),
    ("image/png", "image/png", "inline;"),
    ("application/pdf", "application/pdf", "inline;"),
    ("video/mp4", "video/mp4", "inline;"),
    ("text/plain", "text/plain", "attachment;"),
    ("text/csv", "text/csv", "attachment;"),
    ("application/json", "application/json", "attachment;"),
    ("application/zip", "application/zip", "attachment;"),
    ("application/octet-stream", "application/octet-stream", "attachment;"),
    (None, "application/octet-stream", "attachment;"),
])
def test_other_types_keep_their_type_and_disposition(share, stored, served, disposition):
    client = share(stored, filename="shared.bin")
    for r in (client.get("/api/files/f1?sig=tok"), client.head("/api/files/f1?sig=tok")):
        assert r.status_code == 200
        assert _essence(r) == served
        assert r.headers["content-disposition"].startswith(disposition)
        assert r.headers["x-content-type-options"] == "nosniff"
