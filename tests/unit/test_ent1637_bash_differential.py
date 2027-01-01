"""An accepted line makes bash run one program with the words the guard read
(trinity-enterprise#1637).

`command_allow_list.check` reads a command line with its own small reader. This
test holds that reader to real bash: thousands of lines built from a hostile
alphabet go through the check, and every line it ACCEPTS is run the way Claude
Code runs a `Bash` tool line (read from 2.1.322 on an agent, 2026-12-15):

    /bin/bash -c "source <snapshot> 2>/dev/null || true && shopt -u extglob
        2>/dev/null || true && eval '<the line>' < /dev/null && pwd -P >| <file>"

The allowed program records its arguments, its environment and its working
folder. For each accepted line: exactly one program ran, its words are the
words the guard read, its environment is the plain call's, and no canary file
exists (every operator in the alphabet would create one).

Nothing is asserted about refused lines: refusing a safe line costs a retry,
accepting an unsafe one costs the agent.
"""
from __future__ import annotations

import importlib.util
import os
import random
import shlex
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_MODULE = _REPO / "docker/base-image/hooks/command_allow_list.py"
_BASH = "/bin/bash"

LINES = 1500
SEED = 1637

RECORDER = """#!/bin/sh
printf 'RUN\\n' >> "$ACL_OUT/runs"
printf '%s\\0' "$0" "$@" > "$ACL_OUT/argv"
export -p > "$ACL_OUT/env"
pwd -P > "$ACL_OUT/pwd"
"""

SAFE = list("abcXYZ019_@%+:,./=-")
HOSTILE = list(";&|<>(){}*?[]~#!=+$`\\'\" \t\n") + [
    " ", "é", "\x01", "$(touch CANARY)", "`touch CANARY`", ";touch CANARY", "&& touch CANARY",
    "|| touch CANARY", "| touch CANARY", "& touch CANARY", ">CANARY", "> CANARY", "<(touch CANARY)",
    "\ntouch CANARY", "X+=", "CANARYVAR=1 ", "{a,b}", "!!", "!x", "$HOME", "${IFS}", "--opt=1", "-x",
    "2>&1", "<<< x", "$'a'", "~+", "=ls",
]
PREFIXES = ["X+=/../", "CANARYVAR=1 ", "cd resources && ", "command ", "exec ", "! ", "{ ", "( ", "time ",
            "A=1 B+=2 ", "eval ", ". ", "source ", "\\", "'' ", "\"\"", "=", "+=", "X=", "X+="]
MUST_ACCEPT = [
    'resources/search/run.sh "it\'s a draft; or a copy" --mode wide --json --full',
    "resources/search/run.sh 'say \"hi\" & more' a=b x@y 50%",
    'resources/search/run.sh "help!" "a!b" \'!!\' "!x y"',
    'resources/search/run.sh "(a) [b] {c,d} * ? ~ # < > | ; &" --k=v',
    'resources/search/run.sh "" \'\' "naïve café" "a b"',
]


def _load():
    spec = importlib.util.spec_from_file_location("_test1637_acl_diff", str(_MODULE))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


acl = _load()


def _piece(rng, pool):
    return "".join(rng.choice(pool) for _ in range(rng.randint(0, 6)))


def _argument(rng):
    kind = rng.random()
    mixed = SAFE * 3 + HOSTILE
    if kind < 0.3:
        return _piece(rng, SAFE) or "a"
    if kind < 0.4:
        return _piece(rng, SAFE) + rng.choice(HOSTILE) + _piece(rng, SAFE)
    if kind < 0.65:
        return "'" + _piece(rng, mixed) + "'"
    if kind < 0.9:
        return '"' + _piece(rng, mixed) + '"'
    return _piece(rng, SAFE) + '"' + _piece(rng, mixed) + '"' + "'" + _piece(rng, mixed) + "'"


def _programs(home: str):
    return ["resources/search/run.sh", f"{home}/resources/search/run.sh", "./resources/search/run.sh",
            "resources/search/../search/run.sh", "resources//search/run.sh", "run.sh", "/bin/echo"]


def _prefixed(home: str):
    """Every prefix on every spelling of the program, with arguments the reader
    takes: the lines where only the first-word rules stand between a prefix and bash."""
    for prefix in PREFIXES:
        for program in _programs(home):
            for tail in ("", " a", " 'b c' --k=v", " /bin/echo hi"):
                yield prefix + program + tail


