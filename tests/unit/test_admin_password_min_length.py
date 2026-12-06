"""start.sh refuses an ADMIN_PASSWORD shorter than the documented minimum.

The deploy docs set a 12-character minimum for ADMIN_PASSWORD
(docs/user-docs/guides/deploying/single-server.md, local-development.md,
deploying-trinity.md), and the /setup form and the in-app password change
enforce it. The .env path did not: start.sh refused only a blank value and
the backend only prints a warning at boot, so a short password provisioned
the admin account anyway.

The function is run out of start.sh verbatim (the test_2390 / ent580 idiom).
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_START = _ROOT / "scripts" / "deploy" / "start.sh"
_ENV_FILE_SH = _ROOT / "scripts" / "deploy" / "env-file.sh"
_SYS_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

SHORT = "Short-pw-1!"  # 11 characters
EXACT = "Twelve-ch-1!"  # 12 characters


def _extract(func: str) -> str:
    m = re.search(rf"^{func}\(\) \{{\n.*?^\}}$", _START.read_text(), re.MULTILINE | re.DOTALL)
    assert m, f"start.sh no longer defines a top-level `{func}()`"
    return m.group(0)


def _run(tmp_path: Path, dotenv: str, env: dict[str, str] | None = None):
    (tmp_path / ".env").write_text(dotenv)
    script = "\n".join([
        "set -e",
        f". '{_ENV_FILE_SH}'",
        _extract("env_value"),
        'UNATTENDED="${UNATTENDED:-0}"',
        'GENERATED_ADMIN_PASSWORD=""',
        "ADMIN_IN_BROWSER=0",
        _extract("ensure_admin_password"),
        "ensure_admin_password",
        "echo PASSED",
    ])
    return subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True,
                          text=True, env={"PATH": _SYS_PATH, **(env or {})})


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
@pytest.mark.parametrize("unattended", ["0", "1"])
@pytest.mark.parametrize("line", [f"ADMIN_PASSWORD={SHORT}", f'ADMIN_PASSWORD="{SHORT}"',
                                  "ADMIN_PASSWORD=admin"])
def test_a_short_password_is_refused_and_never_echoed(tmp_path, line, unattended):
    r = _run(tmp_path, f"ADMIN_USERNAME=admin\n{line}\n", {"UNATTENDED": unattended})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "PASSED" not in r.stdout
    assert "ADMIN_PASSWORD" in r.stderr and "12" in r.stderr, r.stderr
    assert SHORT not in r.stdout + r.stderr, "the password must never be printed"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
@pytest.mark.parametrize("pw", [EXACT, "Correct-Horse-Battery-9!"])
def test_twelve_or_more_passes_unchanged(tmp_path, pw):
    before = f"ADMIN_USERNAME=admin\nADMIN_PASSWORD={pw}\n"
    r = _run(tmp_path, before)
    assert r.returncode == 0, r.stderr
    assert "PASSED" in r.stdout
    assert (tmp_path / ".env").read_text() == before


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_the_browser_claim_blank_is_still_accepted(tmp_path):
    """A deliberately blank password (ADMIN_PASSWORD_SOURCE=browser) is not a
    short password: no admin is provisioned from .env at all."""
    r = _run(tmp_path, "ADMIN_PASSWORD=\nADMIN_PASSWORD_SOURCE=browser\n")
    assert r.returncode == 0, r.stderr
    assert "PASSED" in r.stdout
