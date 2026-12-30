"""An OpenCode agent warns early about a skill it will refuse to run
(abilityai/trinity-enterprise#1382).

OpenCode runs a command's shell line (an exclamation mark directly before a
backtick-quoted command) before the model starts, with no tool call and so no
guardrail hook. Trinity refuses such a run before OpenCode starts
(`opencode_authority.check_sources`), but only when someone runs the skill. An
agent that already holds one is now also told about it before then:

- `GET /api/skills` marks each listed skill a run would refuse for that reason
  with `run_refusal: "shell_line"` (the Skills tab shows it on the card);
- `/health` carries `shell_line_commands`, how many of the agent's skills and
  commands hold one (a count only: `/health` is unauthenticated).

Both are OpenCode only and read the same text with the same rule as the
refusal, so the warning cannot drift from what is refused. Claude Code, Codex
and Gemini CLI list no `run_refusal` and their `/health` gains nothing.
Related flow: docs/memory/feature-flows/opencode-runtime.md
"""

import asyncio
import os
import threading
from pathlib import Path

import pytest

from agent_server.routers import info
from agent_server.routers import skills as skills_mod
from agent_server.services import opencode_authority, opencode_runtime
from agent_server.state import agent_state

pytestmark = pytest.mark.unit

SHELL = "!`"
# name -> (where, text). `where` is "skill" (.claude/skills/<name>/SKILL.md) or
# "command" (.claude/commands/<name>.md).
WORKSPACE = {
    "deploy": (
        "skill",
        "---\nname: deploy\ndescription: Ship it\n---\n\nRun "
        + SHELL
        + "git push` first.\n",
    ),
    "example": (
        "skill",
        "---\nname: example\n---\n\nWrite it as ! `cmd` to show an example.\n",
    ),
    "plain": ("skill", "---\nname: plain\n---\n\nSummarise the notes.\n"),
    # Front matter is not part of the text OpenCode runs.
    "described": (
        "skill",
        "---\nname: described\ndescription: uses "
        + SHELL
        + "date`\n---\n\nSay hello.\n",
    ),
    "legacy": ("command", "Report " + SHELL + "uptime`.\n"),
    # A placeholder between the mark and the backtick: a run with no arguments
    # fills it with nothing, which closes the gap into a shell line.
    "placeholder": (
        "skill",
        "---\nname: placeholder\n---\n\nRun !$ARGUMENTS`date` now.\n",
    ),
    "positional": ("command", "Report !$1`id` now.\n"),
    # Only arguments could make a shell line here: a run with none is not
    # refused, so nothing is warned.
    "argsonly": ("skill", "---\nname: argsonly\n---\n\nRun !$ARGUMENTS to check.\n"),
    # A skill wins a name clash with a command, so only the skill's text runs.
    "clash": ("command", "Old " + SHELL + "whoami`.\n"),
}
CLASH_SKILL = "---\nname: clash\n---\n\nNo shell here.\n"
REFUSED = {"deploy", "legacy", "placeholder", "positional"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    claude = tmp_path / ".claude"
    for name, (where, text) in WORKSPACE.items():
        if where == "skill":
            path = claude / "skills" / name / "SKILL.md"
        else:
            path = claude / "commands" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    clash = claude / "skills" / "clash" / "SKILL.md"
    clash.parent.mkdir(parents=True)
    clash.write_text(CLASH_SKILL, encoding="utf-8")
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(tmp_path))
    return tmp_path


def _refused_for_shell_line(home: Path, name: str) -> bool:
    """Does a run of `/name` with no arguments meet the shell-line refusal?"""
    commands = opencode_runtime.load_workspace_commands(str(home))
    try:
        opencode_authority.check_sources(
            {},
            home=str(home),
            command_name=name,
            command_template=commands[name]["template"],
            command_args="",
            platform_commands=commands,
        )
    except opencode_authority.OpenCodeConfigAuthorityError as exc:
        assert "shell line" in str(exc), exc
        return True
    return False


def test_the_warning_names_exactly_what_a_run_refuses(home):
    warned = set(opencode_runtime.shell_line_commands(str(home)))
    assert warned == REFUSED
    for name in opencode_runtime.load_workspace_commands(str(home)):
        assert _refused_for_shell_line(home, name) == (name in warned), name


def test_the_warning_is_about_a_run_with_no_arguments(home):
    """A run's own arguments can still bring a shell line the text alone does
    not hold; that run is refused when it starts, and nothing warns before."""
    assert "argsonly" not in opencode_runtime.shell_line_commands(str(home))
    commands = opencode_runtime.load_workspace_commands(str(home))
    refusal = opencode_authority.OpenCodeConfigAuthorityError
    with pytest.raises(refusal, match="shell line"):
        opencode_authority.check_sources(
            {},
            home=str(home),
            command_name="argsonly",
            command_template=commands["argsonly"]["template"],
            command_args="`id`",
            platform_commands=commands,
        )


