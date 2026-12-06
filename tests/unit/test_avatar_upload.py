"""Owner-uploaded agent avatar (AVATAR-004).

`PUT /api/agents/{name}/avatar` lets an agent's owner set its face from an image
file instead of a Gemini prompt — the only way to give an agent a real logo or
a photo, and the only way at all on an install with no image-generation key.

Pinned here:
  * the upload is ALWAYS decoded and re-encoded through `optimize_avatar` — the
    avatar route is unauthenticated, so the bytes a person sent are never what
    it serves (same rule as the bundled-template path, #2693);
  * caps match the bundled path: 2 MB of file, 4096x4096 of canvas — the canvas
    is read from the header before any decode, so a small file declaring a
    gigapixel image is refused, not inflated;
  * a non-image, or a format outside PNG / JPEG / WebP, is a 400;
  * a refused upload writes nothing and leaves the previous avatar in place;
  * the stamp is KEPT (`set_avatar_identity`, is_default_avatar=0), never a
    default, so Generate Default Avatars leaves an uploaded face alone; the
    identity prompt is kept when there is one, and seeded otherwise because
    `get_avatar_identity` drops a row with an empty prompt (#4570);
  * the Gemini reference and the emotion variants describe the face being
    replaced, so they are removed with the legacy `.png`;
  * a PERSON only (`require_person`): an agent- or system-scoped key cannot
    publish an image on the agent's public avatar route — the route census
    classifies the route as `person`;
  * the avatar-store barrier applies: a name that would leave the store is the
    uniform 404 and nothing is written outside it.
"""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from PIL import Image
from starlette.datastructures import UploadFile

import routers.avatar as avatar
from utils import avatar_paths
from utils import image_optimize

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _route_census as rc  # noqa: E402

pytestmark = pytest.mark.unit


def _run(coro):
    return asyncio.run(coro)


def _image(fmt: str = "PNG", size=(64, 64), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, (200, 30, 30) if mode == "RGB" else 1).save(buf, format=fmt)
    return buf.getvalue()


def _upload(data: bytes, filename: str = "logo.png") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename)


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "avatars"
    root.mkdir()
    monkeypatch.setattr(avatar_paths, "AVATAR_DIR", root)
    return root


@pytest.fixture
def db(monkeypatch):
    fake = MagicMock()
    fake.get_avatar_identity.return_value = {"identity_prompt": "a wise owl", "updated_at": "t0"}
    fake.set_avatar_identity.return_value = True
    monkeypatch.setattr(avatar, "db", fake)
    return fake


