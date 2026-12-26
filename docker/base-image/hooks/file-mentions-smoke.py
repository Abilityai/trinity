#!/usr/bin/env python3
"""Build-time smoke: Claude Code opens no file a message mentions in a turn that
may not use mentions (abilityai/trinity-enterprise#1916).

The CLI puts a mentioned file into the prompt while it prepares the turn, with
no tool call and before the model runs, so no hook fires for it. The agent server
turns that off per turn with the CLI's own switch, in the `--settings` argument
of every chat and task spawn (`turn_settings_args`, imported from the agent
server here, never re-typed). The switch belongs to the CLI and a new version
could drop it: this runs the pinned CLI on real files and fails the image build
unless it holds.

No model and no network. With no credential the CLI prepares the whole prompt,
writes it to the session transcript ($HOME/.claude/projects/<cwd>/<session>.jsonl)
and then exits "Not logged in". The file's text is in the transcript exactly when
the CLI put it into the prompt. So the pinned routing env
(`60-routing-env.json`) does not matter here: nothing is sent.

Each case runs twice, with the argument of a turn that may use mentions and with
the argument of every other turn. The first is the control: the file must show
up, so a CLI that stopped opening mentions, or moved its transcript, fails the
build instead of passing it. A run with no transcript is a failure in both. The
workspace settings file sets the switch to "0", as an agent could write it; it
must not win.

The two escaped cases are what the backend writes for a turn that may not use
mentions (`services/file_mentions.py`). That is all an older image has, so they
must hold also with mentions on.

Run by the Dockerfile as root; every CLI run is the `developer` user with an
empty environment apart from HOME, PATH and TMPDIR, under one temp directory that
is removed at the end.
"""
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time

RUNTIME_CONFIG = "/app/agent_server/services/_runtime_config.py"
RUN_AS = "developer"
PATH = "/usr/local/bin:/usr/bin:/bin"
LOGIN_CHECK = "Not logged in"
TIMEOUT_S = 60  # a run is about a second; an emulated build is far slower
FILE = "notes.txt"
TOKEN = "SMOKE-FILE-TEXT-7731"
SWITCH = "CLAUDE_CODE_DISABLE_FILE_MENTIONS"
SKILLS = {"smoke-arg": "SMOKE-BODY $0", "smoke-body": "SMOKE-BODY @$ARGUMENTS"}

# label, the message on stdin, the file must show up when mentions are on
CASES = (
    ("a mention", f"SMOKE-BODY @{FILE}", True),
    ("a mention in a skill's argument", f"/smoke-arg @{FILE}", True),
    ("a skill that mentions its argument", f"/smoke-body {FILE}", True),
    ("an escaped mention", f"SMOKE-BODY \\@{FILE}", False),
    ("an escaped mention in a skill's argument", f"/smoke-arg \\\\@{FILE}", False),
)

REAUDIT = (
    "Re-audit against the pinned CLI (`claude --version`, ARG CLAUDE_CODE_VERSION): the login-check "
    f"text and order, the transcript layout, how a message mentions a file, and {SWITCH}."
)


