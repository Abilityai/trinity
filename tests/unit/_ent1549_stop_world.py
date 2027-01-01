"""Shared fakes for the stop tests (trinity-enterprise#1549, review item 2 on
trinity#5252), and — run as a script — the OTHER backend worker.

The fakes stop at Docker and the capacity/in-flight registries only: the exec
argv runs for real on this host (so the real `timeout -k` guard and the real
`/proc` cancel sweep act on a real process), and the database is the real
SQLite file named by `TRINITY_DB_PATH`. `apply_result` is reduced to its
status CAS, the write the one-terminal ruling is about.

As a script: `python _ent1549_stop_world.py <execution_id> <script> <out.json>`
runs `script_playbook_service.run` for that row in a process of its own, so
its `_cancelled` and `_cancel_events` are a different worker's, exactly as on
a two-worker backend; it writes the run's result status to `out.json`.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import subprocess
import sys
from types import SimpleNamespace

AGENT = "agent-ent1549-stop"
_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))


class _LocalApi:
    """Docker's low-level exec API, run on this host."""

    def __init__(self):
        self.execs = {}

    def exec_create(self, cid, cmd, **kw):
        eid = f"x{len(self.execs)}"
        self.execs[eid] = [list(cmd), kw, None]
        return {"Id": eid}

    def exec_start(self, exec_id, stream, demux):
        cmd, kw, _ = self.execs[exec_id]
        env = {"PATH": os.environ["PATH"], **(kw.get("environment") or {})}
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        out, err = proc.communicate(timeout=120)
        self.execs[exec_id][2] = proc.returncode
        if out:
            yield out, None
        if err:
            yield None, err

    def exec_inspect(self, exec_id):
        return {"ExitCode": self.execs[exec_id][2]}


class _LocalClient:
    def __init__(self):
        self.api = _LocalApi()
        self.containers = self

    def get(self, name):
        return SimpleNamespace(id="cid-" + name, attrs={})


async def _local_exec(container, command, timeout=60, *, environment=None, user="developer"):
    out = await asyncio.to_thread(subprocess.run, command, capture_output=True, timeout=60)
    return {"exit_code": out.returncode, "output": out.stdout.decode(), "timed_out": False}


class _Cap:
    async def acquire(self, **kw):
        return None

    async def release(self, agent, eid):
        return None


class _CasApply:
    async def apply_result(self, agent, envelope, *, activity_id=None, release_slot=False,
                           breaker_enabled=False):
        from database import db
        from db.write_params import ExecutionResult
        db.update_execution_status(execution_id=envelope.execution_id, status=envelope.status,
                                   result=ExecutionResult(error=envelope.error,
                                                          response=envelope.response))
        return SimpleNamespace(status=envelope.status)


@contextlib.asynccontextmanager
async def _track(eid, agent, http_timeout=None):
    yield None


def install(set_attr, audits: list) -> None:
    """Apply the fakes with `set_attr(obj, name, value)` (monkeypatch.setattr
    in a test, plain setattr in the worker process)."""
    from services import agent_call_limiter, capacity_manager, docker_service
    from services import script_playbook_service as svc
    from services import task_execution_service

    async def no_commit(container, call):
        return {}

    async def audit(event_type, action, agent_name, details):
        audits.append((action, details.get("execution_id"), details.get("status")))
        return "evt"

    set_attr(docker_service, "docker_client", _LocalClient())
    set_attr(docker_service, "execute_command_in_container", _local_exec)
    set_attr(capacity_manager, "get_capacity_manager", lambda: _Cap())
    set_attr(task_execution_service, "get_task_execution_service", lambda: _CasApply())
    set_attr(agent_call_limiter, "track_inflight_dispatch", _track)
    set_attr(svc, "_record_commit", no_commit)
    set_attr(svc, "_agent_secret_values", lambda api, container: [])
    set_attr(svc, "_audit", audit)


def script_call(path: str):
    from services import script_playbook_service as svc
    with open(path, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    return svc.ScriptCall(name="nightly", script="run.sh", path=path, argv=(path,),
                          names=("nightly",), sha256=sha)


def _main(execution_id: str, script: str, out_path: str) -> None:
    if _BACKEND not in sys.path:
        sys.path.insert(0, _BACKEND)
    from services import script_playbook_service as svc
    audits: list = []
    install(setattr, audits)
    result = asyncio.run(svc.run(AGENT, script_call(script), execution_id=execution_id,
                                 timeout_seconds=60))
    status = getattr(result, "status", None)
    with open(out_path, "w") as f:
        json.dump({"status": str(getattr(status, "value", status)), "audits": audits}, f)


if __name__ == "__main__":
    _main(*sys.argv[1:4])
