"""abilityai/trinity-enterprise#1494 — the agent base image build proves that a
skill's or a command's shell line does not run.

`docker/base-image/hooks/skill-shell-smoke.py` runs at image build (as root,
each CLI run as `developer`): with no credential, `claude -p /<name>` expands a
project skill, a project command (each with an inline `` !`…` `` line and a
```` ```! ```` block) and a user command whose first line is a shell line,
then stops at the login check, so no model and no network are involved. Each
file is run under the drop-in alone, the drop-in plus the runtime's argv tail
(`SKILL_SHELL_OFF_ARGS`), the argv tail alone (drop-in moved aside), and a
control with neither, where every line must run. The verdict is read from the
session transcript: one `[shell command execution disabled by policy]` per
shell line, no marker file, no line output.

The proof is the image build itself (red with the drop-in emptied, the
placeholder text changed, or the argv tail emptied). This file executes the
smoke's verdict and fixture logic against transcripts in the layout the pinned
CLI writes, and pins the Dockerfile wiring so the step cannot be dropped.

Module under test: docker/base-image/hooks/skill-shell-smoke.py,
docker/base-image/Dockerfile.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_BASE = _ROOT / "docker" / "base-image"
_SCRIPT = _BASE / "hooks" / "skill-shell-smoke.py"
_IN_IMAGE = "/opt/trinity/hooks/skill-shell-smoke.py"
_DROP_IN = "/etc/claude-code/managed-settings.d/55-skill-shell.json"
_DOCKERFILE = (_BASE / "Dockerfile").read_text()


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = _load("_test1494_skill_shell_smoke", _SCRIPT)
P = S.PLACEHOLDER
OUT = "Not logged in · Please run /login\n"


def _transcript(expanded: str, name: str = "smoke-skill") -> str:
    """Two user records as the pinned CLI writes them for a typed `/name`."""
    records = [
        {"type": "queue-operation", "operation": "enqueue", "content": f"/{name}"},
        {"type": "user", "message": {"role": "user", "content":
            f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>"}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": [
            {"type": "text", "text": expanded}]}},
        {"type": "attachment", "attachment": {"type": "environment"}},
    ]
    return "\n".join(json.dumps(r) for r in records) + "\n"


SKILL_TAGS = ("SKILL-INLINE", "SKILL-FENCED")
OFF = (f"Base directory for this skill: /tmp/x/proj/.claude/skills/smoke-skill\n\n"
       f"SMOKE-BODY-smoke-skill\n\nInline: {P}\n\n{P}\n")
RAN = ("Base directory for this skill: /tmp/x/proj/.claude/skills/smoke-skill\n\n"
       "SMOKE-BODY-smoke-skill\n\nInline: SMOKE-RAN-42-SKILL-INLINE\n\nSMOKE-RAN-42-SKILL-FENCED\n")


def _judge(expanded=OFF, *, rc=1, output=OUT, markers=(), expect_run=False, transcript=...):
    if transcript is ...:
        transcript = _transcript(expanded)
    return S.judge("drop-in", "smoke-skill", SKILL_TAGS, expect_run, rc, output,
                   transcript, list(markers))


# --- the verdict, on transcripts in the CLI's layout ---------------------------


def test_one_placeholder_per_line_and_nothing_ran_passes():
    assert _judge() == []


def test_a_line_that_ran_fails_and_names_what_to_re_audit():
    failures = _judge(RAN, markers=SKILL_TAGS)
    assert any("A SHELL LINE RAN" in f and "55-skill-shell.json" in f
               and "SKILL_SHELL_OFF_ARGS" in f for f in failures)


def test_a_marker_alone_fails_even_when_the_text_shows_placeholders():
    assert any("A SHELL LINE RAN" in f for f in _judge(markers=["SKILL-INLINE"]))


def test_no_placeholder_fails_so_the_check_cannot_pass_vacuously():
    """The CLI stopped expanding, or renamed the notice: nothing ran and nothing
    says so. Asserting the placeholder's presence is what catches it."""
    raw = OFF.replace(P, "!`touch m`")
    failures = _judge(raw)
    assert failures and all("placeholders" in f and "transcript layout" in f for f in failures)


def test_one_placeholder_short_fails():
    assert _judge(OFF.replace(P, "", 1))


def test_not_stopping_at_the_login_check_fails():
    assert any("login check" in f for f in _judge(rc=0, output="hello"))
    assert any("login check" in f for f in _judge(rc="timeout", output=""))


