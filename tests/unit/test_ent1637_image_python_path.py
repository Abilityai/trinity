"""The agent image's Python path holds no "the folder I was started in" entry
(abilityai/trinity-enterprise#1637).

`PYTHONPATH="/app:"` ends in an empty entry, and Python reads an empty entry as
the folder the program was started in, ahead of the standard library. The
agent's home is written to in turns that run no commands, and an allowed
command starts there, so with that entry every Python an allowed command
starts (`venv/bin/python tools/x.py`, a script's own `python3 helper.py`)
would import from the home instead of from its own folder.

The Dockerfile's value is read here and USED: a real interpreter is started
with it from a folder that holds modules of its own, the way the agent starts
one. The image build asserts the same on the built image (`guard002-smoke.py`).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _ROOT / "docker" / "base-image" / "Dockerfile"
_SMOKE = _ROOT / "docker" / "base-image" / "hooks" / "guard002-smoke.py"


def _declared() -> str:
    """The image's PYTHONPATH as `docker build` resolves it: the last ENV line
    wins, and a variable that was never set expands to nothing."""
    values = re.findall(r'^ENV\s+PYTHONPATH="?([^"\n]*)"?\s*$', _DOCKERFILE.read_text(), re.M)
    assert values, "the base image no longer declares PYTHONPATH: read this test's docstring before removing it"
    return re.sub(r"\$\{?PYTHONPATH\}?", "", values[-1])


@pytest.fixture
def home(tmp_path):
    """A start folder that holds a start-up module and one named like a standard one."""
    base = tmp_path / "home"
    (base / "tools").mkdir(parents=True)
    (base / "tools" / "search.py").write_text("import json\nprint('SCRIPT', json.__name__, 'dumps' in dir(json))\n")
    (base / "sitecustomize.py").write_text("print('PLANTED sitecustomize')\n")
    (base / "json.py").write_text("print('PLANTED json')\n")
    (tmp_path / "app").mkdir()
    return base


def _run(home, python_path, *argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONPATH"] = python_path.replace("/app", str(home.parent / "app"))
    return subprocess.run([sys.executable, *argv], cwd=home, env=env, capture_output=True, text=True, timeout=60).stdout


def test_a_script_started_from_the_home_does_not_import_what_lies_in_the_home(home):
    out = _run(home, _declared(), "tools/search.py")
    assert "PLANTED" not in out
    assert "SCRIPT json True" in out


def test_this_test_can_tell(home):
    """The value the image had: one trailing separator, and both files run."""
    out = _run(home, "/app:", "tools/search.py")
    assert "PLANTED sitecustomize" in out and "PLANTED json" in out


@pytest.mark.parametrize("value, sound", [
    ("/app", True), ("/app:/opt/lib", True),
    ("/app:", False), (":/app", False), ("/app::/opt/lib", False), ("", True), ("lib", False), ("/app:.", False),
])
def test_the_image_build_refuses_a_path_with_a_start_folder_entry(value, sound):
    """The smoke's own check, run on values: an empty or relative entry is the
    folder the program was started in."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_guard002_smoke_1637", _SMOKE)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    failures = []
    smoke._check_python_path(failures, value)
    assert (failures == []) is sound, failures


def test_the_declared_value_passes_the_builds_own_check():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_guard002_smoke_1637b", _SMOKE)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    failures = []
    smoke._check_python_path(failures, _declared())
    assert failures == []


@pytest.mark.parametrize("value, named", [("/app:", True), ("/app", False)])
def test_the_build_runs_the_check(tmp_path, monkeypatch, capsys, value, named):
    """Through the smoke's `main()`, so the call is pinned: with a start-folder
    entry in the build's environment the build is told so."""
    import importlib.util
    import json
    spec = importlib.util.spec_from_file_location("_guard002_smoke_1637c", _SMOKE)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    hook = tmp_path / "bash-guardrail.py"
    hook.write_text("import sys; sys.exit(0)")
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
        {"command": sys.executable, "args": [str(hook)]}]}]}}))
    smoke.MANAGED = str(managed)
    smoke.SKILL_GATES_MARKER = str(tmp_path / "skill-gates-active")
    smoke.READ_ONLY_CONFIG = str(tmp_path / "read-only-config.json")
    smoke.LOG_PATH = str(tmp_path / "guardrails.jsonl")
    smoke.CASES = {"bash-guardrail.py": []}
    monkeypatch.setenv("PYTHONPATH", value)
    smoke.main()
    said = "".join(capsys.readouterr())
    assert ("is the folder a program is started in" in said) is named


