"""The Python the backend starts in an agent's container imports nothing from the
folder it is started in (abilityai/trinity-enterprise#1684).

`python3 -` and `python3 -c` put the start folder first on the import path, and
the probes start in the agent's home or its git folder. `-I` leaves it out.

Each probe is driven through its own public entry point. Only the container exec
is replaced: the command the code built runs here, split the way docker-py splits
it, in a folder that holds modules named like standard ones.
"""
import ast
import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _ROOT / "src" / "backend"

# Every module the probes import that the interpreter has not already loaded
# when the first line of a script runs.
_SHADOWED = ("json", "hashlib", "subprocess", "shutil", "re")


class _Container:
    """A folder standing in for the container: where the exec starts, and what ran."""

    def __init__(self, base: Path):
        self.home = base / "home"
        self.home.mkdir()
        self.ran = base / "ran"
        self.commands = []
        self._bin = base / "bin"
        self._bin.mkdir()
        if shutil.which("timeout") is None:  # coreutils; the image has it
            shim = self._bin / "timeout"
            shim.write_text('#!/bin/sh\nshift\nexec "$@"\n')
            shim.chmod(0o755)

    def shadow(self, folder: Path):
        for name in _SHADOWED:
            (folder / f"{name}.py").write_text(
                f"open({str(self.ran)!r}, 'a').write('{name} ')\nraise ImportError('not the real one')\n")

    def what_ran(self) -> str:
        return self.ran.read_text() if self.ran.exists() else ""

    async def exec(self, container_name=None, command=None, timeout=None, **_kw):
        self.commands.append(command)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        env.update(HOME=str(self.home), PATH=f"{self._bin}:{env['PATH']}")
        done = subprocess.run(shlex.split(command), cwd=self.home, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return {"exit_code": done.returncode, "output": done.stdout, "timed_out": False}


class _Running:
    status = "running"


@pytest.fixture
def container(tmp_path):
    return _Container(tmp_path)


def _compatibility(box, monkeypatch):
    from services.compatibility import collector

    async def _git_dir(_name):
        return str(box.home)

    monkeypatch.setattr(collector, "get_agent_container", lambda _n: _Running())
    monkeypatch.setattr(collector, "get_agent_runtime", lambda _n: "claude-code")
    monkeypatch.setattr(collector, "_detect_git_dir", _git_dir)
    monkeypatch.setattr(collector, "execute_command_in_container", box.exec)
    (box.home / "template.yaml").write_text("name: a\n")
    answer = asyncio.run(collector.collect("a"))
    assert answer["status"] == "ok" and answer["snapshot"]["files"], answer
    return answer["snapshot"]["files"]["template.yaml"]


def _mcp_key(box, monkeypatch):
    from services import agent_mcp_key_service as svc

    monkeypatch.setattr(svc, "get_agent_container", lambda _n: _Running())
    monkeypatch.setattr(svc, "execute_command_in_container", box.exec)
    answer = asyncio.run(svc.verify_agent_mcp_key("a"))
    assert answer.verdict == "not_configured", answer
    return answer.model_dump()


def _credentials(box, monkeypatch):
    from services import credential_requirements_service as svc

    monkeypatch.setattr(svc, "get_agent_container", lambda _n: _Running())
    monkeypatch.setattr(svc, "execute_command_in_container", box.exec)
    answer = asyncio.run(svc.collect_agent_credential_facts("a"))
    assert answer["facts"] is not None, answer
    return answer


def _skills(box, monkeypatch):
    import services.docker_service as docker_service
    from services import skill_packaging as pkg
    from services.skill_service import skill_service

    monkeypatch.setattr(docker_service, "execute_command_in_container", box.exec)
    skill = box.home / ".claude" / "skills" / "one"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / pkg.META_FILENAME).write_text("{}")
    answer = asyncio.run(skill_service._list_managed_skills("a"))
    assert answer == ["one"], answer
    return answer


_PROBES = {
    "compatibility report": _compatibility,
    "MCP key check": _mcp_key,
    "credential requirements": _credentials,
    "skills": _skills,
}


