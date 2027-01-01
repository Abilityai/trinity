"""Conversations a runtime keeps in the agent's home never reach its repository
(abilityai/trinity-enterprise#1845).

The home is the repository root. The Gemini CLI keeps every conversation, saved
tool output and prompt log under `.gemini/tmp/`, and nothing ignored it. Every
test runs the shipped builders against a real temporary git repo, as
`test_ent1373_uploaded_documents_ignored.py` does.
"""
import asyncio
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the sibling below, as `_route_census`

from test_ent1373_uploaded_documents_ignored import (  # noqa: E402
    _capture_alert, _init_repo, _load_clone, _load_gitignore, _merge, _ready,
    _run_shell, _spawn_calls, _staged, _write,
)

_ROOT = Path(__file__).resolve().parents[2]
_AGENT_GIT = _ROOT / "docker" / "base-image" / "agent_server" / "routers" / "git.py"

CHAT = ".gemini/tmp/developer/chats/session-2026-12-01T10-20-a88a6ce7.jsonl"
TOOL_OUTPUT = ".gemini/tmp/developer/tool-outputs/session-a88a6ce7/shell 1.txt"
PROMPT_LOG = ".gemini/tmp/developer/logs.json"
CHECKPOINT = ".gemini/history/developer/objects/aa/bb"
CLAUDE_PROMPTS = ".claude/history.jsonl"
CODEX_CHAT = ".codex/sessions/2026/12/01/rollout-1.jsonl"
CODEX_PROMPTS = ".codex/history.jsonl"
CONVERSATIONS = (CHAT, TOOL_OUTPUT, PROMPT_LOG, CHECKPOINT, CLAUDE_PROMPTS,
                 CODEX_CHAT, CODEX_PROMPTS)
CLAUDE_CHAT = ".claude/projects/-home-developer/11111111-1111-4111-8111-111111111111.jsonl"
CLAUDE_MEMORY = ".claude/projects/-home-developer/memory/note.md"
DOC = "inbox/ada-1a2b3c4d/contract.pdf"
TOKENS = (".gemini/google_accounts.json", ".gemini/gemini-credentials.json",
          ".gemini/mcp-oauth-tokens.json", ".gemini/a2a-oauth-tokens.json")
AUTHORED = ("GEMINI.md", ".gemini/GEMINI.md", ".gemini/commands/report.toml",
            ".gemini/skills/x/SKILL.md", ".gemini/agents/a.md", ".gemini/policies/p.toml",
            ".claude/commands/c.md", ".codex/prompts/p.md")


def _commit(repo, git, *paths):
    for rel in paths:
        _write(repo, rel)
    git("add", "-f", "--", *paths)
    git("commit", "-q", "-m", "auto-sync before the rule")


def _tracked(git):
    return set(git("ls-files").stdout.splitlines())


def _push_sweep(gs, repo):
    out = _run_shell(gs._build_rm_cached_ignored_command(str(repo)), repo)
    return gs.gitignore_sweep._parse_gitignore_sweep("", out)


def _start_sweep(gs, gc, repo):
    out = _run_shell(gc._build_untrack_personal_files_command(str(repo)), repo)
    return gs.gitignore_sweep._parse_gitignore_sweep("", out)


# --- nothing new is committed ------------------------------------------------

def test_add_all_stages_no_conversation_and_every_authored_file(tmp_path, monkeypatch):
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    for rel in CONVERSATIONS + TOKENS + AUTHORED:
        _write(tmp_path, rel)
    _merge(gs, tmp_path)
    git("add", "-A")
    staged = _staged(git)
    assert not staged & set(CONVERSATIONS + TOKENS)
    assert set(AUTHORED) <= staged, sorted(set(AUTHORED) - staged)


