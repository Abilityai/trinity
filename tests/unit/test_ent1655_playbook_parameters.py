"""A playbook may declare its parameters and results (trinity-enterprise#1655).

Optional frontmatter, advisory metadata only:

    parameters:
      - name: topic
        description: What the brief is about
        type: string
    results:
      - name: summary
        type: string

Pinned here:

  1. the agent server's ``GET /api/skills``, driven over ASGI: a declared block
     is on the record; an absent one is ``None``; an invalid or oversized block
     is dropped WHOLE while the playbook still lists with its other fields;
  2. the backend's agent-page listing passes both through unchanged, and its
     last-known copy keeps them;
  3. the name the listing reports when the frontmatter ``name`` differs from the
     folder name — the frontmatter name, with the folder in ``dir`` (pinned as it
     is today, not changed here).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.append(_HERE)

httpx = pytest.importorskip("httpx")
from fastapi import FastAPI  # noqa: E402

from agent_server.routers import skills as skills_mod  # noqa: E402

from test_ent754_skills_list_cache import (  # noqa: E402,F401 — the backend route harness
    AGENT, KEY, FakeContainer, FakeResponse, _get, env, listing,
)

pytestmark = pytest.mark.unit

DECLARED = (
    "parameters:\n"
    "  - name: topic\n"
    "    description: What the brief is about\n"
    "    type: string\n"
    "  - name: max_items\n"
    "    type: integer\n"
    "  - name: tone\n"
    "results:\n"
    "  - name: summary\n"
    "    description: The finished brief\n"
    "    type: string\n"
)


@pytest.fixture(autouse=True)
def _fresh_warned_set(monkeypatch):
    monkeypatch.setattr(skills_mod, "_SKIPPED_FIELD_WARNED", set())


@pytest.fixture
def agent_home(tmp_path, monkeypatch):
    """The agent server scans ``Path.home()/.claude/skills``; point HOME at a
    tmp dir so the scan reads only what the test writes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".claude" / "skills"
    root.mkdir(parents=True)
    return root


