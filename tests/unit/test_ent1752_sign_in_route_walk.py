"""Every route of the real app, asked with an administrator's sign-in token
(abilityai/trinity-enterprise#1752).

The token of the strongest account, carried by the MCP server with its secret,
must open four routes and no other. So each refusal is checked by the fence's OWN
code: a 401 or 403 for another reason would say nothing about the fence. A route
added tomorrow is walked too.

The app runs in a subprocess, as in `test_2996_route_census_runtime.py`, and the
walk fails, never skips, when it cannot be imported. No handler runs: the four
open routes are not called here, and every other one is refused at the door.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"

OPEN = {
    "POST /api/agents/{name}/chat",
    "GET /api/agents/{agent_name}/connector/playbooks",
    "GET /api/agents/{agent_name}/connector/receipt",
    "GET /api/agents/{agent_name}/connector/result",
}

#: These three ask the door but also serve someone without an account, so a refusal
#: there reads as "nobody", and the route answers as it answers a stranger.
ALSO_SERVE_A_STRANGER = {
    "GET /api/terms/current": 401,
    "POST /api/terms/accept": 401,
    "GET /api/public/canvas/{token}": 404,
}

_WALK = r'''
import json, os, re, sys, tempfile
from pathlib import Path

td = tempfile.mkdtemp(prefix="trinity-sign-in-walk-")
for k, v in {
    "REDIS_URL": "redis://test:test@redis:6379", "REDIS_PASSWORD": "test",
    "REDIS_BACKEND_PASSWORD": "test", "AGENT_AUTH_SECRET": "0" * 64,
    "SECRET_KEY": "x" * 32,
}.items():
    os.environ.setdefault(k, v)
os.environ.update(INTERNAL_API_SECRET="the-secret", DOCKER_HOST="tcp://127.0.0.1:1",
                  TRINITY_DB_PATH=str(Path(td) / "walk.db"), LOG_ARCHIVE_PATH=str(Path(td) / "logs"))

sys.path.insert(0, sys.argv[1])
import main
from fastapi.routing import APIRoute
from starlette.testclient import TestClient
from database import db
from services import mcp_sign_in_gate as gate
from utils.sign_in_token import new_sign_in_token

GRANT = "0" * 32
ADDRESS = gate.Address("https://trinity.example.com/mcp")


class Module:
    def offer(self):
        return [ADDRESS]

    def resolve(self, token):
        return gate.SignIn(7, GRANT, "claude.ai", ADDRESS.resource, frozenset({"agents:use"}))


gate.register_provider(Module())
db.get_user_by_id = lambda _id: {"id": 7, "username": "root", "email": "root@example.com",
                                 "role": "admin", "suspended_at": None}

flat = []
for entry in main.app.routes:
    if type(entry).__name__ == "_IncludedRouter":
        flat.extend(r for r in entry.original_router.routes if isinstance(r, APIRoute))
    elif isinstance(entry, APIRoute):
        flat.append(entry)


def has_door(dependant):
    return any(type(d.call).__name__ == "OAuth2PasswordBearer" or has_door(d)
               for d in dependant.dependencies)


client = TestClient(main.app, raise_server_exceptions=False)
headers = {"Authorization": "Bearer " + new_sign_in_token("access", GRANT),
           "X-Internal-Secret": "the-secret"}
opened = set(json.loads(sys.argv[2]))
rows, no_door = [], []
for route in flat:
    for method in sorted(route.methods or []):
        name = f"{method} {route.path}"
        if name in opened:
            rows.append([name, None, None])
            continue
        if not has_door(route.dependant):
            no_door.append(name)
            continue
        answer = client.request(method, re.sub(r"\{[^}]+\}", "1", route.path), headers=headers)
        try:
            detail = answer.json().get("detail")
        except Exception:
            detail = answer.text[:200]
        rows.append([name, answer.status_code, detail.get("code") if isinstance(detail, dict) else detail])
# The routes that read a bearer themselves. Without the secret, so that it is the
# token they judge; with it, the internal ones open for the secret alone.
bare = {"Authorization": headers["Authorization"]}
own = {name: client.request(name.split()[0], re.sub(r"\{[^}]+\}", "1", name.split()[1]), headers=bare,
                            params={"agent_name": "1", "worker_id": "w"}, json={"status": "success", "claim_token": "t", "events": []}).status_code for name in json.loads(sys.argv[3])}
sys.stdout.write("\n__WALK__" + json.dumps({"rows": rows, "no_door": no_door, "own": own}))
'''

#: Routes outside the door that look at a bearer. Each must refuse the token itself.
READ_A_BEARER_THEMSELVES = [
    "GET /api/auth/validate",
    "POST /api/agents/{agent_name}/heartbeat",
    "GET /api/agents/{agent_name}/executions/{execution_id}/turn-tier",
    "POST /api/agents/{agent_name}/executions/{execution_id}/result",
    "POST /api/agents/{agent_name}/guardrail-events",
    "GET /api/internal/next-task",
    "POST /api/internal/tasks/{execution_id}/result",
]


@pytest.fixture(scope="module")
def walked():
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "DATABASE_URL")}
    run = subprocess.run([sys.executable, "-c", _WALK, str(_BACKEND), json.dumps(sorted(OPEN)),
                          json.dumps(READ_A_BEARER_THEMSELVES)],
                         capture_output=True, text=True, timeout=300, env=env)
    at = run.stdout.rfind("__WALK__")
    assert run.returncode == 0 and at >= 0, run.stderr[-4000:]
    return json.loads(run.stdout[at + len("__WALK__"):])


def test_an_administrators_sign_in_opens_four_routes_and_no_other(walked):
    asked = [row for row in walked["rows"] if row[1] is not None]
    # 695 in the core alone on 2026-12-18, more with an edition module mounted.
    assert len(asked) > 600, "the walk found almost nothing"
    strangers = {row[0]: row[1] for row in asked if row[0] in ALSO_SERVE_A_STRANGER}
    assert strangers == ALSO_SERVE_A_STRANGER
    wrong = [row for row in asked if row[1:] != [403, "sign_in_route_not_allowed"]
             and row[0] not in ALSO_SERVE_A_STRANGER]
    assert not wrong, f"{len(wrong)} routes did not refuse at the fence: {wrong[:10]}"


def test_the_open_routes_exist(walked):
    """The result route is an edition's, so it may be absent; the other three are not."""
    found = {row[0] for row in walked["rows"] if row[1] is None}
    assert OPEN - found <= {"GET /api/agents/{agent_name}/connector/result"}


def test_the_grants_an_owner_gives_are_among_the_refused(walked):
    refused = {row[0] for row in walked["rows"] if row[1] == 403}
    for route in ("DELETE /api/agents/{agent_name}", "PUT /api/settings/{key}",
                  "POST /api/mcp/keys", "POST /api/agents/{agent_name}/connector/key",
                  "POST /api/agents/{name}/task", "GET /api/agents",
                  "GET /api/agents/{name}/executions/{execution_id}"):
        assert route in refused, route


def test_a_route_that_reads_a_bearer_itself_refuses_the_token(walked):
    assert set(walked["own"]) <= set(walked["no_door"])
    assert {n: s for n, s in walked["own"].items() if s not in (401, 403)} == {}