def test_the_agents_own_rules_cannot_bring_a_conversation_back(tmp_path, monkeypatch):
    """Token files and stored conversations sit in the protected floor. Of Claude
    Code's project folder only the conversations do, so an owner can still sync
    its memory notes."""
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    subagent = CLAUDE_CHAT.replace(".jsonl", "/subagents/agent-1.jsonl")
    for rel in TOKENS + CONVERSATIONS + (CLAUDE_CHAT, subagent, CLAUDE_MEMORY):
        _write(tmp_path, rel)
    lines = [f"!{rel}" for rel in TOKENS + CONVERSATIONS + (CLAUDE_CHAT,)]
    lines += ["!.gemini/tmp/", "!.gemini/history/", "!.codex/sessions/", "!.claude/projects/",
              "!*.jsonl", "!.claude/projects/**"]
    (tmp_path / ".gitignore").write_text("\n".join(lines) + "\n")
    _merge(gs, tmp_path)
    git("add", "-A")
    assert _staged(git) == {".gitignore", CLAUDE_MEMORY}


def test_memory_notes_stay_out_until_the_owner_asks(tmp_path, monkeypatch):
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    _write(tmp_path, CLAUDE_MEMORY)
    _merge(gs, tmp_path)
    git("add", "-A")
    assert CLAUDE_MEMORY not in _staged(git)


def test_the_guides_recipe_syncs_the_memory_notes_and_nothing_else(tmp_path, monkeypatch):
    guide = (_ROOT / "docs" / "TRINITY_COMPATIBLE_AGENT_GUIDE.md").read_text()
    start = guide.index("  !.claude/projects/\n")
    recipe = [line.strip() for line in guide[start:guide.index("```", start)].splitlines()]
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    for rel in (CLAUDE_MEMORY, CLAUDE_CHAT,
                CLAUDE_CHAT.replace(".jsonl", "/tool-results/output.txt")):
        _write(tmp_path, rel)
    (tmp_path / ".gitignore").write_text("\n".join(filter(None, recipe)) + "\n")
    _merge(gs, tmp_path)
    git("add", "-A")
    assert _staged(git) == {".gitignore", CLAUDE_MEMORY}


def test_a_push_takes_out_a_conversation_the_agents_rule_kept(tmp_path, monkeypatch):
    """The state a negation left behind before the floor held these."""
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("!.claude/projects/\n")
    _commit(tmp_path, git, CLAUDE_CHAT, CLAUDE_MEMORY)
    _merge(gs, tmp_path)
    report = _push_sweep(gs, tmp_path)
    assert report.removed == (CLAUDE_CHAT,)
    assert CLAUDE_MEMORY in _tracked(git)


def test_every_conversation_path_of_the_files_policy_is_ignored(tmp_path, monkeypatch):
    """Two lists name the runtimes' conversation files: who may READ them, and
    what Git leaves out. A runtime added to the first belongs in the second."""
    from services import file_path_policy
    source = Path(file_path_policy.__file__).read_text().splitlines()
    start = next(i for i, line in enumerate(source) if "Conversation history the runtimes keep" in line)
    globs = []
    for line in source[start:]:
        text = line.strip()
        if text.startswith("#") and globs:
            break
        if text.startswith('"'):
            globs.append(text.split('"')[1])
    assert len(globs) >= 4, globs
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    _merge(gs, tmp_path)
    for glob in globs:
        assert git("check-ignore", "--no-index", glob.replace("*", "x"),
                   check=False).returncode == 0, glob


# --- what is already committed -----------------------------------------------

def test_push_takes_committed_conversations_out(tmp_path, monkeypatch):
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    _commit(tmp_path, git, *CONVERSATIONS, DOC, *AUTHORED)
    _merge(gs, tmp_path)

    report = _push_sweep(gs, tmp_path)

    assert set(report.removed) == {*CONVERSATIONS, DOC}
    assert set(AUTHORED) <= _tracked(git)
    assert all((tmp_path / rel).exists() for rel in CONVERSATIONS)


def test_start_takes_out_conversations_and_nothing_else(tmp_path, monkeypatch):
    gs, gc = _load_clone(monkeypatch)
    git = _init_repo(tmp_path)
    _commit(tmp_path, git, *CONVERSATIONS, CLAUDE_CHAT, CLAUDE_MEMORY, DOC,
            "node_modules/p/i.js", *AUTHORED)
    _merge(gs, tmp_path)

    report = _start_sweep(gs, gc, tmp_path)

    assert set(report.removed) == {*CONVERSATIONS, CLAUDE_CHAT, DOC}
    assert {CLAUDE_MEMORY, "node_modules/p/i.js", *AUTHORED} <= _tracked(git)
    assert all((tmp_path / rel).exists() for rel in CONVERSATIONS)