def _is_webp(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_upload_writes_a_reencoded_webp(store, db, fmt):
    raw = _image(fmt, size=(1024, 1024))
    body = _run(avatar.upload_avatar("owl", file=_upload(raw)))
    out = (store / "owl.webp").read_bytes()
    assert _is_webp(out)
    assert out != raw  # never the uploaded bytes verbatim
    with Image.open(io.BytesIO(out)) as img:
        assert max(img.size) <= 512
    assert body["agent_name"] == "owl" and body["updated_at"]


def test_upload_is_stamped_kept_and_keeps_the_prompt(store, db):
    _run(avatar.upload_avatar("owl", file=_upload(_image())))
    db.set_avatar_identity.assert_called_once()
    name, prompt, updated_at = db.set_avatar_identity.call_args.args
    assert (name, prompt) == ("owl", "a wise owl") and updated_at
    db.set_default_avatar.assert_not_called()


def test_upload_seeds_a_prompt_when_there_is_none(store, db):
    db.get_avatar_identity.return_value = None
    _run(avatar.upload_avatar("owl", file=_upload(_image())))
    _, prompt, _ = db.set_avatar_identity.call_args.args
    assert isinstance(prompt, str) and prompt.strip()


def test_upload_removes_reference_emotions_and_legacy_png(store, db):
    for name in ("owl.png", "owl_ref.png", "owl_emotion_happy.webp", "owl_emotion_calm.png"):
        (store / name).write_bytes(b"old")
    _run(avatar.upload_avatar("owl", file=_upload(_image())))
    assert sorted(p.name for p in store.iterdir()) == ["owl.webp"]


# ---------------------------------------------------------------------------
# Refusals write nothing and keep the previous avatar
# ---------------------------------------------------------------------------


def _refused(store, db, data, filename="x.png"):
    (store / "owl.webp").write_bytes(b"previous")
    (store / "owl_ref.png").write_bytes(b"ref")
    with pytest.raises(HTTPException) as exc:
        _run(avatar.upload_avatar("owl", file=_upload(data, filename)))
    assert (store / "owl.webp").read_bytes() == b"previous"
    assert (store / "owl_ref.png").read_bytes() == b"ref"
    db.set_avatar_identity.assert_not_called()
    return exc.value


def test_oversized_file_is_413(store, db):
    data = _image() + b"\0" * (image_optimize.AVATAR_UPLOAD_MAX_BYTES + 1)
    err = _refused(store, db, data)
    assert err.status_code == 413


def test_gigapixel_canvas_is_refused_before_decode(store, db, monkeypatch):
    # A 1-bit 20000x20000 PNG compresses to a few KB but declares 400 Mpx.
    data = _image("PNG", size=(20000, 20000), mode="1")
    assert len(data) < image_optimize.AVATAR_UPLOAD_MAX_BYTES
    decoded = []
    monkeypatch.setattr(avatar, "optimize_avatar", lambda b: decoded.append(b) or b"x")
    err = _refused(store, db, data)
    assert err.status_code == 413
    assert decoded == []


@pytest.mark.parametrize("data", [b"", b"not an image at all", b"\x89PNG\r\n\x1a\n" + b"\0" * 32])
def test_non_image_is_400(store, db, data):
    err = _refused(store, db, data)
    assert err.status_code == 400


def test_gif_is_400(store, db):
    err = _refused(store, db, _image("GIF"), "x.gif")
    assert err.status_code == 400


def test_failed_reencode_leaves_previous_avatar(store, db, monkeypatch):
    def boom(_):
        raise OSError("truncated")

    monkeypatch.setattr(avatar, "optimize_avatar", boom)
    err = _refused(store, db, _image())
    assert err.status_code == 400


# ---------------------------------------------------------------------------
# The store barrier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["../avatars2/x", "a/b", "x\x00y"])
def test_name_outside_the_store_is_404(store, db, tmp_path, name):
    with pytest.raises(HTTPException) as exc:
        _run(avatar.upload_avatar(name, file=_upload(_image())))
    assert exc.value.status_code == 404
    assert not (tmp_path / "avatars2").exists()
    assert list(store.iterdir()) == []
    db.set_avatar_identity.assert_not_called()


# ---------------------------------------------------------------------------
# Who may call it
# ---------------------------------------------------------------------------


def test_route_is_owner_gated_and_person_only():
    census = rc.walk()
    route = census.routes["routers/avatar.py::upload_avatar"]
    assert route.code_class == "person"


def _http(store, db, principal):
    """The real router over HTTP: multipart parsing, the `file` part name, and
    the real `require_person` over a chosen principal. Only the owner lookup
    (a DB read) is stubbed to allow the agent."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    # Override the callables the route is actually bound to (other unit tests
    # reload `dependencies`, so a fresh import can be a different object).
    route = next(r for r in avatar.router.routes if getattr(r, "name", "") == "upload_avatar")
    calls = {}

    def walk(dependant):
        for d in dependant.dependencies:
            calls.setdefault(getattr(d.call, "__name__", repr(d.call)), set()).add(d.call)
            walk(d)

    walk(route.dependant)
    app = FastAPI()
    app.include_router(avatar.router)
    for fn in calls["get_current_user"]:
        app.dependency_overrides[fn] = lambda: principal
    for fn in calls["get_owned_agent_by_name"]:
        app.dependency_overrides[fn] = lambda agent_name: agent_name
    return TestClient(app)


def test_http_person_upload_is_stored(store, db):
    from models import User

    client = _http(store, db, User(id=1, username="alice", role="creator"))
    resp = client.put("/api/agents/owl/avatar", files={"file": ("logo.png", _image(), "image/png")})
    assert resp.status_code == 200, resp.text
    assert _is_webp((store / "owl.webp").read_bytes())


@pytest.mark.parametrize("scope_fields", [
    {"mcp_scope": "agent", "agent_name": "owl"},
    {"mcp_scope": "system"},
    {"mcp_scope": "connector", "connector_agent": "owl"},
])
def test_http_non_person_key_is_refused(store, db, scope_fields):
    """Grant-vs-use: publishing an image on the agent's public route is a
    person's act. An agent's own key — even for itself — is refused, and
    nothing is written."""
    from models import User

    client = _http(store, db, User(id=1, username="alice", role="admin", **scope_fields))
    resp = client.put("/api/agents/owl/avatar", files={"file": ("logo.png", _image(), "image/png")})
    assert resp.status_code == 403, resp.text
    assert list(store.iterdir()) == []
    db.set_avatar_identity.assert_not_called()


def test_http_missing_file_part_is_422(store, db):
    from models import User

    client = _http(store, db, User(id=1, username="alice", role="creator"))
    resp = client.put("/api/agents/owl/avatar", files={"image": ("logo.png", _image(), "image/png")})
    assert resp.status_code == 422
    assert list(store.iterdir()) == []


def test_route_is_put_on_the_avatar_path():
    from fastapi.routing import APIRoute

    routes = [r for r in avatar.router.routes if isinstance(r, APIRoute) and r.name == "upload_avatar"]
    assert len(routes) == 1
    assert routes[0].methods == {"PUT"}
    assert routes[0].path == "/api/agents/{agent_name}/avatar"
    # Owner gate: OwnedAgentByName resolves the path name (uniform 404, #186).
    # By name: other unit tests reload `dependencies`, so identity can differ.
    calls = {d.call.__name__ for d in routes[0].dependant.dependencies}
    assert {"get_owned_agent_by_name", "require_person"} <= calls