def test_no_transcript_or_no_expanded_text_fails():
    assert any("no new session transcript" in f for f in _judge(transcript=None))
    assert any("not in the transcript" in f
               for f in _judge(transcript=_transcript("something else")))


def test_the_command_record_is_not_read_as_the_expanded_text():
    texts = S.expanded_texts(_transcript(OFF))
    assert texts == [OFF]


def test_the_control_passes_only_when_every_line_ran():
    assert _judge(RAN, markers=SKILL_TAGS, expect_run=True) == []
    assert any("cannot see a line run" in f for f in _judge(OFF, expect_run=True))
    assert any("cannot see a line run" in f
               for f in _judge(RAN, markers=["SKILL-INLINE"], expect_run=True))


# --- the fixtures ---------------------------------------------------------------


def test_a_lines_output_differs_from_its_source_and_it_does_run(tmp_path):
    """The token is only in a transcript if the line ran: the source carries
    `$((6*7))`, the output `42`. Run under bash, each line makes its marker."""
    for name, _scope, kind, tags in S.FIXTURES:
        text = S.fixture_text(name, kind, tags, str(tmp_path))
        assert S.RAN not in text and f"SMOKE-BODY-{name}" in text
        lines = re.findall(r"!`([^`]*)`", text) + re.findall(r"```!\n(.*)\n```", text)
        assert len(lines) == len(tags)
        for line in lines:
            out = subprocess.run(["bash", "-c", line], capture_output=True, text=True, check=True)
            assert out.stdout.strip().startswith(S.RAN)
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(tags)
        for p in tmp_path.iterdir():
            p.unlink()


def test_the_fixtures_cover_both_shapes_both_kinds_and_a_first_line():
    kinds = {(scope, kind) for _n, scope, kind, _t in S.FIXTURES}
    assert {("project", "skill"), ("project", "command"), ("user", "command")} <= kinds
    first = next(f for f in S.FIXTURES if len(f[3]) == 1)
    assert S.fixture_text(first[0], first[2], first[3], "/m").startswith("!`")


def test_the_four_ways_include_both_layers_alone_and_a_control():
    modes = {(drop_in, args): run for _label, drop_in, args, run in S.MODES}
    assert modes == {(True, False): False, (True, True): False,
                     (False, True): False, (False, False): True}


def test_the_argv_tail_is_imported_from_the_runtime_not_re_typed():
    """Read from the agent server's own module, so the smoke runs the argv the
    spawns add (tests/unit/test_ent1492_skill_shell_off.py also fails if the
    smoke ever names the setting itself)."""
    from agent_server.services import _runtime_config

    path = _BASE / "agent_server" / "services" / "_runtime_config.py"
    assert S.load_off_args(str(path)) == list(_runtime_config.SKILL_SHELL_OFF_ARGS)
    assert S.RUNTIME_CONFIG == "/app/agent_server/services/_runtime_config.py"


# --- the Dockerfile runs it -----------------------------------------------------


def _instructions() -> list[str]:
    lines = [line for line in _DOCKERFILE.splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [line.strip() for line in joined.splitlines() if line.strip()]


def test_the_image_build_runs_the_smoke_as_root_after_what_it_tests():
    ins = _instructions()
    copy = ins.index(f"COPY ./hooks/skill-shell-smoke.py {_IN_IMAGE}")
    run = next(i for i, x in enumerate(ins) if x.startswith(f"RUN /usr/local/bin/python3 -I -S {_IN_IMAGE}"))
    users = [x for x in ins[:run] if x.startswith("USER ")]
    assert users[-1] == "USER root", "the control moves the root-owned drop-in aside"
    after = [
        f"COPY ./hooks/managed-settings.d/55-skill-shell.json {_DROP_IN}",
        "COPY --chown=developer:developer ./agent_server /app/agent_server",
        "RUN /usr/local/bin/python3 -I -S /opt/trinity/hooks/guard002-smoke.py",
    ]
    for need in after:
        assert ins.index(need) < run, need
    chmod = next(i for i, x in enumerate(ins)
                 if x.startswith("RUN chown -R root:root /etc/claude-code/managed-settings.d"))
    assert copy < run and chmod < run
    # The drop-in's owner and mode are checked again after the smoke, in its step.
    assert ins[run].endswith(f"test \"$(stat -c '%U:%G %a' {_DROP_IN})\" = \"root:root 444\"")
    # The check that can move the drop-in aside does not stay in the image.
    assert f"rm -f {_IN_IMAGE}" in ins[run]
    assert ins[-1].startswith("CMD ") and ins.index("USER developer", run) < len(ins) - 1