@pytest.mark.parametrize("image", ["no such file", "an agent server without the guard"])
def test_an_older_image_untracks_nothing_personal(tmp_path, monkeypatch, image):
    """Without the guard a file out of the index can be deleted by the next
    rebase, so nothing personal is taken out (`test_ent1845_frozen_copy.py` has
    what happens instead). Everything else a Push untracks
    today, it still does."""
    gs, gc = _load_clone(monkeypatch)
    old = tmp_path / "old-git.py"
    if image != "no such file":
        old.write_text(f"def {gs._SETTINGS_GUARD_PROBE_TOKEN}(): ...\n")
    monkeypatch.setattr(gs, "_SETTINGS_GUARD_PROBE_PATH", str(old))
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _init_repo(repo)
    _commit(repo, git, *CONVERSATIONS, CLAUDE_CHAT, DOC, ".env", "node_modules/p/i.js")
    _merge(gs, repo)

    assert not _start_sweep(gs, gc, repo).changed_tracking
    report = _push_sweep(gs, repo)

    assert set(report.removed) == {".env", "node_modules/p/i.js"}
    assert {*CONVERSATIONS, CLAUDE_CHAT, DOC} <= _tracked(git)
    fresh = CHAT.replace("a88a6ce7", "d8168462")
    _write(repo, fresh)
    git("add", "-A")
    assert fresh not in _staged(git)


def test_the_probe_finds_the_shipped_guard():
    """The word the container is asked for is the one the router uses."""
    from services.git_service import gitignore, personal_files
    source = _AGENT_GIT.read_text()
    assert f"with {personal_files._UNTRACK_GUARD_PROBE_TOKEN}(" in source
    assert gitignore._SETTINGS_GUARD_PROBE_PATH == "/app/agent_server/routers/git.py"


def test_the_commands_survive_the_container_exec(monkeypatch):
    """docker-py splits the command with `shlex`; bash must get one script."""
    import shlex
    gs, gc = _load_clone(monkeypatch)
    for command in (gs._build_rm_cached_ignored_command("/home/developer"),
                    gc._build_untrack_personal_files_command("/home/developer")):
        argv = shlex.split(command)
        assert argv[:2] == ["bash", "-c"] and len(argv) == 3
        assert subprocess.run(["bash", "-n", "-c", argv[2]]).returncode == 0


# --- wiring ------------------------------------------------------------------

def test_the_start_path_asks_and_creation_does_not():
    svc = _ROOT / "src" / "backend" / "services" / "agent_service"
    start = _spawn_calls(svc / "lifecycle.py", "start_agent_internal")
    assert start and all(
        any(k.arg == "untrack_personal_files" and k.value.value is True for k in c.keywords)
        for c in start)
    creation = _spawn_calls(svc / "crud.py", "_materialize_agent_files")
    assert creation and not any(c.keywords for c in creation)


def test_start_runs_the_untrack_and_files_the_alert(monkeypatch):
    gs, gc = _load_clone(monkeypatch)
    tag = gs.gitignore_sweep
    exec_mock = AsyncMock(side_effect=[
        {"exit_code": 0, "output": ""},
        {"exit_code": 0, "output": ""},
        {"exit_code": 0, "output":
            f"{tag._SWEEP_TAG_REMOVED_COUNT}1\n{tag._SWEEP_TAG_REMOVED}{CHAT}\n"},
    ])
    alert = _ready(gc, gs, monkeypatch, exec_mock)
    asyncio.run(gc.merge_gitignore_after_clone("a1", untrack_personal_files=True))
    assert exec_mock.await_args_list[2].kwargs["command"] == (
        gc._build_untrack_personal_files_command("/home/developer"))
    assert alert.await_args.args[1].removed == (CHAT,)


# --- what the owner is told --------------------------------------------------

