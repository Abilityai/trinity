"""The public tree names no analytics vendor host and holds no project key
(abilityai/trinity-enterprise#1872).

A private module may switch on an analytics SDK that this tree only loads.
Where that SDK sends, and with which key, is the private module's to say at
run time; neither is written here. So:

  - no tracked file in this repository names a host of the vendor;
  - no tracked file holds something shaped like one of its project keys;
  - the served Content-Security-Policy, the nginx files that render it and
    the compose files do not name the vendor at all, so the browser of any
    install is refused a direct connection by the policy it is already served.

This is a guard over the tree, not over one module's behaviour: its consumer
is CI itself, which is why it reads source text. The vendor's name is spelled
in pieces below so this file passes its own scan.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent.parent

_VENDOR = "post" + "hog"
# Any host of the vendor: its site, its ingestion and asset hosts in any region.
_HOST = re.compile(r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9-]+\.)*" + _VENDOR + r"\.(?:com|net|io)\b", re.IGNORECASE)
# A project key: the vendor's public prefix, then a long token.
_KEY = re.compile(r"\bph[cx]_[A-Za-z0-9]{24,}")

_BINARY = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".woff", ".woff2", ".ttf", ".eot", ".mp3",
           ".mp4", ".wav", ".ogg", ".zip", ".gz", ".tgz", ".db", ".sqlite", ".bin", ".pyc", ".svgz", ".mov"}
_MAX_BYTES = 8 * 1024 * 1024

# What decides which hosts a browser may reach, and what is handed to the containers.
_SERVED = ("src/frontend/security-headers.conf", "src/frontend/nginx.conf", "src/frontend/nginx-server.conf",
           "src/frontend/render-nginx.sh", "docker-compose.yml", "docker-compose.prod.yml",
           "docker-compose.hosted.yml", ".env.example")


def _tracked() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=_ROOT, capture_output=True, check=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("not a git checkout: the tracked file list cannot be read")
    paths = [_ROOT / name for name in out.stdout.decode("utf-8", "replace").split("\0") if name]
    # A submodule is one entry (a directory), not this repository's files.
    return [p for p in paths if p.is_file() and not p.is_symlink()]


def _text(path: Path) -> str:
    if path.suffix.lower() in _BINARY or path.stat().st_size > _MAX_BYTES:
        return ""
    return path.read_bytes().decode("utf-8", "replace")


@pytest.fixture(scope="module")
def tree() -> dict:
    files = _tracked()
    assert len(files) > 1000, "the walk found almost nothing"
    return {path.relative_to(_ROOT).as_posix(): _text(path) for path in files}


def test_the_scan_sees_a_host_and_a_key_when_there_is_one():
    """The patterns bite: a guard that matches nothing passes on any tree."""
    for host in (f"eu.i.{_VENDOR}.com", f"us-assets.i.{_VENDOR}.com", f"https://app.{_VENDOR}.com/x",
                 f"{_VENDOR}.com", f"EU.{_VENDOR.upper()}.COM"):
        assert _HOST.search(f'api_host: "{host}"'), host
    for clean in (f"{_VENDOR}-js", f'"{_VENDOR}-js": "^1.0.0"', f"not{_VENDOR}.community", f"my{_VENDOR}.com"):
        assert not _HOST.search(clean), clean
    assert _KEY.search("key: '" + "phc_" + "a1B2" * 8 + "'")
    assert not _KEY.search("phc_short") and not _KEY.search("graphc_" + "a" * 30)


def test_no_tracked_file_names_a_vendor_host(tree):
    named = sorted(name for name, text in tree.items() if _HOST.search(text))
    assert not named, f"a vendor host is written into the public tree: {named[:10]}"


def test_no_tracked_file_holds_a_project_key(tree):
    held = sorted(name for name, text in tree.items() if _KEY.search(text))
    assert not held, f"something shaped like a project key is in the public tree: {held[:10]}"


def test_what_is_served_and_deployed_does_not_name_the_vendor(tree):
    present = [name for name in _SERVED if name in tree]
    assert "src/frontend/security-headers.conf" in present and "docker-compose.yml" in present
    named = [name for name in present if _VENDOR in tree[name].lower()]
    assert not named, f"the vendor is named where hosts are allowed or settings are passed: {named}"
    policy = tree["src/frontend/security-headers.conf"]
    assert "script-src 'self';" in policy, "scripts are served from this instance only"
