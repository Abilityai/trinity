"""The .env template allows no extra CORS origin.

start.sh creates every install's .env by copying .env.example. The backend
adds EXTRA_CORS_ORIGINS to its CORS allowlist, which runs with
allow_credentials=True (src/backend/main.py), so an example value left in the
template became a live, credentialed origin on every install that did not
edit it. The value is read here the way start.sh and compose read it, from a
copy of the template, through start.sh's own env_value().
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_START = _ROOT / "scripts" / "deploy" / "start.sh"
_TEMPLATE = _ROOT / ".env.example"


def _extract(func: str) -> str:
    m = re.search(rf"^{func}\(\) \{{\n.*?^\}}$", _START.read_text(), re.MULTILINE | re.DOTALL)
    assert m, f"start.sh no longer defines a top-level `{func}()`"
    return m.group(0)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_a_fresh_env_has_no_extra_cors_origin(tmp_path):
    shutil.copy(_TEMPLATE, tmp_path / ".env")  # what start.sh does on a fresh install
    r = subprocess.run(
        ["bash", "-c", _extract("env_value") + "\nprintf '[%s]' \"$(env_value EXTRA_CORS_ORIGINS)\""],
        cwd=tmp_path, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"},
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout == "[]", f"EXTRA_CORS_ORIGINS in a fresh .env is {r.stdout}"