def _alert(monkeypatch, removed, **kwargs):
    gs = _load_gitignore(monkeypatch)
    return _capture_alert(
        gs, monkeypatch, gs.gitignore_sweep.GitignoreSweep(removed=removed), **kwargs)


@pytest.mark.parametrize("kwargs,title", [
    ({"trigger": "start"}, "Agent start untracked stored conversations"),
    ({}, "Push untracked stored conversations"),
])
def test_the_alert_names_conversations_and_the_history(monkeypatch, kwargs, title):
    item = _alert(monkeypatch, (CHAT, CLAUDE_CHAT), **kwargs)
    assert item["title"] == title
    text = item["question"]
    assert "2 stored conversation file(s)" in text
    assert "stay on the agent" in text
    assert "repository's history" in text
    assert "git add -f" not in text, "it must not advise committing them again"
    assert item["priority"] == "high"


_KEEP_ONE = (
    " — if one was meant to stay, negate it in the agent's own `.gitignore`, below the managed "
    "defaults block, and re-add it with `git add -f`. "
)
_AMONG_THEM = (
    "Stored conversation files among them: 1. They hold what people wrote to the agent and what "
    "it answered, so do not add them back. They stay on the agent. Copies pushed earlier are "
    "still in the repository's history, where everyone with access to the repository can read them."
)
_UNIGNORED = (
    "newly UN-ignored 1 path(s) that this same sync then committed — an agent rule now beats a "
    "managed default that previously hid them; if any is a secret, ROTATE it and remove the "
    "rule, because it is already in the remote's history."
)


@pytest.mark.parametrize("kwargs,title,first", [
    ({"trigger": "start"}, "Agent start untracked personal files that match .gitignore",
     "starting the agent removed 2 file(s) from the index because they match an ignore rule (the "
     "working tree is untouched; the next auto-sync commits and pushes the removal)"),
    ({}, "Push untracked files that now match .gitignore",
     "this Push removed 2 file(s) from the index because they match an ignore rule (the working "
     "tree is untouched, but the deletion is committed and pushed)"),
], ids=["start", "push"])
def test_a_mixed_alert_reads_as_whole_sentences(monkeypatch, kwargs, title, first):
    item = _alert(monkeypatch, (CHAT, DOC), **kwargs)
    assert item["title"] == title
    assert item["question"].partition(": ")[2] == first + _KEEP_ONE + _AMONG_THEM


@pytest.mark.parametrize("removed,joint", [
    ((CHAT,), "can read them. The same sync also "),
    ((CHAT, DOC), "can read them. The same sync also "),
    ((DOC,), "`git add -f`; and it "),
    ((), "this Push "),
], ids=["conversations", "mixed", "documents", "nothing-removed"])
def test_what_stands_beside_the_conversations_is_its_own_sentence(monkeypatch, removed, joint):
    gs = _load_gitignore(monkeypatch)
    sweep = gs.gitignore_sweep.GitignoreSweep(removed=removed, unignored=("notes.key",))
    question = _capture_alert(gs, monkeypatch, sweep)["question"]
    assert question.endswith(joint + _UNIGNORED)
    assert "and it stopped" not in question and "with that" not in question


def test_a_name_git_would_quote_is_still_a_conversation(tmp_path, monkeypatch):
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    chat = ".gemini/tmp/Zo\u00eb/chats/session-1.jsonl"
    _commit(tmp_path, git, chat)
    _merge(gs, tmp_path)
    report = _push_sweep(gs, tmp_path)
    assert len(report.removed) == 1 and chat not in _tracked(git)
    item = _capture_alert(
        gs, monkeypatch, gs.gitignore_sweep.GitignoreSweep(removed=report.removed))
    assert item["title"] == "Push untracked stored conversations"


def test_a_capped_list_is_not_counted_as_all_conversations(monkeypatch):
    gs = _load_gitignore(monkeypatch)
    item = _capture_alert(gs, monkeypatch, gs.gitignore_sweep.GitignoreSweep(
        removed=(CHAT, CLAUDE_CHAT), removed_total=7))
    assert "Stored conversation files among them: at least 2. " in item["question"]
    assert item["title"] == "Push untracked files that now match .gitignore"