def test_one_rule_decides_both(home, monkeypatch):
    """The warning and the refusal call one predicate: a change to it moves both."""
    monkeypatch.setattr(
        opencode_authority, "holds_shell_line", lambda text: "notes" in text
    )
    assert set(opencode_runtime.shell_line_commands(str(home))) == {"plain"}
    assert _refused_for_shell_line(home, "plain") is True
    assert _refused_for_shell_line(home, "deploy") is False


def _listing(monkeypatch, home, runtime):
    monkeypatch.setattr(agent_state, "agent_runtime", runtime)
    monkeypatch.setattr(
        skills_mod,
        "scan_skills_directory",
        lambda d, real=skills_mod.scan_skills_directory: real(
            home / ".claude" / "skills"
        ),
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/developer")))
    return {s.dir: s for s in asyncio.run(skills_mod.list_skills()).skills}


def test_on_opencode_the_listing_marks_the_skills_a_run_refuses(home, monkeypatch):
    listed = _listing(monkeypatch, home, "opencode")
    assert set(listed) == {
        "deploy",
        "example",
        "plain",
        "described",
        "clash",
        "placeholder",
        "argsonly",
    }
    assert {d for d, s in listed.items() if s.run_refusal} == {"deploy", "placeholder"}
    assert listed["deploy"].run_refusal == "shell_line"


@pytest.mark.parametrize(
    "runtime", ["claude-code", "claude", "codex", "gemini-cli", "gemini", ""]
)
def test_other_runtimes_list_no_refusal(home, monkeypatch, runtime):
    listed = _listing(monkeypatch, home, runtime)
    assert listed and all(s.run_refusal is None for s in listed.values())


def test_a_listing_that_cannot_be_checked_still_lists(home, monkeypatch):
    def broken(home=None):
        raise OSError("unreadable")

    monkeypatch.setattr(opencode_runtime, "shell_line_commands", broken)
    listed = _listing(monkeypatch, home, "opencode")
    assert set(listed) and all(s.run_refusal is None for s in listed.values())


@pytest.fixture
def opencode_health(monkeypatch):
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    monkeypatch.setitem(opencode_runtime._guard_turn_state, "last", None)
    monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda paths=None: "ok")
    monkeypatch.setattr(opencode_runtime, "_shell_line_count_cache", {}, raising=False)


def test_on_opencode_health_counts_them(home, opencode_health):
    body = asyncio.run(info.health_check())
    assert body["shell_line_commands"] == len(REFUSED) == 4


def test_on_opencode_health_counts_none_as_zero(tmp_path, monkeypatch, opencode_health):
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(tmp_path))
    assert asyncio.run(info.health_check())["shell_line_commands"] == 0


def test_health_that_cannot_count_says_so_and_still_answers(
    home, monkeypatch, opencode_health
):
    def broken(home=None, checked=None):
        raise OSError("unreadable")

    monkeypatch.setattr(opencode_runtime, "shell_line_commands", broken)
    body = asyncio.run(info.health_check())
    assert body["status"] == "healthy" and body["shell_line_commands"] is None


def _counting_reads(monkeypatch) -> list:
    reads = []
    real = opencode_runtime._command_entry

    def reading(path, checked=None):
        reads.append(path)
        return real(path, checked)

    monkeypatch.setattr(opencode_runtime, "_command_entry", reading)
    return reads


def test_health_reads_the_files_again_only_when_one_changed(home, monkeypatch, opencode_health):
    """`/health` is polled and unauthenticated: a poll that finds every skill
    and command file as it was reads none of them again, and a changed file is
    read and counted on the next poll."""
    reads = _counting_reads(monkeypatch)
    assert asyncio.run(info.health_check())["shell_line_commands"] == 4
    assert reads
    reads.clear()
    assert asyncio.run(info.health_check())["shell_line_commands"] == 4
    assert reads == []
    (home / ".claude" / "skills" / "plain" / "SKILL.md").write_text(
        "---\nname: plain\n---\n\nSummarise the notes, then run " + SHELL + "date`.\n",
        encoding="utf-8",
    )
    assert asyncio.run(info.health_check())["shell_line_commands"] == 5
    assert reads


@pytest.mark.parametrize("shape", ["many files", "one large file"])
def test_health_past_its_bound_reads_nothing_and_says_it_cannot_count(
    tmp_path, monkeypatch, opencode_health, shape
):
    commands = tmp_path / ".claude" / "commands"
    commands.mkdir(parents=True)
    if shape == "many files":
        for i in range(2000):
            (commands / f"c{i}.md").write_text("Report " + SHELL + "uptime`.\n", encoding="utf-8")
    else:
        (commands / "big.md").write_text("Report " + SHELL + "uptime`.\n" + "x" * (16 << 20), encoding="utf-8")
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(tmp_path))
    reads = _counting_reads(monkeypatch)
    body = asyncio.run(info.health_check())
    assert body["status"] == "healthy" and body["shell_line_commands"] is None
    assert reads == []


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini-cli"])
def test_other_runtimes_health_gains_nothing(home, monkeypatch, runtime):
    monkeypatch.setattr(agent_state, "agent_runtime", runtime)
    assert "shell_line_commands" not in asyncio.run(info.health_check())


