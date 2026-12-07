"""A template's bundled avatar is read from inside that template, wherever the
file name leads (trinity-enterprise#1363)."""
import io
import os
from types import SimpleNamespace

import pytest
from PIL import Image

from services.agent_service import crud
from utils import avatar_paths

pytestmark = pytest.mark.unit


def _png(colour) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), colour).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    curated, store, avatars = tmp_path / "curated", tmp_path / "store", tmp_path / "avatars"
    for d in (curated, store, avatars):
        d.mkdir()
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (curated.resolve(), store.resolve()))
    monkeypatch.setattr(avatar_paths, "AVATAR_DIR", avatars)
    template = store / "mine"
    template.mkdir()
    (template / "template.yaml").write_text("name: mine\n")
    other = store / "other"
    other.mkdir()
    (other / "avatar.png").write_bytes(_png("red"))
    config = SimpleNamespace(name="agent-one", template="local:mine")
    return SimpleNamespace(template=template, other=other, avatars=avatars, config=config)


def _installed(env) -> list:
    return sorted(p.name for p in env.avatars.iterdir())


def test_a_bundled_avatar_is_installed(env):
    (env.template / "avatar.png").write_bytes(_png("blue"))
    assert crud._install_bundled_avatar(env.config) is True
    assert _installed(env) == ["agent-one.webp"]


def test_a_link_to_a_file_in_the_same_template_still_works(env):
    (env.template / "art").mkdir()
    (env.template / "art" / "face.png").write_bytes(_png("blue"))
    os.symlink("art/face.png", env.template / "avatar.png")
    assert crud._install_bundled_avatar(env.config) is True
    assert _installed(env) == ["agent-one.webp"]


@pytest.mark.parametrize("target", ["../other/avatar.png", "ABSOLUTE"])
def test_a_link_out_of_the_template_is_not_read(env, target):
    if target == "ABSOLUTE":
        target = str(env.other / "avatar.png")
    os.symlink(target, env.template / "avatar.png")
    assert crud._install_bundled_avatar(env.config) is False
    assert _installed(env) == []


def test_a_linked_name_does_not_hide_the_honest_one(env):
    """`avatar.webp` is tried first; a link there is skipped, not fatal."""
    os.symlink("../other/avatar.png", env.template / "avatar.webp")
    (env.template / "avatar.png").write_bytes(_png("blue"))
    assert crud._install_bundled_avatar(env.config) is True
    assert _installed(env) == ["agent-one.webp"]
