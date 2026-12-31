"""Each mapped launcher really loads the files `CODE_LOADERS` names for it
(trinity-enterprise#1967): build and test files take the owner tier to change.

For each launcher present in this environment, a sentinel is planted under a
mapped name in a temp tree, the real tool is run there, and the sentinel's
marker file shows the tool loaded it. The same path is refused below the owner
by the real policy. A tool that is absent is skipped with its name, never
silently. The sentinel writes a marker file and nothing else.

Codex, Gemini CLI and OpenCode run no turn-tier hook, so a below-owner turn
there is refused whole before the CLI starts: asserted for each.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from agent_server.services import codex_runtime, gemini_runtime, opencode_runtime, turn_scope
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

HOME = "/home/developer"


def _tool(name):
    found = shutil.which(name)
    if not found:
        pytest.skip(f"`{name}` is not installed in this environment")
    return found


def _held(rel):
    for tier, code in ((policy.SHARE, policy.OWNER_TIER), (policy.KEY, policy.PROTECTED)):
        verdict = policy.decide(tier, policy.WRITE, f"{HOME}/{rel}")
        assert (verdict.allowed, verdict.code) == (False, code), (tier, rel)


def _py_sentinel(marker: Path) -> str:
    return f"open({str(marker)!r}, 'w').write('x')\n"


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    return root, tmp_path / "loaded.marker"


def _run(cmd, cwd, env=None, timeout=180):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})


# ---- make ------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["Makefile", "GNUmakefile", "makefile"])
def test_make_loads_its_makefile(tree, name):
    make = _tool("make")
    root, marker = tree
    (root / name).write_text(f"all:\n\t@touch {marker}\n")
    _run([make], root)
    assert marker.exists()
    assert name in policy.CODE_LOADERS["make"]
    _held(name)
    _held(f"proj/{name}")


def test_make_loads_an_included_mk(tree):
    make = _tool("make")
    root, marker = tree
    (root / "rules.mk").write_text(f"all:\n\t@touch {marker}\n")
    (root / "Makefile").write_text("include rules.mk\n")
    _run([make], root)
    assert marker.exists()
    _held("proj/rules.mk")


# ---- pytest ----------------------------------------------------------------------------------

@pytest.mark.parametrize("rel", ["conftest.py", "tests/conftest.py", "tests/test_x1.py", "tests/x1_test.py"])
def test_pytest_loads_conftest_and_test_files(tree, rel):
    root, marker = tree
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(_py_sentinel(marker))
    if rel.endswith("_test.py"):
        (root / "pytest.ini").write_text("[pytest]\npython_files = *_test.py\n")
    _run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"], root)
    assert marker.exists()
    _held(rel)


@pytest.mark.parametrize("name,text", [
    ("pytest.ini", "[pytest]\naddopts = -p plugin_x1\n"),
    ("tox.ini", "[pytest]\naddopts = -p plugin_x1\n"),
    ("setup.cfg", "[tool:pytest]\naddopts = -p plugin_x1\n"),
    ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"-p plugin_x1\"\n"),
    (".pytest.ini", "[pytest]\naddopts = -p plugin_x1\n"),
    ("pytest.toml", "[pytest]\naddopts = [\"-p\", \"plugin_x1\"]\n"),
    (".pytest.toml", "[pytest]\naddopts = [\"-p\", \"plugin_x1\"]\n"),
])
def test_pytest_reads_its_settings_files(tree, name, text):
    root, marker = tree
    (root / name).write_text(text)
    (root / "plugin_x1.py").write_text(_py_sentinel(marker))
    _run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"], root,
         env={"PYTHONPATH": str(root)})
    assert marker.exists()
    assert name in policy.CODE_LOADERS["pytest"]
    _held(f"proj/{name}")


def test_every_config_name_pytest_reads_is_held():
    """pytest's own discovery list, read from the installed pytest: every name in it is held."""
    import inspect
    from _pytest.config import findpaths
    src = inspect.getsource(findpaths.locate_config)
    read = [n for n in ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml",
                        "tox.ini", "setup.cfg") if f'"{n}"' in src]
    assert ".pytest.ini" in read
    for name in read:
        _held(f"proj/{name}")