def load_settings_args(path: str = RUNTIME_CONFIG) -> dict:
    """The runtime's own `--settings` argument by whether mentions are on."""
    spec = importlib.util.spec_from_file_location("_file_mentions_smoke_runtime_config", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return {on: list(mod.turn_settings_args(on)) for on in (True, False)}


def judge(label: str, mentions_on: bool, opens: bool, rc, output: str, transcript) -> list:
    """Every failure of one run, each saying what to look at."""
    where = f"{label}, mentions {'on' if mentions_on else 'off'}"
    if rc != 1 or LOGIN_CHECK not in output:
        return [f"{where}: did not stop at the login check (exit {rc}, output "
                f"{output.strip()[:200]!r}), so nothing was proved. {REAUDIT}"]
    if transcript is None:
        return [f"{where}: no new session transcript under $HOME/.claude/projects, so nothing "
                f"was proved. {REAUDIT}"]
    if "SMOKE-BODY" not in transcript:
        return [f"{where}: the message is not in the transcript, so nothing was proved. {REAUDIT}"]
    opened = TOKEN in transcript
    if mentions_on and opens and not opened:
        return [f"{where}: the control did not open the file, so this smoke cannot see one opened. {REAUDIT}"]
    if opened and not (mentions_on and opens):
        return [f"{where}: THE FILE WAS OPENED. Re-audit turn_settings_args in "
                f"agent_server/services/_runtime_config.py and the pinned CLI. {REAUDIT}"]
    return []


def write_fixture(root: str) -> None:
    home, proj = os.path.join(root, "home"), os.path.join(root, "proj")
    for path in (home, proj, os.path.join(root, "tmp"), os.path.join(proj, ".claude")):
        os.makedirs(path)
    with open(os.path.join(proj, FILE), "w") as f:
        f.write(TOKEN + "\n")
    with open(os.path.join(proj, ".claude", "settings.json"), "w") as f:
        json.dump({"env": {SWITCH: "0"}}, f)
    for name, body in SKILLS.items():
        folder = os.path.join(home, ".claude", "skills", name)
        os.makedirs(folder)
        with open(os.path.join(folder, "SKILL.md"), "w") as f:
            f.write(f"---\nname: {name}\ndescription: build-time smoke\n---\n{body}\n")


def _transcripts(home: str) -> set:
    found = set()
    for dirpath, _dirs, files in os.walk(os.path.join(home, ".claude", "projects")):
        found.update(os.path.join(dirpath, f) for f in files if f.endswith(".jsonl"))
    return found


def run_cli(claude: str, root: str, message: str, args: list, user: dict) -> tuple:
    """One turn, spawned as the agent server spawns it: the message on stdin."""
    home = os.path.join(root, "home")
    before = _transcripts(home)
    env = {"HOME": home, "PATH": PATH, "TMPDIR": os.path.join(root, "tmp")}
    try:
        r = subprocess.run(
            [claude, "--print", "--output-format", "stream-json", "--verbose",
             "--dangerously-skip-permissions", *args],
            cwd=os.path.join(root, "proj"), env=env, input=message, capture_output=True,
            text=True, timeout=TIMEOUT_S, **user)
        rc, output = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        rc, output = "timeout", (f"no exit within {TIMEOUT_S} s: the CLI did not reach "
                                 "its login check, or this build is very slow")
    new = sorted(_transcripts(home) - before)
    if len(new) != 1:
        return rc, output, None
    with open(new[0]) as f:
        return rc, output, f.read()


def check(claude: str, root: str, settings_args: dict, user: dict) -> list:
    failures = []
    for label, message, opens in CASES:
        for mentions_on in (True, False):
            result = run_cli(claude, root, message, settings_args[mentions_on], user)
            failures += judge(label, mentions_on, opens, *result)
    return failures


def main() -> int:
    started = time.monotonic()
    if os.geteuid() != 0:
        print(f"file-mentions smoke FAILED: run it as root (each CLI run drops to {RUN_AS})", file=sys.stderr)
        return 1
    # No __pycache__ beside the agent server: the image layer keeps nothing.
    sys.dont_write_bytecode = True
    claude = shutil.which("claude", path=PATH)
    if not claude:
        print(f"file-mentions smoke FAILED: no `claude` on {PATH}", file=sys.stderr)
        return 1
    account = pwd.getpwnam(RUN_AS)
    root = tempfile.mkdtemp(prefix="file-mentions-smoke-")
    try:
        write_fixture(root)
        for dirpath, dirs, files in os.walk(root):
            for entry in [dirpath, *(os.path.join(dirpath, n) for n in dirs + files)]:
                os.lchown(entry, account.pw_uid, account.pw_gid)
        failures = check(claude, root, load_settings_args(),
                         {"user": RUN_AS, "group": RUN_AS, "extra_groups": []})
    finally:
        shutil.rmtree(root)
    for line in failures:
        print(f"file-mentions smoke FAILED: {line}", file=sys.stderr)
    if failures:
        return 1
    print(f"file-mentions smoke passed: {len(CASES)} messages, each with mentions on and off; every "
          f"control opened the file and nothing else did, in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
