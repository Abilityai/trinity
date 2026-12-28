"""abilityai/trinity-enterprise#1916: every place that posts a message to an agent.

A turn's text reaches an agent through `agent_post_with_retry` or a pull claim,
and both hold it to the file-mention rule. A new place that posts to `/api/chat`
or `/api/task` by itself would skip the rule, so it fails here.

This reads source on purpose: its subject is the set of call sites, and no single
run reaches a call site that does not exist yet.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SRC = Path(__file__).resolve().parents[2] / "src"
_TURN_PATHS = ("/api/chat", "/api/task")

# file -> functions that name a turn path in code, and why each is safe.
KNOWN = {
    # Hands the path to `agent_post_with_retry`.
    "backend/services/task_execution_service.py": 3,
    "backend/services/chat_execution_service.py": 2,
    # The public link's introduction: a constant of the platform, no caller's text.
    "backend/routers/public.py": 1,
    # `AgentClient.task`: no caller outside tests (below).
    "backend/services/agent_client/client.py": 1,
}


def _strings(tree):
    """String constants in code: docstrings and bare strings are not calls."""
    prose = {id(n.value) for n in ast.walk(tree)
             if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose:
            yield node.value


def _posts(root: Path) -> dict:
    found = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if "tests" in rel.parts:
            continue
        hits = [s for s in _strings(ast.parse(path.read_text()))
                if s.endswith(_TURN_PATHS) and " " not in s]
        if hits:
            found[str(rel)] = len(hits)
    return found


def test_no_new_place_posts_a_message_to_an_agent():
    assert _posts(_SRC) == KNOWN, (
        "A place that posts to an agent's /api/chat or /api/task changed. Send a turn through "
        "`task_execution_service.agent_post_with_retry`, which applies `services/file_mentions.py`, "
        "or say here why its text is the platform's own.")


def test_the_scan_sees_a_direct_post(tmp_path):
    (tmp_path / "door.py").write_text(
        '"""posts to /api/task"""\nasync def f(c, a, m):\n'
        '    await c.post(f"http://agent-{a}:8000/api/task", json={"message": m})\n')
    assert _posts(tmp_path) == {"door.py": 1}


def test_the_public_introduction_sends_only_the_platforms_text():
    tree = ast.parse((_SRC / "backend/routers/public.py").read_text())
    bodies = [n for n in ast.walk(tree) if isinstance(n, ast.Dict)
              and any(isinstance(k, ast.Constant) and k.value == "message" for k in n.keys)
              and any(isinstance(k, ast.Constant) and k.value == "timeout_seconds" for k in n.keys)]
    assert len(bodies) == 1
    message = next(v for k, v in zip(bodies[0].keys, bodies[0].values) if k.value == "message")
    assert isinstance(message, ast.Name) and message.id == "INTRO_PROMPT"


def test_agent_client_task_has_no_caller():
    callers = []
    for path in sorted((_SRC / "backend").rglob("*.py")):
        if "tests" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "task" \
                    and any(k.arg in ("message", "prompt") for k in node.keywords):
                callers.append(f"{path.name}:{node.lineno}")
    assert callers == []
