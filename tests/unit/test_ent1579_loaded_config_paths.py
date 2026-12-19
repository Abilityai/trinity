"""What a runtime loads as instructions or as program configuration is owner
tier to change, wherever it lies (trinity-enterprise#1579, ruling 2026-12-16).

`file_path_policy` already kept the instruction files at any depth and the
top-level `.claude`. The same holds for:

  * a `.claude` folder inside any subfolder (Claude Code loads the rules and
    skills in it when a turn works there, as it loads a nested `CLAUDE.md`);
  * `voice-agent-system-prompt.md` at the top of the home, which a voice
    session starts from when no prompt is saved;
  * OpenCode's workspace configuration (`opencode.json`, `opencode.jsonc`,
    `.opencode/`), which names the programs it starts, and the second skills
    folder it and Codex read (`.agents/skills`).

For a person the agent is shared with and for a key, as the top-level
instruction files and `.codex` already were. All three vendored copies answer
the same, and the Files tab marks follow.
Related flow: docs/memory/feature-flows/file-browser.md
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from services import file_path_policy as policy
from services.agent_service import files

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]

def _copy(rel):
    spec = importlib.util.spec_from_file_location("_policy_copy_" + rel.split("/")[2], str(_REPO / rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


COPIES = {"backend": policy,
          "agent_server": _copy("docker/base-image/agent_server/file_path_policy.py"),
          "hooks": _copy("docker/base-image/hooks/file_path_policy.py")}

INSTRUCTIONS = [
    "docs/.claude/rules/style.md",
    "docs/.claude/output-styles/brief.md",
    "a/b/c/.claude/commands/run.md",
    "docs/.claude/agents/helper.md",
    "voice-agent-system-prompt.md",
]
SKILLS = [
    "docs/.claude/skills/report/SKILL.md",
    "a/b/.claude/skills/report/scripts/run.py",
    ".agents/skills/report/SKILL.md",
]
RUNS_CODE = [
    "opencode.json",
    "opencode.jsonc",
    ".opencode/opencode.json",
    ".opencode/opencode.jsonc",
    ".opencode/agent/helper.md",
    ".opencode/command/run.md",
    ".opencode/skills/report/SKILL.md",
    ".opencode/plugin/x.js",
]


@pytest.mark.parametrize("copy", sorted(COPIES))
@pytest.mark.parametrize("path", INSTRUCTIONS + SKILLS + RUNS_CODE)
@pytest.mark.parametrize("verb", [policy.WRITE, policy.DELETE])
def test_a_shared_person_does_not_change_it(copy, path, verb):
    mod = COPIES[copy]
    assert mod.decide(mod.SHARE, verb, path) == mod.Verdict(False, mod.OWNER_TIER)
    assert mod.decide(mod.OWNER, mod.WRITE, path).allowed


@pytest.mark.parametrize("copy", sorted(COPIES))
@pytest.mark.parametrize("path", RUNS_CODE)
def test_a_key_does_not_change_program_configuration(copy, path):
    mod = COPIES[copy]
    assert mod.decide(mod.KEY, mod.WRITE, path) == mod.Verdict(False, mod.PROTECTED)
    assert mod.decide(mod.KEY, mod.DELETE, path) == mod.Verdict(False, mod.PROTECTED)


@pytest.mark.parametrize("path", INSTRUCTIONS)
def test_a_key_needs_the_instructions_grant_for_it(path):
    """As for the top-level instruction files: the table lets a key through and
    the backend asks for `instructions.manage`."""
    assert policy.INSTRUCTIONS in policy.classes(path)
    assert files._touches_instructions(path)


@pytest.mark.parametrize("path", SKILLS)
def test_a_key_needs_the_skills_grant_for_it(path):
    assert policy.SKILLS in policy.classes(path) and policy.INSTRUCTIONS not in policy.classes(path)
    assert files._touches_skills_dir(path)


@pytest.mark.parametrize("path", ["docs/.claude", "a/b/.claude", ".opencode", ".agents/skills", ".agents"])
def test_deleting_the_folder_that_holds_it_takes_the_owner_tier(path):
    assert not policy.decide(policy.SHARE, policy.DELETE, path).allowed


@pytest.mark.parametrize("path", ["docs/claude/rules/style.md", "docs/opencode.json", "notes/voice-agent-system-prompt.md",
                                  "docs/x.claude/rules/a.md", "agents/skills/a.md", "opencode.json.bak", "notes/a.md"])
def test_names_that_only_look_like_it_are_ordinary_files(path):
    assert policy.decide(policy.SHARE, policy.WRITE, path).allowed
    assert policy.decide(policy.KEY, policy.WRITE, path).allowed


@pytest.mark.parametrize("copy", sorted(COPIES))
def test_a_nested_dot_claude_folder_is_instructions_and_unlisted_for_a_shared_person(copy):
    """The folder itself, not only the files in it, is instructions (so a key
    needs the instructions grant to create or delete it); a share holder does
    not list it, as any hidden folder."""
    mod = COPIES[copy]
    for folder in ("docs/.claude", "docs/.claude/rules"):
        assert mod.INSTRUCTIONS in mod.classes(folder), folder
        assert not mod.decide(mod.SHARE, mod.LIST, folder).allowed


def test_reading_stays_as_it_was():
    for path in INSTRUCTIONS + SKILLS + RUNS_CODE:
        assert policy.decide(policy.SHARE, policy.READ, path).allowed, path


def test_the_files_tab_marks_them_for_a_shared_person():
    tree = [{"path": "opencode.json", "type": "file"}, {"path": "voice-agent-system-prompt.md", "type": "file"},
            {"path": "docs", "type": "directory", "children": [
                {"path": "docs/.claude", "type": "directory", "children": [
                    {"path": "docs/.claude/rules/style.md", "type": "file"}]},
                {"path": "docs/a.md", "type": "file"}]}]
    files._project_tree(tree, policy.SHARE)
    assert tree[0]["restricted"] == ["write", "delete"] and tree[1]["restricted"] == ["write", "delete"]
    assert tree[2]["children"][0]["restricted"] == ["write", "delete"]
    assert tree[2]["children"][0]["children"][0]["restricted"] == ["write", "delete"]
    assert "restricted" not in tree[2]["children"][1]