@pytest.mark.parametrize("linked", [False, True], ids=["fifo", "link to a fifo"])
def test_health_does_not_open_a_skill_file_that_is_not_a_regular_file(
    tmp_path, monkeypatch, opencode_health, linked
):
    """A `SKILL.md` that is a FIFO, or a link to one, has size 0 and would block
    the read on the polled, unauthenticated `/health`: the count is unknown and
    nothing is opened."""
    skill = tmp_path / ".claude" / "skills" / "piped"
    skill.mkdir(parents=True)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    if linked:
        (skill / "SKILL.md").symlink_to(fifo)
    else:
        os.mkfifo(skill / "SKILL.md")
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(tmp_path))
    reads = []
    # Recorded, never opened: a read of the FIFO would hang this test.
    monkeypatch.setattr(opencode_runtime, "_command_entry", lambda path, checked=None: reads.append(path))
    body = asyncio.run(info.health_check())
    assert body["status"] == "healthy" and body["shell_line_commands"] is None
    assert reads == []


def _swap_after_the_check(monkeypatch, path, swap):
    """Run `swap` right after `/health` has looked at `path`: between its check
    of the file and its read of it."""
    real = os.stat
    done = []

    def stat_then_swap(target, *args, **kwargs):
        found = real(target, *args, **kwargs)
        if target == str(path) and not done:
            done.append(target)
            swap()
        return found

    monkeypatch.setattr(os, "stat", stat_then_swap)
    return done


def _put_a_fifo_at(path):
    path.unlink()
    os.mkfifo(path)


def _answer_or_fail(call, fifo):
    """`call()`'s result; fails, and lets the blocked read go, if it hangs."""
    box = []
    worker = threading.Thread(target=lambda: box.append(call()), daemon=True)
    worker.start()
    worker.join(5)
    if worker.is_alive():
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(5)
        pytest.fail("blocked opening a FIFO")
    assert box, "the call raised"
    return box[0]


@pytest.mark.parametrize(
    "where", [("skills", "plain", "SKILL.md"), ("commands", "legacy.md")], ids=["skill", "command"]
)
def test_health_answers_when_a_file_becomes_a_fifo_after_its_check(
    home, monkeypatch, opencode_health, where
):
    """#5439: the check and the read are about the same file. One swapped for a
    FIFO in between cannot hold the agent server: the count is unknown, and the
    next poll with a regular file back in place counts again."""
    path = home.joinpath(".claude", *where)
    text = path.read_text(encoding="utf-8")
    swapped = _swap_after_the_check(monkeypatch, path, lambda: _put_a_fifo_at(path))
    body = _answer_or_fail(lambda: asyncio.run(info.health_check()), path)
    assert swapped
    assert body["status"] == "healthy" and body["shell_line_commands"] is None
    path.unlink()
    path.write_text(text, encoding="utf-8")
    assert asyncio.run(info.health_check())["shell_line_commands"] == 4


def test_health_does_not_count_from_a_file_it_did_not_check(home, monkeypatch, opencode_health):
    """A larger regular file put in place after the check is past the bound the
    check applied: it is not read into the count, and the next poll finds it."""
    path = home / ".claude" / "skills" / "plain" / "SKILL.md"
    big = "Report " + SHELL + "uptime`.\n" + "x" * opencode_runtime.SHELL_LINE_COUNT_MAX_BYTES

    def swap():
        path.unlink()
        path.write_text(big, encoding="utf-8")

    swapped = _swap_after_the_check(monkeypatch, path, swap)
    assert asyncio.run(info.health_check())["shell_line_commands"] is None
    assert swapped
    assert asyncio.run(info.health_check())["shell_line_commands"] is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of any mode")
def test_health_counts_the_rest_when_a_file_cannot_be_opened(home, opencode_health):
    """A file the agent server has no permission to read is no command of a
    turn either, so it is left out of the count, which stays known."""
    path = home / ".claude" / "skills" / "deploy" / "SKILL.md"
    path.chmod(0)
    try:
        assert asyncio.run(info.health_check())["shell_line_commands"] == 3
    finally:
        path.chmod(0o600)


def test_a_turn_does_not_read_a_command_from_a_fifo(home):
    """The turn's own command map uses the same read: a FIFO, waiting or with
    text in it, is no command, and the descriptor it was seen on is closed."""
    path = home / ".claude" / "skills" / "plain" / "SKILL.md"
    _put_a_fifo_at(path)
    load = lambda: opencode_runtime.load_workspace_commands(str(home))  # noqa: E731
    assert "plain" not in _answer_or_fail(load, path)
    writer = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(writer, b"Say hello.\n")
        opened = []
        real = os.open
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, "open", lambda *a, **k: opened.append(real(*a, **k)) or opened[-1])
            commands = _answer_or_fail(load, path)
        assert "plain" not in commands and "deploy" in commands
        assert opened
        for fd in opened:
            with pytest.raises(OSError):
                os.fstat(fd)
    finally:
        os.close(writer)
