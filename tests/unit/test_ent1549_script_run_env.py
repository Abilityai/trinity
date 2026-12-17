"""A script's Python path is the image's, never the start folder
(trinity-enterprise#1549, review on trinity#5252 by the second reviewer).

The runner starts a script with `docker exec` in `/home/developer`. An image
built before #5257 carries `PYTHONPATH=/app:` — the trailing empty entry puts
the start folder ahead of the standard library — and a container recreated
from such an image keeps it for every `docker exec` process. The exec's own
environment wins over the container's, so `run_env` sets `PYTHONPATH=/app`.

The test runs a real Python with the container's old value overlaid by
`run_env`, the way Docker merges an Exec Create `Env` over the container's,
from a folder holding a `json.py` that would shadow the standard library.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

OLD_IMAGE_ENV = {"PYTHONPATH": "/app:"}


def _env(svc):
    call = svc.ScriptCall(name="nightly", script="run.py", path="/x/run.py", argv=("/x/run.py",))
    return svc.run_env(call, execution_id="exec-ent1549-env", triggered_by="schedule")


def _imported_json_from(start_folder, script_folder, env):
    """A script file in its own folder (as a playbook's is), started from
    `start_folder` (the runner's workdir, the agent's home)."""
    script = script_folder / "run.py"
    script.write_text("import json\nprint(json.__file__)\n")
    out = subprocess.run([sys.executable, str(script)], cwd=start_folder, capture_output=True,
                         text=True, timeout=30, env={"PATH": os.environ["PATH"], **env})
    return out.stdout.strip()


def test_a_python_script_does_not_import_from_its_start_folder(tmp_path):
    from services import script_playbook_service as svc
    home, playbook = tmp_path / "home", tmp_path / "playbook"
    home.mkdir()
    playbook.mkdir()
    (home / "json.py").write_text("raise SystemExit('shadowed')\n")
    # The premise: the old image value alone imports from the start folder.
    assert _imported_json_from(home, playbook, OLD_IMAGE_ENV) == ""
    # Docker's merge: the exec's Env over the container's.
    merged = {**OLD_IMAGE_ENV, **_env(svc)}
    assert _imported_json_from(home, playbook, merged).startswith(os.path.dirname(os.__file__))


def test_the_value_is_the_images_own_entry(monkeypatch):
    from services import script_playbook_service as svc
    assert _env(svc)["PYTHONPATH"] == "/app"
