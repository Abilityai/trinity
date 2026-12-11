"""BRANDING-001 — instance branding: name, logos, favicon, accent colour.

Pinned here, in the order they can break:

1. the accent scale — derived step-for-step at the stock palette's luminance,
   so every contrast ratio the design system checks is unchanged; and the
   anchor colour's ink, chosen so text on it meets WCAG AA (4.5:1);
2. the text/URL/colour validators;
3. the asset gate — raster bytes must decode as an allowed type, SVG must pass
   an allowlist (refused, never rewritten);
4. the resolver ladder — admin setting, else the declarative branding
   directory, else stock — and that nothing in the read path raises;
5. the public reads (unauthenticated) and the asset response headers;
6. the admin writes — admin-only, agent keys refused, audited, generic
   catch-all refuses the keys;
7. registration, packaging and the email product name.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]

STOCK_INDIGO = {
    "50": "#eef2ff", "100": "#e0e7ff", "200": "#c7d2fe", "300": "#a5b4fc",
    "400": "#818cf8", "500": "#6366f1", "600": "#4f46e5", "700": "#4338ca",
    "800": "#3730a3", "900": "#312e81", "950": "#1e1b4b",
}
WHITE = (255, 255, 255)
GRAY_900 = (17, 24, 39)
GRAY_800 = (31, 41, 55)

SIMPLE_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="#123456"/></svg>'
EVIL_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'


def _svc():
    from services import branding_service
    return branding_service


def _color():
    from utils import brand_color
    return brand_color


def _assets():
    from utils import brand_assets
    return brand_assets


def _img(w=4, h=4, fmt="PNG", mode="RGBA"):
    from PIL import Image
    buf = io.BytesIO()
    Image.new(mode, (w, h), (10, 20, 30, 255)[: len(mode)]).save(buf, format=fmt)
    return buf.getvalue()


def _hex(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


@pytest.fixture
def store(monkeypatch, tmp_path):
    """In-memory settings, a temp upload directory, no branding directory."""
    svc = _svc()
    settings: dict = {}
    fake = SimpleNamespace(
        get_setting_value=lambda k, default=None: settings.get(k, default),
        set_setting=lambda k, v: settings.__setitem__(k, v),
        delete_setting=lambda k: settings.pop(k, None) is not None,
    )
    monkeypatch.setattr(svc, "db", fake)
    monkeypatch.setattr(svc, "BRANDING_ASSET_DIR", tmp_path / "uploaded")
    monkeypatch.delenv(svc.BRANDING_DIR_ENV, raising=False)
    fake.settings = settings
    fake.tmp = tmp_path
    return fake


# --------------------------------------------------------------------------- #
# 1. The accent scale
# --------------------------------------------------------------------------- #

class TestAccentScale:
    @pytest.mark.parametrize("pick", ["#e4002b", "#00a3e0", "#ffd100", "#1b5e20", "#808080", "#000000", "#ffffff"])
    def test_every_step_keeps_the_stock_contrast(self, pick):
        """WCAG contrast depends only on luminance: matching luminance per step
        keeps every text/ground pairing at its stock ratio (± rounding)."""
        c = _color()
        scale = c.derive_scale(pick)
        assert list(scale) == list(STOCK_INDIGO)
        for step, stock_hex in STOCK_INDIGO.items():
            got = tuple(int(x) for x in scale[step].split())
            stock = _hex(stock_hex)
            for ground in (WHITE, GRAY_900, GRAY_800):
                assert abs(c.contrast(got, ground) - c.contrast(stock, ground)) < 0.15, (pick, step)

    def test_the_design_system_pairings_still_pass_aa(self):
        c = _color()
        rgb = {k: tuple(int(x) for x in v.split()) for k, v in c.derive_scale("#e4002b").items()}
        assert c.contrast(WHITE, rgb["600"]) >= 4.5     # white ink on a light-theme primary button
        assert c.contrast(rgb["700"], WHITE) >= 4.5     # link text on white
        assert c.contrast(rgb["400"], GRAY_900) >= 4.5  # link text on the dark ground

    def test_the_hue_follows_the_pick(self):
        r, g, b = (int(x) for x in _color().derive_scale("#e4002b")["600"].split())
        assert r > g and r > b

    def test_the_closest_step_is_reported(self):
        c = _color()
        assert c.closest_step("#4f46e5") == "600"
        assert c.closest_step("#eef2ff") == "50"

    @pytest.mark.parametrize("bad", ["red", "#fff", "#12345g", "123456", "#1234567", "", None, 5])
    def test_only_six_digit_hex_is_accepted(self, bad):
        with pytest.raises(ValueError):
            _svc().validate_accent_color(bad)

    def test_hex_is_normalised_to_lowercase(self):
        assert _svc().validate_accent_color(" #E4002B ") == "#e4002b"


# --------------------------------------------------------------------------- #
# 1b. The anchor colour (headers, navbar, sign-in background)
# --------------------------------------------------------------------------- #

def _ch(s):
    return tuple(int(x) for x in s.split())


# A sweep across the cube (every 0x33 step) plus the colours that sit closest to
# the white/black crossover, where a fixed ink choice fails AA.
SWEEP = [f"#{r:02x}{g:02x}{b:02x}" for r in range(0, 256, 0x33) for g in range(0, 256, 0x33) for b in range(0, 256, 0x33)]
EDGE = ["#002449", "#009ddb", "#004677", "#777777", "#767676", "#808080", "#ff0000", "#00ff00",
        "#0000ff", "#ffd100", "#e4002b", "#ffffff", "#000000", "#7f7f7f", "#5a8a8a"]


class TestAnchorTokens:
    @pytest.mark.parametrize("pick", EDGE + SWEEP)
    def test_text_on_the_anchor_meets_aa(self, pick):
        c = _color()
        t = c.anchor_tokens(pick)
        bg = _ch(t["bg"])
        assert bg == _hex(pick)
        assert c.contrast(_ch(t["ink"]), bg) >= 4.5, pick
        assert c.contrast(_ch(t["ink_muted"]), bg) >= 4.5, pick

    def test_navy_gets_white_ink_and_a_softer_secondary_ink(self):
        c = _color()
        t = c.anchor_tokens("#002449")
        assert _ch(t["ink"]) == WHITE
        muted = _ch(t["ink_muted"])
        assert muted != WHITE
        assert c.contrast(muted, _hex("#002449")) < c.contrast(WHITE, _hex("#002449"))
        assert t["contrast"] == pytest.approx(c.contrast(WHITE, _hex("#002449")), abs=0.01)

    @pytest.mark.parametrize("light", ["#ffd100", "#ffffff", "#a5f3fc"])
    def test_a_light_anchor_gets_dark_ink(self, light):
        c = _color()
        t = c.anchor_tokens(light)
        assert c.relative_luminance(_ch(t["ink"])) < c.relative_luminance(_hex(light))
        assert t["ink_is_light"] is False

    def test_the_stock_dark_ink_is_preferred_to_pure_black(self):
        assert _ch(_color().anchor_tokens("#ffd100")["ink"]) == GRAY_900

    @pytest.mark.parametrize("bad", ["navy", "#fff", "#12345g", "002449", "#0024499", "", None, 5])
    def test_only_six_digit_hex_is_accepted(self, bad):
        with pytest.raises(ValueError, match="anchor"):
            _svc().validate_anchor_color(bad)

    def test_hex_is_normalised_to_lowercase(self):
        assert _svc().validate_anchor_color(" #00A3E0 ") == "#00a3e0"


# --------------------------------------------------------------------------- #
# 2. Text and URL validators
# --------------------------------------------------------------------------- #

class TestTextFields:
    def test_the_documented_caps(self):
        assert _svc().TEXT_FIELD_LIMITS == {
            "product_name": 40, "short_name": 16, "tagline": 120, "footer_text": 120,
        }

    def test_caps_are_inclusive_and_named(self):
        svc = _svc()
        for field, cap in svc.TEXT_FIELD_LIMITS.items():
            assert svc.validate_text_field(field, "a" * cap) == "a" * cap
            with pytest.raises(ValueError, match=str(cap)):
                svc.validate_text_field(field, "a" * (cap + 1))

    @pytest.mark.parametrize("bad", ["a\nb", "a\tb", "a‮b", "a​b", "a\x00b"])
    def test_single_line_plain_text_only(self, bad):
        with pytest.raises(ValueError):
            _svc().validate_text_field("product_name", bad)

    def test_markup_is_kept_as_text(self):
        assert _svc().validate_text_field("tagline", "<b>hi</b>") == "<b>hi</b>"

    @pytest.mark.parametrize("ok", ["https://help.example.com", "https://example.com/support?x=1#top"])
    def test_https_urls_are_accepted(self, ok):
        assert _svc().validate_support_url(ok) == ok

    @pytest.mark.parametrize("bad", [
        "http://example.com", "javascript:alert(1)", "data:text/html,x", "//example.com",
        "https://user:pw@example.com", "https://", "https://exa mple.com", "ftp://example.com",
        "https://example.com/" + "a" * 600, "https://example.com/\nx",
    ])
    def test_other_urls_are_refused(self, bad):
        with pytest.raises(ValueError):
            _svc().validate_support_url(bad)

    def test_unknown_fields_are_refused(self):
        with pytest.raises(ValueError, match="custom_css"):
            _svc().validate_branding({"custom_css": "body{}"})


# --------------------------------------------------------------------------- #
# 3. The asset gate
# --------------------------------------------------------------------------- #

class TestAssetGate:
    def test_png_and_webp_are_accepted(self):
        a = _assets()
        assert a.validate_asset("logo_light", _img()) == "image/png"
        assert a.validate_asset("logo_dark", _img(fmt="WEBP")) == "image/webp"

    def test_jpeg_is_accepted(self):
        assert _assets().validate_asset("logo_dark", _img(fmt="JPEG", mode="RGB")) == "image/jpeg"

    def test_ico_only_for_the_favicon(self):
        a = _assets()
        ico = _img(16, 16, fmt="ICO")
        assert a.validate_asset("favicon", ico) == "image/x-icon"
        with pytest.raises(ValueError):
            a.validate_asset("logo_light", ico)

    def test_a_clean_svg_is_accepted(self):
        assert _assets().validate_asset("logo_light", SIMPLE_SVG) == "image/svg+xml"

    def test_svg_with_gradient_use_and_metadata_is_accepted(self):
        svg = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
               b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
               b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" viewBox="0 0 10 10">'
               b'<metadata><rdf:RDF/></metadata><title>Logo</title>'
               b'<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient>'
               b'<path id="p" d="M0 0h10v10z"/></defs>'
               b'<use xlink:href="#p" fill="url(#g)" style="opacity:.5"/></svg>')
        assert _assets().validate_asset("logo_light", svg) == "image/svg+xml"

    @pytest.mark.parametrize("bad", [
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        EVIL_SVG,
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect ONCLICK="x"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/x.png"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="https://evil.example/a.svg#x"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><rect/></a></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url(https://evil.example/x.css);</style></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(https://evil.example/x)"/></svg>',
        # CSS escapes spell url( and data: without the literal text (MR review).
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:u\\72l(https://evil.example/x)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect fill="\\75rl(https://evil.example/x)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(d\\61ta:image/svg+xml,x)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><animate attributeName="href" to="javascript:alert(1)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><set attributeName="onclick" to="alert(1)"/></svg>',
        b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
        b'<?xml-stylesheet href="https://evil.example/x.css"?><svg xmlns="http://www.w3.org/2000/svg"/>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><metadata><script xmlns="http://www.w3.org/2000/svg">x</script></metadata></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><metadata><div xmlns="http://www.w3.org/1999/xhtml"/></metadata></svg>',
        b'<html xmlns="http://www.w3.org/1999/xhtml"/>',
        b'<svg><rect/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"',
    ])
    def test_unsafe_or_broken_svg_is_refused(self, bad):
        with pytest.raises(ValueError):
            _assets().validate_asset("logo_light", bad)

    def test_size_cap(self):
        a = _assets()
        big = b'<svg xmlns="http://www.w3.org/2000/svg"><desc>' + b"a" * a.MAX_ASSET_BYTES + b"</desc></svg>"
        with pytest.raises(ValueError, match="512"):
            a.validate_asset("logo_light", big)

    def test_dimension_cap(self):
        with pytest.raises(ValueError, match="4096"):
            _assets().validate_asset("logo_light", _img(4097, 1))

    @pytest.mark.parametrize("bad", [b"", b"GIF89a....", b"not an image at all", b"\x89PNG\r\n\x1a\nbroken"])
    def test_non_images_are_refused(self, bad):
        with pytest.raises(ValueError):
            _assets().validate_asset("logo_light", bad)

    def test_unknown_slot_is_refused(self):
        with pytest.raises(ValueError):
            _assets().validate_asset("../etc/passwd", SIMPLE_SVG)


# --------------------------------------------------------------------------- #
# 4. The resolver ladder
# --------------------------------------------------------------------------- #

def _branding_dir(tmp_path, monkeypatch, doc, files=None):
    d = tmp_path / "deploy-branding"
    d.mkdir()
    (d / "branding.json").write_text(json.dumps(doc), encoding="utf-8")
    for name, data in (files or {}).items():
        (d / name).write_bytes(data)
    monkeypatch.setenv(_svc().BRANDING_DIR_ENV, str(d))
    return d


class TestResolve:
    def test_nothing_set_is_stock(self, store):
        assert _svc().public_branding() == {
            "product_name": "Trinity", "short_name": "Trinity", "tagline": "", "support_url": "",
            "footer_text": "", "accent_color": None, "accent_scale": None, "accent_closest_step": None,
            "anchor_color": None, "anchor": None,
            "logo_light_url": None, "logo_dark_url": None, "favicon_url": None, "customized": False,
        }

    def test_the_stock_fallback_matches_an_unbranded_instance(self, store):
        """The fault fallback and an unbranded read must be the same payload, so
        an unset anchor and a failed read both leave the stock UI."""
        assert _svc().stock_public_branding() == _svc().public_branding()

    def test_an_anchor_is_served_with_its_ink(self, store):
        svc = _svc()
        svc.set_branding({"anchor_color": "#002449"})
        b = svc.public_branding()
        assert b["anchor_color"] == "#002449"
        assert b["anchor"]["bg"] == "0 36 73"
        assert b["anchor"]["ink"] == "255 255 255"
        assert b["customized"] is True
        assert b["accent_color"] is None and b["accent_scale"] is None  # independent of the accent

    def test_the_anchor_comes_from_the_branding_file_and_the_setting_wins_per_field(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {"anchor_color": "#002449", "accent_color": "#009ddb"})
        svc = _svc()
        b = svc.public_branding()
        assert b["anchor_color"] == "#002449"
        assert svc.admin_branding()["sources"]["anchor_color"] == "file"
        svc.set_branding({"anchor_color": "#004677"})
        b = svc.public_branding()
        assert b["anchor_color"] == "#004677"
        assert b["accent_color"] == "#009ddb"
        assert svc.admin_branding()["sources"]["anchor_color"] == "setting"

    def test_an_invalid_anchor_in_the_branding_file_is_skipped(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {"anchor_color": "navy", "tagline": "ok"})
        b = _svc().public_branding()
        assert b["anchor_color"] is None and b["anchor"] is None
        assert b["tagline"] == "ok"

    def test_the_setting_is_served(self, store):
        svc = _svc()
        svc.set_branding({"product_name": "Acme Agents", "accent_color": "#E4002B", "tagline": "Hi"})
        b = svc.public_branding()
        assert b["product_name"] == "Acme Agents"
        assert b["short_name"] == "Acme Agents"
        assert b["accent_color"] == "#e4002b"
        assert set(b["accent_scale"]) == set(STOCK_INDIGO)
        assert b["accent_closest_step"] in STOCK_INDIGO
        assert b["customized"] is True

    def test_the_branding_dir_applies_when_the_setting_is_unset(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {"product_name": "From File", "logo_light": "logo.svg"},
                      {"logo.svg": SIMPLE_SVG})
        b = _svc().public_branding()
        assert b["product_name"] == "From File"
        assert b["logo_light_url"].startswith("/api/branding/assets/logo_light?v=")
        assert b["logo_dark_url"] == b["logo_light_url"].replace("logo_light", "logo_dark")

    def test_the_setting_wins_over_the_branding_dir_per_field(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {"product_name": "From File", "tagline": "file tag"})
        _svc().set_branding({"product_name": "From UI"})
        b = _svc().public_branding()
        assert b["product_name"] == "From UI"
        assert b["tagline"] == "file tag"

    def test_sources_are_reported_per_field(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {"tagline": "file tag"})
        _svc().set_branding({"product_name": "From UI"})
        s = _svc().admin_branding()["sources"]
        assert s["product_name"] == "setting"
        assert s["tagline"] == "file"
        assert s["footer_text"] == "default"

    def test_invalid_entries_in_the_branding_dir_are_skipped(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {
            "product_name": "x" * 99, "accent_color": "red", "support_url": "javascript:x",
            "tagline": "ok", "logo_light": "../../etc/passwd", "favicon": "evil.svg",
        }, {"evil.svg": EVIL_SVG})
        b = _svc().public_branding()
        assert b["product_name"] == "Trinity"
        assert b["accent_color"] is None
        assert b["support_url"] == ""
        assert b["tagline"] == "ok"
        assert b["logo_light_url"] is None
        assert b["favicon_url"] is None

    def test_a_broken_branding_json_degrades_to_stock(self, store, monkeypatch):
        d = store.tmp / "bad"
        d.mkdir()
        (d / "branding.json").write_text("{not json", encoding="utf-8")
        monkeypatch.setenv(_svc().BRANDING_DIR_ENV, str(d))
        assert _svc().public_branding()["product_name"] == "Trinity"

    def test_a_missing_branding_dir_degrades_to_stock(self, store, monkeypatch):
        monkeypatch.setenv(_svc().BRANDING_DIR_ENV, str(store.tmp / "nope"))
        assert _svc().public_branding()["product_name"] == "Trinity"

    def test_an_invalid_stored_field_is_skipped(self, store):
        store.settings["branding"] = json.dumps({"product_name": "a\nb", "tagline": "ok"})
        b = _svc().public_branding()
        assert b["product_name"] == "Trinity"
        assert b["tagline"] == "ok"

    def test_a_garbage_stored_row_degrades_to_stock(self, store):
        store.settings["branding"] = "{nope"
        assert _svc().public_branding()["product_name"] == "Trinity"

    def test_an_unreadable_store_degrades_to_stock(self, store, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("db down")
        monkeypatch.setattr(_svc().db, "get_setting_value", boom)
        assert _svc().public_branding()["product_name"] == "Trinity"

    def test_set_replaces_all_text_fields_and_empty_clears(self, store):
        svc = _svc()
        svc.set_branding({"product_name": "A", "tagline": "T"})
        svc.set_branding({"product_name": "B", "tagline": ""})
        assert json.loads(store.settings["branding"]) == {"product_name": "B"}
        svc.set_branding({})
        assert "branding" not in store.settings

    def test_set_refuses_an_invalid_payload_and_leaves_the_store_alone(self, store):
        svc = _svc()
        svc.set_branding({"product_name": "A"})
        with pytest.raises(ValueError):
            svc.set_branding({"product_name": "B", "accent_color": "blue"})
        assert json.loads(store.settings["branding"]) == {"product_name": "A"}

    def test_short_name_is_used_when_set(self, store):
        _svc().set_branding({"product_name": "Acme Agent Platform", "short_name": "Acme"})
        assert _svc().public_branding()["short_name"] == "Acme"

    def test_get_product_name_never_raises(self, store, monkeypatch):
        svc = _svc()

        def boom():
            raise RuntimeError("x")
        monkeypatch.setattr(svc, "resolve_branding", boom)
        assert svc.get_product_name() == "Trinity"


class TestAssets:
    def test_upload_read_and_delete(self, store):
        svc = _svc()
        meta = svc.set_asset("logo_light", SIMPLE_SVG)
        assert meta["content_type"] == "image/svg+xml"
        data, ctype, sha = svc.read_asset("logo_light")
        assert data == SIMPLE_SVG and ctype == "image/svg+xml" and len(sha) == 64
        assert svc.public_branding()["logo_light_url"] == f"/api/branding/assets/logo_light?v={sha[:16]}"
        assert svc.delete_asset("logo_light") is True
        assert svc.read_asset("logo_light") is None
        assert svc.delete_asset("logo_light") is False

    def test_an_uploaded_asset_wins_over_the_branding_dir(self, store, monkeypatch):
        _branding_dir(store.tmp, monkeypatch, {"logo_light": "logo.png"}, {"logo.png": _img()})
        svc = _svc()
        assert svc.read_asset("logo_light")[1] == "image/png"
        assert svc.admin_branding()["assets"]["logo_light"]["source"] == "file"
        svc.set_asset("logo_light", SIMPLE_SVG)
        assert svc.read_asset("logo_light")[1] == "image/svg+xml"
        assert svc.admin_branding()["assets"]["logo_light"]["source"] == "setting"

    def test_a_refused_upload_writes_nothing(self, store):
        svc = _svc()
        with pytest.raises(ValueError):
            svc.set_asset("logo_light", EVIL_SVG)
        assert svc.read_asset("logo_light") is None

    def test_a_tampered_file_on_disk_is_not_served(self, store):
        svc = _svc()
        svc.set_asset("logo_light", SIMPLE_SVG)
        (svc.BRANDING_ASSET_DIR / "logo_light").write_bytes(EVIL_SVG)
        assert svc.read_asset("logo_light") is None

    def test_unknown_slots_are_refused(self, store):
        with pytest.raises(ValueError):
            _svc().set_asset("../../x", SIMPLE_SVG)
        assert _svc().read_asset("../../x") is None


# --------------------------------------------------------------------------- #
# 5. Public reads
# --------------------------------------------------------------------------- #

@pytest.fixture
def public(store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.branding as rb
    app = FastAPI()
    app.include_router(rb.router)
    return TestClient(app)


class TestPublicRead:
    def test_branding_is_readable_without_auth(self, public, store):
        _svc().set_branding({"product_name": "Acme"})
        r = public.get("/api/branding")
        assert r.status_code == 200
        assert r.json()["product_name"] == "Acme"
        assert "no-cache" in r.headers.get("cache-control", "")

    def test_a_resolver_fault_answers_stock_not_500(self, public, monkeypatch):
        def boom():
            raise RuntimeError("x")
        monkeypatch.setattr(_svc(), "public_branding", boom)
        r = public.get("/api/branding")
        assert r.status_code == 200
        assert r.json()["product_name"] == "Trinity"
        assert r.json()["customized"] is False

    def test_asset_is_served_with_safe_headers(self, public, store):
        _svc().set_asset("logo_light", SIMPLE_SVG)
        r = public.get("/api/branding/assets/logo_light")
        assert r.status_code == 200
        assert r.content == SIMPLE_SVG
        assert r.headers["content-type"] == "image/svg+xml"
        assert r.headers["x-content-type-options"] == "nosniff"
        csp = r.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "sandbox" in csp
        assert r.headers["etag"]

    def test_etag_revalidation(self, public, store):
        _svc().set_asset("favicon", _img(16, 16))
        etag = public.get("/api/branding/assets/favicon").headers["etag"]
        r = public.get("/api/branding/assets/favicon", headers={"If-None-Match": etag})
        assert r.status_code == 304

    def test_logo_dark_falls_back_to_light(self, public, store):
        _svc().set_asset("logo_light", SIMPLE_SVG)
        assert public.get("/api/branding/assets/logo_dark").content == SIMPLE_SVG

    def test_missing_and_unknown_assets_are_404(self, public, store):
        assert public.get("/api/branding/assets/favicon").status_code == 404
        assert public.get("/api/branding/assets/secrets").status_code == 404


# --------------------------------------------------------------------------- #
# 6. Admin writes
# --------------------------------------------------------------------------- #

def _user(role="admin", **kw):
    from models import User
    return User(id=1, username="someone", role=role, **kw)


@pytest.fixture
def settings_api(monkeypatch, store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.settings as settings_pkg
    from routers.settings import branding as route_mod
    from routers.settings import generic as generic_mod

    get_current_user = route_mod.require_admin.__globals__["get_current_user"]
    audit = AsyncMock()
    monkeypatch.setattr(route_mod.platform_audit_service, "log", audit)
    generic_set = []
    monkeypatch.setattr(generic_mod.db, "set_setting", lambda k, v: generic_set.append((k, v)))
    app = FastAPI()
    app.include_router(settings_pkg.router)
    principal = {"user": None}
    app.dependency_overrides[get_current_user] = lambda: principal["user"]
    client = TestClient(app)

    def call(user, method, path, body=None, files=None):
        principal["user"] = user
        if files is not None:
            return client.request(method, path, files=files)
        return client.request(method, path, json=body)
    call.audit = audit
    call.generic_set = generic_set
    return call


AGENT = dict(role="admin", agent_name="some-agent", mcp_scope="agent")


class TestAdminWrite:
    def test_admin_reads_the_editable_view(self, settings_api, store):
        r = settings_api(_user(), "GET", "/api/settings/branding")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["effective"]["product_name"] == "Trinity"
        assert body["limits"]["product_name"] == 40
        assert body["branding_dir_configured"] is False

    def test_admin_sets_branding_and_it_is_audited(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding", {"product_name": " Acme ", "accent_color": "#E4002B"})
        assert r.status_code == 200, r.text
        assert r.json()["effective"]["product_name"] == "Acme"
        assert json.loads(store.settings["branding"]) == {"product_name": "Acme", "accent_color": "#e4002b"}
        settings_api.audit.assert_awaited_once()
        assert settings_api.audit.await_args.kwargs["event_action"] == "branding_change"

    def test_invalid_is_a_named_422_and_nothing_is_stored(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding", {"accent_color": "blue"})
        assert r.status_code == 422
        assert "accent" in str(r.json()["detail"]).lower()
        assert "branding" not in store.settings
        settings_api.audit.assert_not_awaited()

    def test_admin_sets_the_anchor_and_it_is_audited(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding", {"anchor_color": "#002449"})
        assert r.status_code == 200, r.text
        assert r.json()["effective"]["anchor"]["ink"] == "255 255 255"
        assert json.loads(store.settings["branding"]) == {"anchor_color": "#002449"}
        settings_api.audit.assert_awaited_once()
        assert settings_api.audit.await_args.kwargs["details"]["fields"] == ["anchor_color"]

    def test_an_invalid_anchor_is_a_named_422_and_nothing_is_stored(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding", {"anchor_color": "navy"})
        assert r.status_code == 422
        assert "anchor" in str(r.json()["detail"]).lower()
        assert "branding" not in store.settings
        settings_api.audit.assert_not_awaited()

    def test_agent_keys_cannot_set_the_anchor(self, settings_api, store):
        r = settings_api(_user(**AGENT), "PUT", "/api/settings/branding", {"anchor_color": "#002449"})
        assert r.status_code == 403
        assert "branding" not in store.settings

    def test_extra_fields_are_refused(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding", {"custom_css": "body{}"})
        assert r.status_code == 422
        assert "branding" not in store.settings

    @pytest.mark.parametrize("who", [dict(role="creator"), dict(role="user"), AGENT])
    def test_non_admins_and_agent_keys_are_refused_everywhere(self, settings_api, store, who):
        u = _user(**who)
        assert settings_api(u, "GET", "/api/settings/branding").status_code == 403
        assert settings_api(u, "PUT", "/api/settings/branding", {"product_name": "X"}).status_code == 403
        assert settings_api(u, "PUT", "/api/settings/branding/assets/logo_light",
                            files={"file": ("l.svg", SIMPLE_SVG, "image/svg+xml")}).status_code == 403
        assert settings_api(u, "DELETE", "/api/settings/branding/assets/logo_light").status_code == 403
        assert "branding" not in store.settings
        assert _svc().read_asset("logo_light") is None

    def test_upload_and_delete_an_asset(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding/assets/logo_light",
                         files={"file": ("l.svg", SIMPLE_SVG, "image/svg+xml")})
        assert r.status_code == 200, r.text
        assert r.json()["assets"]["logo_light"]["source"] == "setting"
        assert settings_api.audit.await_args.kwargs["event_action"] == "branding_asset_upload"
        r = settings_api(_user(), "DELETE", "/api/settings/branding/assets/logo_light")
        assert r.status_code == 200
        assert settings_api.audit.await_args.kwargs["event_action"] == "branding_asset_delete"
        assert _svc().read_asset("logo_light") is None

    def test_a_refused_upload_is_a_named_422(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding/assets/logo_light",
                         files={"file": ("x.svg", EVIL_SVG, "image/svg+xml")})
        assert r.status_code == 422
        assert "onload" in r.json()["detail"]

    def test_an_oversized_upload_is_refused(self, settings_api, store):
        big = b"\x89PNG" + b"0" * (_assets().MAX_ASSET_BYTES + 10)
        r = settings_api(_user(), "PUT", "/api/settings/branding/assets/logo_light",
                         files={"file": ("x.png", big, "image/png")})
        assert r.status_code == 413

    def test_unknown_slot_is_404(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding/assets/hero",
                         files={"file": ("l.svg", SIMPLE_SVG, "image/svg+xml")})
        assert r.status_code == 404

    def test_the_generic_catch_all_refuses_the_asset_key(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/branding_assets", {"value": "x"})
        assert r.status_code == 422
        assert "/api/settings/branding" in r.json()["detail"]
        assert settings_api.generic_set == []


# --------------------------------------------------------------------------- #
# 7. Registration, packaging, email
# --------------------------------------------------------------------------- #

def test_public_router_is_mounted_in_main():
    main = (_REPO / "src/backend/main.py").read_text(encoding="utf-8")
    assert "app.include_router(branding_router)" in main


def test_public_router_declares_its_mcp_surface():
    src = (_REPO / "src/backend/routers/branding.py").read_text(encoding="utf-8")
    assert src.splitlines()[0].startswith("# mcp: none")


@pytest.mark.parametrize("compose_file", ["docker-compose.yml", "docker-compose.prod.yml", "docker-compose.hosted.yml"])
def test_the_branding_dir_env_reaches_the_backend(compose_file):
    text = (_REPO / compose_file).read_text(encoding="utf-8")
    assert "- TRINITY_BRANDING_DIR=${TRINITY_BRANDING_DIR:-}" in text


def test_env_example_documents_the_branding_dir():
    assert "\nTRINITY_BRANDING_DIR=" in (_REPO / ".env.example").read_text(encoding="utf-8")


def _render(**kw):
    from services.email_service import email_service as es
    return (es._verification_subject(**kw), es._get_verification_email_body("123456", **kw),
            es._get_verification_email_html("123456", **kw))


def test_verification_email_uses_the_product_name(store):
    _svc().set_branding({"product_name": "Acme <Agents>"})
    for kw in ({}, {"agent_name": "helper"}):
        subject, text, html = _render(**kw)
        assert "Acme <Agents>" in subject and "Acme <Agents>" in text
        assert "Acme &lt;Agents&gt;" in html and "<Agents>" not in html  # escaped in HTML
        assert "Trinity" not in subject + text + html


def test_verification_email_is_stock_by_default(store):
    subject, text, html = _render()
    assert subject == "Your Trinity verification code"
    assert "sign in to Trinity" in text
    assert ">Trinity</p>" in html
