#!/usr/bin/env python3
"""Build-time smoke: a skill's or a command's shell line does not run
(abilityai/trinity-enterprise#1494).

Claude Code runs a `!`cmd`` line or a ```! block in a skill or custom command
while it loads it, before the model sees the text, and no hook fires for it
(abilityai/trinity-enterprise#1492). The image turns that off twice: the
root-owned drop-in DROP_IN, and the argv tail every chat and task spawn adds
(`SKILL_SHELL_OFF_ARGS`, imported from the agent server here, never re-typed).
This runs the pinned CLI on real files and fails the image build unless every
shell line is replaced by PLACEHOLDER.

With no credential the CLI expands a typed `/name`, runs or replaces its shell
lines, and then exits "Not logged in" in well under a second, with no network:
no model is involved. The expanded text is read from the session transcript
($HOME/.claude/projects/<cwd>/<session>.jsonl).

Three files (a project skill and a project command, each with an inline line
and a fenced block, and a user command whose first line is a shell line with no
front matter), each run four ways:

- the drop-in alone (the image as built);
- the drop-in and the runtime's argv tail;
- the argv tail alone, with the drop-in moved aside (the state the CLI is in
  when it skips the managed files);
- neither: the positive control, where every line must run. It proves the
  check can see a line run, so the other three cannot pass because the CLI
  stopped expanding or wrote its transcript somewhere else.

Run by the Dockerfile as root; every CLI run is the `developer` user (the user
every turn runs as) with an empty environment apart from HOME, PATH and
TMPDIR, all under one temp directory that is removed at the end. The drop-in
is renamed aside and back in place (same filesystem, so owner, mode and
content are kept), and the step fails unless it is back byte for byte as
root:root 0444. A failed step leaves no image.
"""
import importlib.util
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import time

DROP_IN = "/etc/claude-code/managed-settings.d/55-skill-shell.json"
# Outside managed-settings.d, so the CLI cannot read it while it is aside.
ASIDE = "/etc/claude-code/.55-skill-shell.json.smoke-aside"
RUNTIME_CONFIG = "/app/agent_server/services/_runtime_config.py"
RUN_AS = "developer"
PATH = "/usr/local/bin:/usr/bin:/bin"
PLACEHOLDER = "[shell command execution disabled by policy]"
LOGIN_CHECK = "Not logged in"
TIMEOUT_S = 30
# A line's output carries `42`; its source text carries `$((6*7))`, so the token
# can only appear in a transcript if the line ran.
RAN = "SMOKE-RAN-42-"

# name, scope, kind, the tags of its shell lines
FIXTURES = (
    ("smoke-skill", "project", "skill", ("SKILL-INLINE", "SKILL-FENCED")),
    ("smoke-cmd", "project", "command", ("CMD-INLINE", "CMD-FENCED")),
    ("smoke-first", "user", "command", ("FIRST-LINE",)),
)

# label, drop-in in place, pass the runtime argv tail, lines expected to run
MODES = (
    ("drop-in", True, False, False),
    ("drop-in + runtime argv", True, True, False),
    ("runtime argv alone", False, True, False),
    ("control", False, False, True),
)

REAUDIT = (
    "Re-audit against the pinned CLI (`claude --version`, ARG CLAUDE_CODE_VERSION): "
    "the login-check text and order, the placeholder text "
    f"`{PLACEHOLDER}`, and the transcript layout ($HOME/.claude/projects/<cwd>/"
    "<session>.jsonl: a user record holding <command-name>, then the expanded text)."
)


