"""Script playbooks — the list mark (#1512, checkpoint G).

One mark, carried end to end and deciding nothing (the backend resolver reads
SKILL.md itself before any run):

  1. the agent server's `SkillInfo.script` — the frontmatter `script:` file,
     parsed like every other field (a value it cannot represent drops only
     that field);
  2. the backend's `/playbooks` route passes it through to the agent page, the
     last-known copy keeps it, and the unauthenticated public view does NOT
     carry it (its field list is closed);
  3. the connector's playbook list (`ConnectorPlaybook.script`, the field the
     MCP `list_playbooks` tool returns) says `true` / `false` and never sends
     the file name.

The MCP pass-through is pinned in `src/mcp-server/src/connector.test.ts`; the
badge in `src/frontend/tests/unit/skillScriptBadge.mount.spec.js`.
"""
from __future__ import annotations

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.append(_HERE)

from agent_server.routers.skills import scan_skills_directory

from test_ent754_skills_list_cache import (  # noqa: F401 — the route harness
    AGENT, FakeResponse, _get, env, listing,
)

pytestmark = pytest.mark.unit


def _skill(root, name, frontmatter):
    d = root / name
    d.mkdir()
    (d / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n# {name}\n", encoding="utf-8")


class TestAgentServer:
    def test_a_declared_script_is_on_the_record(self, tmp_path):
        _skill(tmp_path, "nightly", "name: nightly\ndescription: backup\nscript: run.sh")
        (rec,) = scan_skills_directory(tmp_path)
        assert rec.script == "run.sh"
        assert rec.description == "backup"

    def test_no_declaration_is_none(self, tmp_path):
        _skill(tmp_path, "notes", "name: notes\ndescription: summarise")
        (rec,) = scan_skills_directory(tmp_path)
        assert rec.script is None

    @pytest.mark.parametrize("value", ["[a.sh, b.sh]", "{x: 1}"])
    def test_a_value_it_cannot_represent_drops_only_that_field(self, tmp_path, value):
        _skill(tmp_path, "odd", f"name: odd\ndescription: kept\nargument-hint: '[n]'\nscript: {value}")
        (rec,) = scan_skills_directory(tmp_path)
        assert rec.script is None
        assert rec.description == "kept" and rec.argument_hint == "[n]"


LIVE = {
    "skills": [
        {"name": "nightly", "description": "backup", "path": "~/.claude/skills/nightly/SKILL.md",
         "user_invocable": True, "script": "run.sh"},
        {"name": "notes", "description": "summarise", "path": "~/.claude/skills/notes/SKILL.md",
         "user_invocable": True, "script": None},
    ],
    "count": 2,
    "skill_paths": ["~/.claude/skills"],
}


class TestBackend:
    def test_the_agent_page_listing_carries_the_mark(self, env):
        env.agent.answer = FakeResponse(200, LIVE)
        r = _get(env)
        assert r.status_code == 200
        assert [(s["name"], s["script"]) for s in r.json()["skills"]] == [
            ("nightly", "run.sh"), ("notes", None)]

    def test_the_last_known_copy_keeps_the_mark(self, env):
        env.agent.answer = FakeResponse(200, LIVE)
        _get(env)
        env.state["container"].status = "exited"
        r = _get(env, last_known=True)
        assert r.status_code == 200 and r.json()["last_known"]["reason"] == "stopped"
        assert r.json()["skills"][0]["script"] == "run.sh"

    def test_the_public_view_does_not_carry_it(self):
        view = listing.public_view(LIVE)
        assert all("script" not in s for s in view["skills"])
        assert "script" not in listing.PUBLIC_SKILL_FIELDS

    def test_the_connector_list_marks_a_script_and_never_names_the_file(self):
        from services.connector_service import resolve_exposed_playbooks
        out = resolve_exposed_playbooks(
            LIVE["skills"] + [{"name": "blank", "script": "  "}, {"name": "odd", "script": ["x"]}],
            None)
        assert [(p.name, p.script) for p in out] == [
            ("nightly", True), ("notes", False), ("blank", False), ("odd", False)]
        assert "run.sh" not in str([p.model_dump() for p in out])