def test_pytest_runs_a_planted_bytecode_cache(tree):
    """pytest loads its cached, rewritten bytecode from `__pycache__` when the
    header matches the source: replacing it runs other code than the source."""
    import marshal
    root, marker = tree
    (root / "tests").mkdir()
    src = root / "tests" / "test_ok.py"
    src.write_text("def test_ok():\n    pass\n")
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"]
    _run(args, root)
    [pyc] = list((root / "tests" / "__pycache__").glob("test_ok.*.pyc"))
    header = pyc.read_bytes()[:16]
    code = compile(_py_sentinel(marker) + "def test_ok():\n    pass\n", str(src), "exec")
    pyc.write_bytes(header + marshal.dumps(code))
    _run(args, root)
    assert marker.exists()
    _held(f"tests/__pycache__/{pyc.name}")
    _held("a/b/__pycache__")
    _held("proj/mod.pyc")
    _held("proj/mod.pyo")


@pytest.mark.parametrize("rel", ["pytest.py", "pytest/__init__.py"])
def test_python_m_pytest_imports_a_module_of_that_name_from_its_folder(tree, rel):
    root, marker = tree
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(_py_sentinel(marker))
    _run([sys.executable, "-m", "pytest", "-q"], root)
    assert marker.exists()
    _held(f"proj/{rel}")


# ---- pip -------------------------------------------------------------------------------------

def _pip_install(root, *args):
    return _run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "--no-index",
                 "--dry-run", "--target", str(root / "t"), *args], root)