def _lines(home: str):
    rng = random.Random(SEED)
    programs = _programs(home)
    for _ in range(LINES):
        kind = rng.random()
        body = rng.choice(programs) + "".join(
            rng.choice([" ", " ", "  "]) + _argument(rng) for _ in range(rng.randint(0, 4)))
        if kind < 0.6:
            yield body
        elif kind < 0.85:
            yield rng.choice(PREFIXES) + body
        else:
            yield _piece(rng, SAFE * 2 + HOSTILE + ["resources/search/run.sh "])


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = Path(os.path.realpath(tmp_path_factory.mktemp("acl-diff")))
    home, out = root / "home", root / "out"
    (home / "resources/search").mkdir(parents=True)
    out.mkdir()
    script = home / "resources/search/run.sh"
    script.write_text(RECORDER)
    script.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "ACL_OUT": str(out)}
    return str(home), out, env


def _run(line: str, home: str, out: Path, env: dict):
    """One line, the way Claude Code runs it. Returns (argv, env text, pwd, runs)."""
    for name in ("runs", "argv", "env", "pwd"):
        (out / name).unlink(missing_ok=True)
    wrapped = ("source /dev/null 2>/dev/null || true && shopt -u extglob 2>/dev/null || true && "
               f"eval {shlex.quote(line)} < /dev/null && pwd -P >| {shlex.quote(str(out / 'cwd'))}")
    subprocess.run([_BASH, "-c", wrapped], cwd=home, env=env, capture_output=True, timeout=20)
    read = lambda name: (out / name).read_bytes() if (out / name).exists() else b""  # noqa: E731
    argv = read("argv").decode("utf-8", "replace").split("\0")[:-1]
    kept = "\n".join(l for l in read("env").decode("utf-8", "replace").splitlines()
                     if not l.split("=", 1)[0].split()[-1] in ("_", "SHLVL", "PWD", "OLDPWD"))
    return argv, kept, read("pwd").decode().strip(), read("runs").count(b"RUN")


@pytest.mark.skipif(not os.path.exists(_BASH), reason="needs /bin/bash")
def test_every_accepted_line_runs_one_program_with_the_words_the_guard_read(world):
    home, out, env = world
    entry = {"program": "resources/search/run.sh", "script": None, "options": []}
    _, plain_env, _, _ = _run("resources/search/run.sh plain", home, out, env)
    assert plain_env, "the recorder did not run for a plain call"

    accepted = 0
    for line in MUST_ACCEPT + list(_prefixed(home)) + list(_lines(home)):
        verdict = acl.check(line, [entry], cwd=home, home=home)
        if line in MUST_ACCEPT:
            assert verdict.allowed, line
        if not verdict.allowed:
            continue
        accepted += 1
        words, _ = acl.read_line(line)
        argv, env_seen, pwd, runs = _run(line, home, out, env)
        assert not (Path(home) / "CANARY").exists(), f"a second command ran: {line!r}"
        assert runs == 1, f"{runs} programs ran: {line!r}"
        assert argv == words, f"bash passed other words: {line!r}"
        assert env_seen == plain_env, f"the environment changed: {line!r}"
        assert pwd == home, f"the working folder changed: {line!r}"
    assert accepted >= 300, f"only {accepted} lines were accepted: the generator proves too little"


@pytest.mark.skipif(not os.path.exists(_BASH), reason="needs /bin/bash")
def test_the_harness_sees_what_it_claims_to_see(world):
    """The wrapper really runs a second command, an assignment and a `cd` when a
    line holds one: the assertions above can fail."""
    home, out, env = world
    _run("resources/search/run.sh a; touch CANARY", home, out, env)
    assert (Path(home) / "CANARY").exists()
    (Path(home) / "CANARY").unlink()
    _, plain_env, _, _ = _run("resources/search/run.sh plain", home, out, env)
    _, changed, _, _ = _run("CANARYVAR=1 resources/search/run.sh a", home, out, env)
    assert changed != plain_env
    argv, _, _, _ = _run("X+=/../resources/search/run.sh /bin/echo hi", home, out, env)
    assert argv == []                 # the allowed program never ran: bash ran /bin/echo
    _, _, pwd, _ = _run("cd resources && search/run.sh a", home, out, env)
    assert pwd == f"{home}/resources"