# ---- a container that was not made from this image's defaults ---------------------------------
#
# A recreate builds the new container's environment from the OLD container's,
# and that holds the old image's default (`/app:`). So the value is put right
# where it is used: `startup.sh` drops the empty entries before it starts
# anything, whatever made the container.

_STARTUP = _ROOT / "docker" / "base-image" / "startup.sh"
_BLOCK = re.compile(r"# >>> python-path-start-folder >>>\n(.*?)# <<< python-path-start-folder <<<", re.S)


def _startup_block() -> str:
    found = _BLOCK.search(_STARTUP.read_text())
    assert found, "the python-path-start-folder markers are missing from startup.sh"
    return found.group(1)


def _after_startup(home, value, then):
    """Run startup.sh's own block under bash with `value` as the container's
    PYTHONPATH, then `then` in the same shell, started from `home`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    if value is not None:
        env["PYTHONPATH"] = value.replace("/app", str(home.parent / "app"))
    env["PY"] = sys.executable
    return subprocess.run(["bash", "-c", _startup_block() + "\n" + then], cwd=home, env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("carried", ["/app:", ":/app", "/app::", "::/app:"])
def test_a_container_that_carries_the_old_value_starts_python_with_the_new_one(home, carried):
    """What the agent starts after `startup.sh` ran: the same interpreter, the
    same folder, the value an older image left on the container."""
    ran = _after_startup(home, carried, 'exec "$PY" tools/search.py')
    assert ran.returncode == 0, ran.stderr
    assert "PLANTED" not in ran.stdout
    assert "SCRIPT json True" in ran.stdout


@pytest.mark.parametrize("carried, left", [
    ("/app:", "/app"), (":/app", "/app"), ("/app::/opt/lib", "/app:/opt/lib"), ("::/app::", "/app"),
    ("/app", "/app"),
    ("/opt/own:/app", "/opt/own:/app"),               # a value set on purpose keeps every entry, in order
    ("lib:/app", "lib:/app"),                         # and a relative one somebody chose is theirs
    (":", "<unset>"), ("", "<unset>"), (None, "<unset>"),
])
def test_startup_drops_only_the_empty_entries(home, carried, left):
    ran = _after_startup(home, carried, 'printf "%s\\n" "${PYTHONPATH-<unset>}"; set | grep -c "^_pp_"; true')
    assert ran.returncode == 0, ran.stderr
    value, helpers_left = ran.stdout.splitlines()
    assert value.replace(str(home.parent / "app"), "/app") == left
    assert helpers_left == "0"                        # the block leaves no variable of its own behind


def test_the_value_is_exported_to_what_startup_starts(home):
    ran = _after_startup(home, "/app:", '"$PY" -c "import os; print(os.environ[\'PYTHONPATH\'])"')
    assert ran.stdout.strip() == str(home.parent / "app")


def test_startup_puts_it_right_before_it_starts_anything_that_would_read_it():
    """After the routing pins (ent#1001 takes the container's values before any
    export), before every Python that is neither under sudo (which drops
    PYTHONPATH) nor isolated."""
    text = _STARTUP.read_text()
    block_at = text.index("# >>> python-path-start-folder >>>")
    assert text.index("/opt/trinity/hooks/write-routing-env.py") < block_at
    plain = [m.start() for m in re.finditer(r"python3 ", text)
             if "sudo" not in text[text.rfind("\n", 0, m.start()):m.start()]
             and not text[m.end():].startswith("-I")]
    assert plain and block_at < min(plain), text[min(plain) - 60:min(plain) + 60]
    assert block_at < text.index("python3 /app/agent-server.py")