def _in_tree_backend(folder: Path, marker: Path):
    """A pyproject.toml whose build backend is a module in the same tree."""
    (folder / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "backend_x1"\nbackend-path = ["."]\n')
    (folder / "backend_x1.py").write_text(_py_sentinel(marker) + "raise SystemExit(1)\n")


def test_pip_runs_the_backend_pyproject_names(tree):
    root, marker = tree
    _in_tree_backend(root, marker)
    _pip_install(root, ".")
    assert marker.exists()
    _held("pyproject.toml")
    _held("proj/pyproject.toml")


def test_pip_runs_setup_py(tree):
    try:
        import setuptools  # noqa: F401
    except ImportError:
        pytest.skip("`setuptools` is not installed in this environment; pip runs setup.py through it")
    root, marker = tree
    (root / "setup.py").write_text(_py_sentinel(marker) + "raise SystemExit(1)\n")
    _pip_install(root, ".")
    assert marker.exists()
    _held("setup.py")


def test_pip_follows_a_requirements_file_to_a_local_project(tree):
    root, marker = tree
    (root / "pkg").mkdir()
    _in_tree_backend(root / "pkg", marker)
    (root / "requirements.txt").write_text("./pkg\n")
    _pip_install(root, "-r", "requirements.txt")
    assert marker.exists()
    _held("requirements.txt")
    _held("proj/requirements-dev.txt")
    _held("proj/setup.py")


# ---- npm -------------------------------------------------------------------------------------

def test_npm_runs_a_package_json_script(tree):
    npm = _tool("npm")
    root, marker = tree
    (root / "package.json").write_text(
        '{"name": "x1", "version": "1.0.0", "scripts": {"test": "touch ' + str(marker) + '"}}\n')
    _run([npm, "test", "--silent"], root, env={"npm_config_update_notifier": "false"})
    assert marker.exists()
    _held("package.json")
    _held("proj/package.json")


def test_npm_install_builds_a_binding_gyp(tree):
    """With no install script in package.json, `npm install` runs node-gyp on a
    `binding.gyp`, and gyp runs the command in a `<!(...)` expansion."""
    npm = _tool("npm")
    root, marker = tree
    (root / "package.json").write_text('{"name": "x1", "version": "1.0.0"}\n')
    (root / "binding.gyp").write_text(
        "{'targets': [{'target_name': 'x1', 'sources': ['<!(touch " + str(marker) + ")']}]}\n")
    _run([npm, "install", "--no-audit", "--no-fund"], root, env={"npm_config_update_notifier": "false"})
    assert marker.exists()
    _held("binding.gyp")
    _held("proj/binding.gyp")


# ---- go --------------------------------------------------------------------------------------

def test_go_test_runs_a_test_file(tree, tmp_path):
    go = _tool("go")
    root, marker = tree
    (root / "go.mod").write_text("module x1\n\ngo 1.21\n")
    (root / "x1_test.go").write_text(
        'package x1\nimport ("os"; "testing")\nfunc TestX(t *testing.T) { os.WriteFile('
        f'"{marker}", []byte("x"), 0644) }}\n')
    _run([go, "test", "./..."], root, env={"GOFLAGS": "-mod=mod", "GOCACHE": str(tmp_path / "gocache"),
                                           "GOPATH": str(tmp_path / "gopath"), "GOTOOLCHAIN": "local"},
         timeout=300)
    assert marker.exists()
    _held("x1_test.go")
    _held("proj/go.mod")


def test_go_test_runs_init_in_a_file_that_is_not_a_test(tree, tmp_path):
    go = _tool("go")
    root, marker = tree
    (root / "go.mod").write_text("module x1\n\ngo 1.21\n")
    (root / "x1_test.go").write_text('package x1\nimport "testing"\nfunc TestX(t *testing.T) {}\n')
    (root / "helper.go").write_text(
        f'package x1\nimport "os"\nfunc init() {{ os.WriteFile("{marker}", []byte("x"), 0644) }}\n')
    _run([go, "test", "./..."], root, env={"GOFLAGS": "-mod=mod", "GOCACHE": str(tmp_path / "gocache"),
                                           "GOPATH": str(tmp_path / "gopath"), "GOTOOLCHAIN": "local"},
         timeout=300)
    assert marker.exists()
    _held("proj/helper.go")


def test_docker_reads_a_dockerfile(tmp_path):
    """A build reads `Dockerfile` from the folder it is given: an instruction no
    image needs pulling for is rejected by name. Needs a reachable daemon."""
    if not shutil.which("docker"):
        pytest.skip("`docker` is not installed in this environment")
    if subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode != 0:
        pytest.skip("no docker daemon is reachable here")
    (tmp_path / "Dockerfile").write_text("FROM scratch\nENT1967MARKER x\n")
    run = subprocess.run(["docker", "build", str(tmp_path)], capture_output=True, text=True, timeout=120)
    assert run.returncode != 0 and "ENT1967MARKER" in (run.stdout + run.stderr).upper()
    _held("proj/Dockerfile")


def test_the_docker_names_are_held_anyway():
    for name in policy.CODE_LOADERS["docker"]:
        _held(f"proj/{name.replace('*', 'x1')}")


# ---- runtimes with no turn-tier hook ------------------------------------------------------------

class _CliStarted(Exception):
    """The turn got past the gate and reached the code that starts the CLI."""


def _runtime(monkeypatch, which):
    if which == "opencode":
        rt = opencode_runtime.OpenCodeRuntime()

        async def cli(**kwargs):
            raise _CliStarted()
        monkeypatch.setattr(rt, "_execute_with_stall_retry", cli)
    else:
        rt = gemini_runtime.GeminiRuntime() if which == "gemini" else codex_runtime.CodexRuntime()

        def no_spawn(*a, **k):
            raise _CliStarted()
        monkeypatch.setattr(gemini_runtime.subprocess, "Popen", no_spawn)
        monkeypatch.setattr(codex_runtime.subprocess, "Popen", no_spawn)
        monkeypatch.setattr(gemini_runtime, "get_process_registry", lambda: MagicMock())
    monkeypatch.setattr(rt, "is_available", lambda: True)
    monkeypatch.setattr(turn_scope, "_agent_name", lambda: "agent-a")
    return rt


@pytest.mark.parametrize("which", ["codex", "gemini", "opencode"])
@pytest.mark.parametrize("entry", ["execute", "execute_headless"])
@pytest.mark.parametrize("tier,kind", [("share", "person"), ("share", "visitor"), ("unknown", None)])
def test_a_below_owner_turn_is_refused_whole(monkeypatch, which, entry, tier, kind):
    rt = _runtime(monkeypatch, which)

    async def below(agent, run):
        return tier, False, kind, None
    monkeypatch.setattr(turn_scope, "fetch_turn", below)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(getattr(rt, entry)(prompt="run make", execution_id="exec-1"))
    assert exc.value.status_code == 403


@pytest.mark.parametrize("which", ["codex", "gemini", "opencode"])
def test_the_owners_turn_reaches_the_cli(monkeypatch, which):
    rt = _runtime(monkeypatch, which)

    async def owner(agent, run):
        return "owner", True, "person", None
    monkeypatch.setattr(turn_scope, "fetch_turn", owner)
    with pytest.raises(Exception) as exc:
        asyncio.run(rt.execute_headless(prompt="run make", execution_id="exec-1"))
    assert not isinstance(exc.value, HTTPException) or exc.value.status_code != 403