def _skill(root, folder, frontmatter):
    d = root / folder
    d.mkdir()
    (d / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n# {folder}\n", encoding="utf-8")


async def _listing():
    app = FastAPI()
    app.include_router(skills_mod.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        r = await client.get("/api/skills")
    assert r.status_code == 200, r.text
    return r.json()


async def _one(name):
    body = await _listing()
    found = [s for s in body["skills"] if s["name"] == name]
    assert len(found) == 1, [s["name"] for s in body["skills"]]
    return found[0]


# ---------------------------------------------------------------------------
# 1. The agent server's listing, over ASGI
# ---------------------------------------------------------------------------


class TestAgentServerListing:
    @pytest.mark.asyncio
    async def test_a_declared_block_is_on_the_record(self, agent_home):
        _skill(agent_home, "t1655-brief", "name: t1655-brief\ndescription: Write a brief\n" + DECLARED)

        rec = await _one("t1655-brief")

        assert rec["parameters"] == [
            {"name": "topic", "description": "What the brief is about", "type": "string"},
            {"name": "max_items", "description": None, "type": "integer"},
            {"name": "tone", "description": None, "type": None},
        ]
        assert rec["results"] == [
            {"name": "summary", "description": "The finished brief", "type": "string"},
        ]
        assert rec["description"] == "Write a brief"

    @pytest.mark.asyncio
    async def test_a_playbook_that_declares_neither_is_unchanged(self, agent_home):
        _skill(agent_home, "t1655-plain", "name: t1655-plain\ndescription: Plain\nargument-hint: '[x]'")

        rec = await _one("t1655-plain")

        assert rec["parameters"] is None
        assert rec["results"] is None
        assert rec["description"] == "Plain"
        assert rec["argument_hint"] == "[x]"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("block", [
        "parameters: topic",                                         # not a list
        "parameters:\n  - topic",                                    # entry not a mapping
        "parameters:\n  - description: no name",                     # name missing
        "parameters:\n  - name: Topic",                              # name not a field name
        "parameters:\n  - name: 9lives",
        "parameters:\n  - name: topic\n    type: text",              # type not in the set
        "parameters:\n  - name: topic\n    type: [string]",
        "parameters:\n  - name: topic\n    colour: red",             # unknown key
        "parameters:\n  - name: topic\n  - name: topic",             # duplicate
        "parameters:\n  - name: topic\n    description: [a, b]",     # description not text
        "parameters:\n  - name: topic\n    description: \"two\\nlines\"",
    ])
    async def test_an_invalid_block_is_dropped_whole_and_the_playbook_lists(self, agent_home, block):
        _skill(agent_home, "t1655-odd",
               "name: t1655-odd\ndescription: kept\nargument-hint: '[n]'\n" + block +
               "\nresults:\n  - name: summary\n    type: string")

        rec = await _one("t1655-odd")

        assert rec["parameters"] is None
        assert rec["description"] == "kept"
        assert rec["argument_hint"] == "[n]"
        # The other block is judged on its own.
        assert rec["results"] == [{"name": "summary", "description": None, "type": "string"}]

    @pytest.mark.asyncio
    async def test_one_bad_entry_drops_the_whole_block_not_just_the_entry(self, agent_home):
        _skill(agent_home, "t1655-half",
               "name: t1655-half\nresults:\n  - name: ok\n  - name: Not-OK")

        rec = await _one("t1655-half")

        assert rec["results"] is None

    @pytest.mark.asyncio
    async def test_at_the_count_cap_the_block_is_kept(self, agent_home):
        cap = skills_mod.MAX_DECLARED_FIELDS
        entries = "".join(f"  - name: p{i}\n" for i in range(cap))
        _skill(agent_home, "t1655-full", "name: t1655-full\nparameters:\n" + entries)

        rec = await _one("t1655-full")

        assert [p["name"] for p in rec["parameters"]] == [f"p{i}" for i in range(cap)]

    @pytest.mark.asyncio
    async def test_over_the_count_cap_the_block_is_dropped(self, agent_home):
        cap = skills_mod.MAX_DECLARED_FIELDS
        entries = "".join(f"  - name: p{i}\n" for i in range(cap + 1))
        _skill(agent_home, "t1655-many", "name: t1655-many\ndescription: kept\nparameters:\n" + entries)

        rec = await _one("t1655-many")

        assert rec["parameters"] is None
        assert rec["description"] == "kept"

    @pytest.mark.asyncio
    async def test_over_the_name_length_the_block_is_dropped(self, agent_home):
        n = skills_mod.MAX_DECLARED_NAME
        _skill(agent_home, "t1655-names",
               f"name: t1655-names\nparameters:\n  - name: {'a' * n}\nresults:\n  - name: {'a' * (n + 1)}")

        rec = await _one("t1655-names")

        assert rec["parameters"] == [{"name": "a" * n, "description": None, "type": None}]
        assert rec["results"] is None

    @pytest.mark.asyncio
    async def test_over_the_description_length_the_block_is_dropped(self, agent_home):
        n = skills_mod.MAX_DECLARED_DESCRIPTION
        _skill(agent_home, "t1655-long",
               f"name: t1655-long\nparameters:\n  - name: a\n    description: {'x' * n}\n"
               f"results:\n  - name: b\n    description: {'x' * (n + 1)}")

        rec = await _one("t1655-long")

        assert rec["parameters"] == [{"name": "a", "description": "x" * n, "type": None}]
        assert rec["results"] is None

    @pytest.mark.asyncio
    async def test_every_type_the_platform_validates_is_accepted(self, agent_home):
        types = ["string", "number", "integer", "boolean", "object", "array"]
        entries = "".join(f"  - name: f_{t}\n    type: {t}\n" for t in types)
        _skill(agent_home, "t1655-types", "name: t1655-types\nresults:\n" + entries)

        rec = await _one("t1655-types")

        assert [r["type"] for r in rec["results"]] == types

    @pytest.mark.asyncio
    async def test_an_empty_list_is_no_declaration(self, agent_home):
        _skill(agent_home, "t1655-empty", "name: t1655-empty\nparameters: []")

        assert (await _one("t1655-empty"))["parameters"] is None


# ---------------------------------------------------------------------------
# 3. The reported name when frontmatter and folder disagree (pinned as today)
# ---------------------------------------------------------------------------


class TestReportedName:
    @pytest.mark.asyncio
    async def test_the_frontmatter_name_is_reported_and_the_folder_is_dir(self, agent_home):
        _skill(agent_home, "t1655-folder", "name: t1655-declared\ndescription: d")

        body = await _listing()

        names = [s["name"] for s in body["skills"]]
        assert "t1655-declared" in names
        assert "t1655-folder" not in names
        rec = next(s for s in body["skills"] if s["name"] == "t1655-declared")
        assert rec["dir"] == "t1655-folder"


# ---------------------------------------------------------------------------
# 2. The backend's agent-page listing and its last-known copy
# ---------------------------------------------------------------------------


PARAMS = [{"name": "topic", "description": "What it is about", "type": "string"}]
RESULTS = [{"name": "summary", "description": None, "type": "string"}]


def _live_with_declarations():
    return {
        "skills": [
            {"name": "brief", "description": "b", "path": ".claude/skills/brief/SKILL.md",
             "user_invocable": True, "automation": None, "allowed_tools": None,
             "argument_hint": None, "has_schedule": False, "source": "agent", "dir": "brief",
             "approval": None, "script": None, "parameters": PARAMS, "results": RESULTS},
        ],
        "count": 1,
        "skill_paths": [".claude/skills"],
    }


class TestBackendPassthrough:
    def test_the_live_listing_carries_both_blocks(self, env):
        env.agent.answer = FakeResponse(200, _live_with_declarations())

        r = _get(env)

        assert r.status_code == 200
        (rec,) = r.json()["skills"]
        assert rec["parameters"] == PARAMS
        assert rec["results"] == RESULTS

    def test_the_last_known_copy_keeps_both_blocks(self, env):
        env.agent.answer = FakeResponse(200, _live_with_declarations())
        _get(env)
        assert json.loads(env.redis.store[KEY])["skills"][0]["parameters"] == PARAMS
        env.state["container"] = FakeContainer("exited")

        r = _get(env, last_known="true")

        assert r.status_code == 200
        (rec,) = r.json()["skills"]
        assert rec["parameters"] == PARAMS
        assert rec["results"] == RESULTS
        assert r.json()["last_known"]["reason"] == "stopped"

    @pytest.mark.asyncio
    async def test_the_agent_servers_own_answer_survives_the_backend(self, env, agent_home):
        """End to end over both halves: the agent server's real listing body is
        what the backend's fake agent answers with."""
        _skill(agent_home, "t1655-e2e", "name: t1655-e2e\n" + DECLARED)
        body = await _listing()
        env.agent.answer = FakeResponse(200, body)

        rec = next(s for s in _get(env).json()["skills"] if s["name"] == "t1655-e2e")

        assert [p["name"] for p in rec["parameters"]] == ["topic", "max_items", "tone"]
        assert rec["results"][0]["name"] == "summary"
