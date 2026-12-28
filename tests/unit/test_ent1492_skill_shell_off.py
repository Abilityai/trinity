"""trinity-enterprise#1492 — Claude Code runs no shell line from a skill or a
custom command on a Trinity agent, and nothing the agent can write turns that
back on.

A skill or command body can hold `` !`cmd` `` (at the start of a line or after
a space) or a fenced block opened with ```` ```! ````. Claude Code runs these
while it loads the skill, before the model sees the text, and no PreToolUse or
PostToolUse hook fires for them. So the Bash deny-list, the turn-tier rule
("a shared person's turn gets no Bash") and the output scanner never see the
command, and the agent can write its own `.claude/skills/<name>/SKILL.md`.
`disableSkillShellExecution: true` (Claude Code 2.1.91+) replaces each line
with `[shell command execution disabled by policy]` for user, project, plugin
and synced skills and commands. Bundled skills and built-in commands are exempt.

Two layers:

- the root-owned 0444 drop-in `/etc/claude-code/managed-settings.d/55-skill-shell.json`
  (main layer, outside the agent's write reach and its synced tree);
- `--settings '{"disableSkillShellExecution": true}'` on every chat and task
  spawn (`_runtime_config.SKILL_SHELL_OFF_ARGS`). Claude Code skips every
  managed file while it holds a server-managed settings payload
  (trinity-enterprise#1176), and command-line settings rank above the
  agent-writable user, project and local settings files.

Read from the pinned 2.1.322 binary (`@anthropic-ai/claude-code-linux-x64`,
npm shasum b56040e7...a89): the check reads the policy value first and only
`true` counts (`policySettings.disableSkillShellExecution === true`, then the
merged settings), so a `false` in a lower source cannot undo a `true` above it;
the key is in the CLI's restrictive-keys list, so under a merge of managed
sources the strictest value wins.

Run on 2.1.322 (`claude-code-linux-arm64`) in a throwaway container with no
network, as a non-root user, `claude -p /<name> --dangerously-skip-permissions`
with a fake API key (the shell lines run before the first API request, so no
model call was needed). The test skill had an inline `` !`touch marker` `` line
and a ```` ```! ```` block; a project command and a user skill had one line
each. `false` for the key was written to the workspace `.claude/settings.json`,
`.claude/settings.local.json` and `~/.claude/settings.json` in every run marked
"overrides":

- no setting anywhere: all four markers created, the output in the transcript
  (the control: the test sees what it is looking for);
- the drop-in alone, and the drop-in with overrides: no marker, the placeholder
  in each of the three expansions;
- the repo's real managed file and every shipped drop-in, with overrides: the
  same;
- the drop-in with overrides and a cached server-managed payload
  (`~/.claude/remote-settings.json` holding one policy key): all four markers
  created. The drop-in is skipped in the #1176 state;
- `--settings` alone with overrides, with and without that cached payload, and
  together with the drop-in: no marker, the placeholder each time.

Not run: a model-invoked `Skill` tool call (it needs a model reply; static
reading shows the `Skill` tool and a typed `/name` load through the same
`getPromptForCommand`, which does the expansion), and a server-managed payload
that sets the key to `false` itself (the organization's own choice; the policy
value is read first).

Module under test: docker/base-image/hooks/managed-settings.d/55-skill-shell.json,
docker/base-image/Dockerfile, docker/base-image/agent_server/services/_runtime_config.py
and both spawn sites (claude_code.py, headless_executor.py).
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_BASE = _ROOT / "docker" / "base-image"
_HOOKS = _BASE / "hooks"
_DROP_IN_DIR = _HOOKS / "managed-settings.d"
_DROP_IN_SRC = _DROP_IN_DIR / "55-skill-shell.json"
_DROP_IN = "/etc/claude-code/managed-settings.d/55-skill-shell.json"
_MAIN_SRC = _HOOKS / "managed-settings.json"
_DOCKERFILE = (_BASE / "Dockerfile").read_text()
_SERVICES = _BASE / "agent_server" / "services"
KEY = "disableSkillShellExecution"

# The CLI the facts in the docstring were read from and run on. The runs were
# repeated on 2.1.355 (#5403) with 2.1.322 beside it, against a stub API: no
# setting -> markers created; the drop-in alone, the drop-in with `false` in
# the three settings files, --settings alone with those files, and both
# together -> no marker and the placeholder shown. With a server-managed
# payload held (served through a local proxy, so the CLI cached it itself):
# the drop-in is skipped and markers are created, --settings still shows the
# placeholder. Same on both releases. The binary was not re-read on 2.1.355,
# so `policy value first` and `restrictive key` are checked by behaviour only.
# 2.1.332 added a PreSkillShellCommand hook event; Trinity registers nothing
# for it yet (a second layer would be its own change).
_CLI_VERIFIED = "2.1.355"


def _instructions() -> list[str]:
    """The Dockerfile as instructions: comments dropped, `\\` continuations joined."""
    lines = [
        line for line in _DOCKERFILE.splitlines() if not line.lstrip().startswith("#")
    ]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [line.strip() for line in joined.splitlines() if line.strip()]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the drop-in --------------------------------------------------------------


def test_the_drop_in_is_exactly_the_setting():
    """Nothing else rides in it, so a key a later CLI rejects voids only this
    file (drop-ins are validated one by one) and never the hooks."""
    assert json.loads(_DROP_IN_SRC.read_text()) == {KEY: True}


def test_the_image_installs_it_root_owned_and_read_only():
    instructions = _instructions()
    copy = f"COPY ./hooks/managed-settings.d/55-skill-shell.json {_DROP_IN}"
    assert (
        copy in instructions
    ), "the drop-in must be a top-level COPY (never conditional)"
    chmod = next(
        ins
        for ins in instructions
        if ins.startswith("RUN chown -R root:root /etc/claude-code/managed-settings.d")
    )
    assert "chmod 0755 /etc/claude-code/managed-settings.d" in chmod
    assert _DROP_IN in chmod.split("chmod 0444", 1)[1]
    assert instructions.index(copy) < instructions.index(chmod)
    assert not any("--chown" in ins and "55-skill-shell" in ins for ins in instructions)


def test_no_other_managed_source_sets_the_key():
    """Drop-ins merge in name order and a later file wins, so a `false` in any
    other shipped managed file would cancel the drop-in while it stays green."""
    others = [
        _MAIN_SRC,
        *sorted(p for p in _DROP_IN_DIR.glob("*.json") if p != _DROP_IN_SRC),
    ]
    assert [p.name for p in others if KEY in json.loads(p.read_text())] == []


def test_the_drop_in_is_out_of_the_agents_write_reach():
    """Belt and braces beside root:root 0444: the file routes and the file hook
    refuse the path too."""
    policy = _load(
        "_test1492_policy",
        _ROOT / "src" / "backend" / "services" / "file_path_policy.py",
    )
    assert policy.write_denied(_DROP_IN)
    baseline = json.loads((_HOOKS / "guardrails-baseline.json").read_text())
    assert "/etc/claude-code/*" in (baseline.get("path_deny") or [])


def test_nothing_else_in_the_repo_writes_the_key():
    """Only the drop-in, the spawn constant and two comments name it. Trinity
    writing it into an agent-writable settings file (a template, a workspace
    default) would be a second source the agent could edit."""
    allowed = {_DROP_IN_SRC, _SERVICES / "_runtime_config.py", _BASE / "Dockerfile",
               _HOOKS / "_skill_gate.py", _SERVICES / "managed_hooks.py"}
    hits = []
    for top in (_ROOT / "docker", _ROOT / "src", _ROOT / "config"):
        for path in top.rglob("*"):
            if (
                path.is_file()
                and path.suffix
                in {".py", ".json", ".sh", ".js", ".ts", ".vue", ".yaml", ".yml", ""}
                and "node_modules" not in path.parts
            ):
                try:
                    text = path.read_text()
                except (UnicodeDecodeError, OSError):
                    continue
                if KEY in text and path not in allowed:
                    hits.append(str(path.relative_to(_ROOT)))
    assert hits == []


# --- the command-line layer ---------------------------------------------------


def test_the_spawn_constant_is_the_setting_as_command_line_settings():
    from agent_server.services import _runtime_config

    flag, value = _runtime_config.SKILL_SHELL_OFF_ARGS
    assert flag == "--settings"
    assert json.loads(value) == {KEY: True}
    for file_mentions in (True, False):
        flag, value = _runtime_config.turn_settings_args(file_mentions)
        assert flag == "--settings" and json.loads(value)[KEY] is True


def test_the_headless_command_carries_it():
    """Executed, not read: the task spawn's real argv."""
    from agent_server.services import headless_executor

    for file_mentions in (True, False):  # ent#1916 adds its own key to the same argument
        ctx = headless_executor._setup_headless_command(
            "hi", "sonnet", None, None, 60, None, "exec-1492", None, False, None,
            file_mentions=file_mentions,
        )
        at = ctx.cmd.index("--settings")
        assert json.loads(ctx.cmd[at + 1])[KEY] is True
        assert ctx.cmd.count("--settings") == 1