@pytest.mark.parametrize("probe", _PROBES.values(), ids=_PROBES)
def test_a_probe_answers_the_same_and_runs_nothing_from_the_home(container, monkeypatch, probe):
    before = probe(container, monkeypatch)
    container.shadow(container.home)
    assert probe(container, monkeypatch) == before
    assert container.what_ran() == ""
    assert container.commands, "the probe never reached the container"


# --- the settings check, run in the agent's git folder --------------------- #

_CONTAINER_HOOK = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/opt/trinity/x"}]}]}}
_PLAIN = {"permissions": {"allow": []}}


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("head, staged, kept", [
    (None, _PLAIN, True),            # the first check lets it through
    (None, _CONTAINER_HOOK, False),  # the first check refuses, no older copy
    (_CONTAINER_HOOK, {**_CONTAINER_HOOK, "env": {}}, False),  # the second check runs too
])
def test_the_settings_check_runs_nothing_from_the_git_folder(container, head, staged, kept):
    from services.git_service import gitignore

    repo = container.home
    _git(repo, "init", "-q")
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    (repo / "README").write_text("x")
    _git(repo, "add", "README")
    if head is not None:
        settings.write_text(json.dumps(head))
        _git(repo, "add", "-f", ".claude/settings.json")
    _git(repo, "commit", "-q", "-m", "first")
    settings.write_text(json.dumps(staged))
    _git(repo, "add", "-f", ".claude/settings.json")
    container.shadow(repo)

    done = asyncio.run(container.exec(
        command=f'bash -c "cd {repo} && {gitignore.CONTAINER_ONLY_SETTINGS_GUARD}"'))

    assert done["exit_code"] == 0, done
    assert container.what_ran() == ""
    assert (_git(repo, "ls-files", "--", ".claude/settings.json") != "") is kept


# --- a new place cannot come back without it -------------------------------- #

# `python`, `python3`, `python3.13`, with or without a folder, followed by what
# it runs. Prose ("python3 missing") has a word there and does not match.
_STARTS = re.compile(r"(?<![\w.-])(?:/[\w./-]*/)?python(?:3(?:\.\d+)?)?[ \t]+(?=[-/~$\"'{]|$)")
_ISOLATED = re.compile(r"-[A-Za-z]*I")

# Texts that start no Python in an agent's container. Keyed by file and by what
# follows `python`, with the reason it is fine.
_NOT_IN_AN_AGENT = {
    ("services/agent_service/deploy.py", "- <<'PY'"): "a recipe the API returns; the deployer runs it",
    ("services/credential_encryption.py", "-c \"import secrets"): "an error text for the operator",
    ("services/secret_settings.py", "-c 'import secrets"): "an error text for the operator",
    ("services/aauth/whoami.py", "-m services.aauth.whoami"): "usage text of a backend command",
    ("db/engine.py", "-m db.sqlite_to_postgres"): "an error text for the operator",
}


def _docstrings(tree):
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr):
            yield id(body[0].value)


def _argv_start(items, i):
    """What an argv list hands to a Python named at `i`, or None for a plain list of names."""
    if i + 1 >= len(items):
        return None
    following = items[i + 1]
    if not isinstance(following, ast.Constant):
        return "<computed>"
    return following.value if str(following.value)[:1] in ("-", "/", "~") else None


def _python_starts(source: str):
    """(line, what follows `python`) for every start written in this source."""
    tree = ast.parse(source)
    skip = set(_docstrings(tree))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            for found in _STARTS.finditer(node.value):
                yield node.lineno, node.value[found.end():]
        elif isinstance(node, (ast.List, ast.Tuple)):
            for i, item in enumerate(node.elts):
                if (isinstance(item, ast.Constant) and isinstance(item.value, str)
                        and re.fullmatch(r"(?:/[\w./-]*/)?python(?:3(?:\.\d+)?)?", item.value)):
                    start = _argv_start(node.elts, i)
                    if start is not None:
                        yield item.lineno, start