def load_off_args(path: str = RUNTIME_CONFIG) -> list:
    spec = importlib.util.spec_from_file_location("_skill_shell_smoke_runtime_config", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return list(mod.SKILL_SHELL_OFF_ARGS)


def fixture_text(name: str, kind: str, tags: tuple, markers: str) -> str:
    def line(tag: str) -> str:
        return f"touch {markers}/{tag} && echo SMOKE-RAN-$((6*7))-{tag}"

    body = f"SMOKE-BODY-{name}"
    if len(tags) == 1:
        # The shell line is the file's first line: no front matter.
        return f"!`{line(tags[0])}`\n\n{body}\n"
    head = f"---\ndescription: build-time smoke {kind}\n---\n" if kind == "skill" else ""
    return (f"{head}{body}\n\nInline: !`{line(tags[0])}`\n\n"
            f"```!\n{line(tags[1])}\n```\n")


def fixture_path(root: str, name: str, scope: str, kind: str) -> str:
    base = os.path.join(root, "home" if scope == "user" else "proj", ".claude")
    if kind == "skill":
        return os.path.join(base, "skills", name, "SKILL.md")
    return os.path.join(base, "commands", f"{name}.md")


def expanded_texts(jsonl: str) -> list:
    """The text of every user record after the one naming the command."""
    texts = []
    for raw in jsonl.splitlines():
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "user":
            continue
        content = (rec.get("message") or {}).get("content")
        parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
        for part in parts:
            text = part.get("text") if isinstance(part, dict) else None
            if isinstance(text, str) and "<command-name>" not in text:
                texts.append(text)
    return texts


def judge(label: str, name: str, tags: tuple, expect_run: bool, rc, output: str,
          transcript: str, markers_seen: list) -> list:
    """Every failure of one run, each saying what to look at."""
    where = f"{label}, /{name}"
    failures = []
    if rc != 1 or LOGIN_CHECK not in output:
        failures.append(
            f"{where}: did not stop at the login check (exit {rc}, output {output.strip()[:200]!r}), "
            f"so a model may have been involved or the CLI changed. {REAUDIT}")
    if transcript is None:
        failures.append(f"{where}: no new session transcript under $HOME/.claude/projects. {REAUDIT}")
        return failures
    texts = expanded_texts(transcript)
    body = "\n".join(t for t in texts if f"SMOKE-BODY-{name}" in t)
    if not body:
        failures.append(f"{where}: the expanded text is not in the transcript. {REAUDIT}")
        return failures
    if expect_run:
        missing = [t for t in tags if t not in markers_seen or RAN + t not in body]
        if missing or PLACEHOLDER in body:
            failures.append(
                f"{where}: the control did not run {missing or 'every line'} (placeholders "
                f"{body.count(PLACEHOLDER)}), so this smoke cannot see a line run. {REAUDIT}")
        return failures
    if markers_seen or RAN in transcript or RAN in output:
        failures.append(
            f"{where}: A SHELL LINE RAN (markers {sorted(markers_seen)}). The skill-shell "
            "setting did not hold: re-audit the drop-in 55-skill-shell.json, "
            "SKILL_SHELL_OFF_ARGS in agent_server/services/_runtime_config.py and the pinned CLI.")
    if body.count(PLACEHOLDER) != len(tags):
        failures.append(
            f"{where}: {body.count(PLACEHOLDER)} placeholders for {len(tags)} shell lines. {REAUDIT}")
    return failures


def _transcripts(home: str) -> set:
    found = set()
    for dirpath, _dirs, files in os.walk(os.path.join(home, ".claude", "projects")):
        found.update(os.path.join(dirpath, f) for f in files if f.endswith(".jsonl"))
    return found


def _chown_tree(top: str, uid: int, gid: int) -> None:
    for dirpath, dirs, files in os.walk(top):
        for entry in [dirpath, *(os.path.join(dirpath, n) for n in dirs + files)]:
            os.lchown(entry, uid, gid)


def _run(claude: str, root: str, name: str, args: list) -> tuple:
    home, markers = os.path.join(root, "home"), os.path.join(root, "markers")
    before = _transcripts(home)
    for entry in os.listdir(markers):
        os.remove(os.path.join(markers, entry))
    env = {"HOME": home, "PATH": PATH, "TMPDIR": os.path.join(root, "tmp")}
    try:
        r = subprocess.run([claude, "-p", f"/{name}", "--dangerously-skip-permissions", *args],
                           cwd=os.path.join(root, "proj"), env=env, user=RUN_AS, group=RUN_AS,
                           extra_groups=[], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=TIMEOUT_S)
        rc, output = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        rc, output = "timeout", (f"no exit within {TIMEOUT_S} s: the CLI may be trying the "
                                 "network before the login check (an offline build stops here)")
    new = sorted(_transcripts(home) - before)
    transcript = None
    if len(new) == 1:
        with open(new[0]) as f:
            transcript = f.read()
    return rc, output, transcript, sorted(os.listdir(markers))


def _snapshot(path: str) -> tuple:
    st = os.lstat(path)
    with open(path, "rb") as f:
        return f.read(), st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), stat.S_ISREG(st.st_mode)


def main() -> int:
    started = time.monotonic()
    if os.geteuid() != 0:
        print("skill-shell smoke FAILED — run it as root (each CLI run drops to "
              f"{RUN_AS}; the control moves the root-owned drop-in aside)", file=sys.stderr)
        return 1
    # No __pycache__ beside the agent server: the image layer keeps nothing.
    sys.dont_write_bytecode = True
    off_args = load_off_args()
    claude = shutil.which("claude", path=PATH)
    if not claude:
        print(f"skill-shell smoke FAILED — no `claude` on {PATH}", file=sys.stderr)
        return 1
    user = pwd.getpwnam(RUN_AS)
    shipped = _snapshot(DROP_IN)
    if shipped[1:] != (0, 0, 0o444, True):
        print(f"skill-shell smoke FAILED — {DROP_IN} is not a root:root 0444 file before the run",
              file=sys.stderr)
        return 1
    root = tempfile.mkdtemp(prefix="skill-shell-smoke-")
    failures = []
    runs = 0
    try:
        for sub in ("home", "proj", "markers", "tmp"):
            os.makedirs(os.path.join(root, sub))
        for name, scope, kind, tags in FIXTURES:
            path = fixture_path(root, name, scope, kind)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(fixture_text(name, kind, tags, os.path.join(root, "markers")))
        _chown_tree(root, user.pw_uid, user.pw_gid)
        for label, drop_in, with_args, expect_run in MODES:
            if not drop_in:
                os.rename(DROP_IN, ASIDE)
            try:
                for name, _scope, _kind, tags in FIXTURES:
                    rc, output, transcript, seen = _run(claude, root, name,
                                                        off_args if with_args else [])
                    runs += 1
                    failures += judge(label, name, tags, expect_run, rc, output, transcript, seen)
            finally:
                if not drop_in:
                    os.rename(ASIDE, DROP_IN)
        if not off_args:
            failures.append("SKILL_SHELL_OFF_ARGS is empty: the runtime adds no argv tail. "
                            "Re-audit agent_server/services/_runtime_config.py.")
    finally:
        shutil.rmtree(root)
    if os.path.lexists(ASIDE) or not os.path.lexists(DROP_IN) or _snapshot(DROP_IN) != shipped:
        failures.append(f"{DROP_IN} is not back exactly as shipped (content, root:root, 0444)")
    for line in failures:
        print(f"skill-shell smoke FAILED — {line}", file=sys.stderr)
    if failures:
        return 1
    print(f"skill-shell smoke passed: {runs} runs ({len(FIXTURES)} files x {len(MODES)} ways: "
          f"{'; '.join(m[0] for m in MODES)}), no line ran except in the control, "
          f"in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