@pytest.mark.parametrize(
    "module_name, func",
    [
        ("claude_code", "_execute_claude_code_once"),
        ("headless_executor", "_setup_headless_command"),
    ],
)
def test_both_spawn_sites_extend_the_command_with_it(module_name, func):
    """The chat spawn runs a subprocess, so it is read: right after the base
    argv is built, the command is extended with the turn's settings argument
    (`turn_settings_args`, built from SKILL_SHELL_OFF_ARGS; ent#1916)."""
    tree = ast.parse((_SERVICES / f"{module_name}.py").read_text())
    target = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func
    )
    extends = [
        n
        for n in ast.walk(target)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "extend"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "cmd"
        and n.args
        and isinstance(n.args[0], ast.Call)
        and isinstance(n.args[0].func, ast.Name)
        and n.args[0].func.id == "turn_settings_args"
    ]
    assert len(extends) == 1, f"{func} must pass turn_settings_args(...) exactly once"


def test_the_spawn_sites_are_the_only_model_turns():
    """A new `claude --print` spawn that skips the constant would run turns with
    shell lines on whenever the managed files are skipped."""
    spawns = []
    for path in sorted((_BASE / "agent_server").rglob("*.py")):
        if '["claude", "--print"' in path.read_text():
            spawns.append(path.name)
    assert spawns == ["claude_code.py", "headless_executor.py"]


# --- the facts above are version-specific --------------------------------------


def test_the_facts_were_read_from_the_cli_the_image_pins():
    pinned = re.search(r"^ARG CLAUDE_CODE_VERSION=(\S+)$", _DOCKERFILE, re.M).group(1)
    assert pinned == _CLI_VERIFIED, (
        f"The image now pins Claude Code {pinned}; the ent#1492 skill-shell facts were read from "
        f"{_CLI_VERIFIED}. Before moving _CLI_VERIFIED, on {pinned} with no network: a skill with an "
        "inline !`touch marker` line and a ```! block, a project command and a user skill create no "
        "marker and show `[shell command execution disabled by policy]` with (a) the drop-in alone, "
        "(b) the drop-in and `false` in the workspace and user settings files, (c) --settings alone "
        "with those files and a cached remote-settings.json; confirm the policy value is still read "
        "first and the key is still restrictive; re-read the CHANGELOG for skill shell execution, "
        "PreSkillShellCommand (2.1.332) and managed settings, and move the PreSkillShellCommand "
        "second layer in if the new pin has it."
    )