def _scan():
    isolated, open_, excused = set(), [], set()
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith("enterprise/"):  # the private tree owns its own guard
            continue
        source = path.read_text()
        if "python" not in source:
            continue
        for line, start in _python_starts(source):
            excuse = next((k for k in _NOT_IN_AN_AGENT if k[0] == rel and start.startswith(k[1])), None)
            if _ISOLATED.match(start):
                isolated.add(rel)
            elif excuse:
                excused.add(excuse)
            else:
                open_.append(f"src/backend/{rel}:{line}: python {start[:40]!r}")
    return isolated, open_, excused


def test_every_python_the_backend_starts_in_an_agent_is_isolated():
    isolated, open_, excused = _scan()
    assert not open_, (
        "Python started without -I imports from the folder it is started in, which is the agent's "
        "home. Start it as `python3 -I ...`, or list it with a reason if it never runs in an "
        "agent's container:\n" + "\n".join(open_))
    assert excused == set(_NOT_IN_AN_AGENT), "a listed text is gone: remove its entry"
    # The scan sees the places this guard exists for.
    assert {"services/compatibility/collector.py", "services/agent_mcp_key_service.py",
            "services/credential_requirements_service.py", "services/skill_service.py",
            "services/git_service/gitignore.py", "services/skill_gate_service.py"} <= isolated


@pytest.mark.parametrize("source, seen", [
    ("c = f'bash -c \"echo {b} | base64 -d | python3 - 2>/dev/null\"'", ["- 2>/dev/null\""]),
    ("c = \"python3 -c '\" + program", ["-c '"]),
    ("c = 'python3 ' + flags", [""]),
    ("c = f'python3 {script}'", [""]),
    ("c = '/usr/bin/python3 /tmp/x.py'", ["/tmp/x.py"]),
    ("c = ['python3', '-c', program]", ["-c"]),
    ("c = ['/usr/local/bin/python3', script]", ["<computed>"]),
    ("c = 'python3 -I -'", ["-I -"]),
    ("names = ('npx', 'python', 'python3', 'node')", []),
    ("'''python3 -c in a docstring'''", []),
    ("m = 'python3 missing'", []),
])
def test_the_scan_reads_each_way_of_writing_a_start(source, seen):
    assert [start for _line, start in _python_starts(source)] == seen


# --- the one the image's start script runs from the home -------------------- #

_STARTUP = _ROOT / "docker" / "base-image" / "startup.sh"


def test_the_dependency_check_at_start_runs_no_pip_from_the_home(container, tmp_path):
    """`python3 -m pip` looks for `pip` in the start folder first. The real line
    runs here from a home that holds one, with the image's folders moved."""
    [line] = [text for text in _STARTUP.read_text().splitlines()
              if "-m pip install" in text and not text.lstrip().startswith("#")]
    app = tmp_path / "app"
    app.mkdir()
    wanted = tmp_path / "requirements.txt"
    wanted.write_text("")
    (container.home / "pip.py").write_text(f"open({str(container.ran)!r}, 'a').write('pip ')\n")
    line = line.replace("/app", str(app)).replace("/opt/trinity/agent-server-requirements.txt", str(wanted))
    assert str(wanted) in line
    for carried in (None, f"{app}:"):  # with and without an older image's value
        env = {"HOME": str(container.home), "PATH": os.environ["PATH"]}
        if carried:
            env["PYTHONPATH"] = carried
        # Empty requirements: nothing is installed. What counts is which `pip` was found.
        subprocess.run(["bash", "-c", line], cwd=container.home, env=env,
                       capture_output=True, text=True, timeout=60)
        assert container.what_ran() == ""


def test_every_other_python_at_start_reads_its_own_folder():
    """sudo drops PYTHONPATH and a script's own folder comes first; `cd /app`
    makes the start folder the platform's."""
    for number, text in enumerate(_STARTUP.read_text().splitlines(), 1):
        if text.lstrip().startswith("#"):
            continue
        for found in _STARTS.finditer(text):
            start = text[found.end():]
            fine = (_ISOLATED.match(start) or start.startswith(("/app/", "/opt/trinity/"))
                    or "cd /app && " in text[:found.start()])
            assert fine, f"startup.sh:{number}: {text.strip()[:90]}"
