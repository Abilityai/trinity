"""Shared driver for the trinity-enterprise#1350 agent-server tests (not collected).

One :class:`Container` is one agent container: its baseline env
(`execution_env.INITIAL_ENV` and `os.environ`), its `.env`, its home and its
OpenCode state. ``run`` drives the real `_execute_opencode` with a fake
`opencode` process and keeps what that process was given.
"""
from __future__ import annotations

import io
import json
import os
import re

from agent_server import state as agent_server_state
from agent_server.services import execution_env, opencode_runtime
from agent_server.services.opencode_runtime import OpenCodeRuntime
from agent_server.utils import credential_sanitizer

SOURCE_KEY = "source-key-placeholder-0123456789"
SOURCE_URL = "https://source.example/route/v1"
LEVELS = ("level-a", "level-b", "level-c")
CODES = "allowance_used_up,level_not_on_plan"
OTHER_KEY = "another-payer-key-placeholder"


def managed_baseline(**over) -> dict:
    """What the backend writes for a managed OpenCode agent (`msp.apply_env`)."""
    env = {
        "AGENT_RUNTIME": "opencode",
        "PATH": "/usr/bin",
        "TRINITY_MODEL_SOURCE": "managed",
        "TRINITY_MODEL_SOURCE_BASE_URL": SOURCE_URL,
        "TRINITY_MODEL_SOURCE_API_KEY": SOURCE_KEY,
        "TRINITY_MODEL_SOURCE_MODELS": ",".join(LEVELS),
        "TRINITY_MODEL_SOURCE_MODEL": "level-b",
        "TRINITY_MODEL_SOURCE_SMALL_MODEL": "level-a",
        "TRINITY_MODEL_SOURCE_HEADERS": "x-source-note: on",
        "TRINITY_MODEL_SOURCE_CODES": CODES,
        "ANTHROPIC_API_KEY": "",
        "OPENROUTER_API_KEY": "",
    }
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def step(text="ok"):
    return [json.dumps(e) for e in (
        {"type": "step_start", "sessionID": "ses_1"},
        {"type": "text", "sessionID": "ses_1", "text": text},
        {"type": "step_finish", "sessionID": "ses_1"},
    )]


def error_event(message, status=None, body=None, name="APIError"):
    data = {"message": message, "isRetryable": False}
    if status is not None:
        data["statusCode"] = status
    if body is not None:
        data["responseBody"] = body if isinstance(body, str) else json.dumps(body)
    return json.dumps({"type": "error", "sessionID": "ses_1", "error": {"name": name, "data": data}})


class _Stdin:
    def __init__(self):
        self.text = ""

    def write(self, data):
        self.text += data
        return len(data)

    def close(self):
        pass


class _Proc:
    def __init__(self, stdout_lines, stderr, rc):
        self.stdin = _Stdin()
        self.stdout = io.StringIO("".join(line + "\n" for line in stdout_lines))
        self.stderr = io.StringIO(stderr)
        self.pid, self.returncode, self._rc = 4242, rc, rc

    def wait(self, timeout=None):
        return self._rc

    def poll(self):
        return self._rc

    def kill(self):
        pass

    terminate = kill


class Registry:
    def __init__(self):
        self.published = []

    def register(self, *a, **k):
        pass

    unregister = register

    def publish_log_entry(self, _execution_id, event):
        self.published.append(event)


class Container:
    def __init__(self, monkeypatch, tmp_path, baseline, *, dotenv="", real_guard=False):
        self.mp = monkeypatch
        self.calls = []
        self.registry = Registry()
        self.home = tmp_path / "home"
        self.root = tmp_path / "oc"
        self.env_file = tmp_path / "dot.env"
        self.data = self.root / "data" / "opencode"
        self.tmp = tmp_path
        self.home.mkdir()
        self.data.mkdir(parents=True)
        self.env_file.write_text(dotenv)
        self.guardrails = {}
        self.read_only = False
        self.out = {"stdout": step(), "stderr": "", "rc": 0}
        self.baseline = dict(baseline)
        monkeypatch.setattr(execution_env, "INITIAL_ENV", dict(baseline))
        monkeypatch.setattr(execution_env, "ENV_FILE", self.env_file)
        monkeypatch.setattr(execution_env, "_RUNTIME_OVERRIDES", {})
        monkeypatch.setattr(execution_env, "_MIRRORED_KEYS", set())
        for name in list(os.environ):
            if name.startswith(("TRINITY_MODEL_SOURCE", "OPENCODE_", "ANTHROPIC_", "OPENROUTER_",
                                "CLAUDE_CODE_", "AGENT_RUNTIME", "OPENAI_")):
                monkeypatch.delenv(name)
        for name, value in baseline.items():
            if name != "PATH":
                monkeypatch.setenv(name, value)
        # `os.environ` changes made by `sync_process_env` are undone by the
        # deletes/sets above; the sanitizer's value set is rebuilt from it.
        credential_sanitizer.refresh_credential_values()
        rt = opencode_runtime
        build = execution_env.build_execution_env
        monkeypatch.setattr(rt, "build_execution_env",
                            lambda extra=None, **kw: build(extra, env_file=self.env_file, **kw))
        monkeypatch.setattr(rt, "refused_env_names",
                            lambda: execution_env.refused_env_names(self.env_file))
        monkeypatch.setattr(rt, "refused_env_set",
                            lambda: execution_env.refused_env_set(self.env_file))
        monkeypatch.setattr(rt, "_AGENT_HOME", str(self.home))
        monkeypatch.setattr(rt, "_opencode_root", lambda: str(self.root))
        monkeypatch.setattr(rt, "_shared_config_dir", lambda: str(self.root / "config" / "opencode"))
        monkeypatch.setattr(rt, "_SEEDED_PROVIDER_DIR", str(tmp_path / "seed"))
        monkeypatch.setattr(rt, "refresh_agents_md", lambda: None)
        monkeypatch.setattr(rt, "apply_mcp_config", lambda config: None)
        monkeypatch.setattr(rt, "_load_guardrails", lambda: self.guardrails)
        monkeypatch.setattr(rt, "_is_read_only", lambda: self.read_only)
        if not real_guard:
            # trinity-enterprise#1382: the fake child runs no guard plugin, so
            # the bridge reads intact and each attempt's marker as written
            # (the liveness checks: test_ent1382_opencode_guard_liveness.py).
            # A real-binary caller keeps both checks and runs the image's guard.
            monkeypatch.setattr(rt, "guard_files_state", lambda *a, **k: "ok")
            monkeypatch.setattr(rt, "guard_marker_state", lambda *a, **k: "loaded")
        monkeypatch.setattr(rt, "load_workspace_commands", lambda home=None: {})
        monkeypatch.setattr(rt, "get_process_registry", lambda: self.registry)
        monkeypatch.setattr(rt, "_capture_pgid", lambda p: 4242)
        monkeypatch.setattr(rt, "_drain_bounded",
                            lambda process, a, b, grace=3, **k: (a.join(grace), b.join(grace)))
        monkeypatch.setattr(rt, "_terminate_process_group", lambda process, **k: None)
        monkeypatch.setattr(rt.agent_state, "current_model", agent_server_state._initial_model())
        monkeypatch.setattr(rt.agent_state, "opencode_chat_session_id", None)
        monkeypatch.setattr(rt.subprocess, "Popen", self._popen)

        async def _owner_tier(*a, **k):
            return None

        monkeypatch.setattr(rt.turn_scope, "require_owner_tier", _owner_tier)
        self.runtime = OpenCodeRuntime()
        monkeypatch.setattr(self.runtime, "is_available", lambda: True)

    def _popen(self, cmd, *a, **k):
        env = dict(k["env"])
        with open(os.path.join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json")) as fh:
            raw = fh.read()
        self.calls.append({"cmd": list(cmd), "env": env, "raw": raw,
                           "top": env["OPENCODE_CONFIG_CONTENT"]})
        return _Proc(self.out["stdout"], self.out["stderr"], self.out["rc"])

    async def run(self, model=None, **kw):
        return await self.runtime.execute_headless("hello", model=model, **kw)

    @property
    def last(self):
        return self.calls[-1]

    @property
    def top(self):
        return json.loads(self.last["top"])

    @property
    def turn_file(self):
        return json.loads(self.last["raw"])

    def flag(self, name):
        cmd = self.last["cmd"]
        return cmd[cmd.index(name) + 1] if name in cmd else None

    def turn_rules(self):
        """The turn agent's own permission rules in the top layer."""
        return self.top["agent"][self.flag("--agent")].get("permission", {})


_AGENT = re.compile(r"trinity-[0-9a-f]{32}")


def normalised(container) -> dict:
    """One spawn as text that does not change between runs."""
    def fix(value):
        value = _AGENT.sub("<turn-agent>", value)
        for path in {str(container.tmp), os.path.realpath(container.tmp)}:
            value = value.replace(path, "<tmp>")
        return value

    call = container.last
    # trinity-enterprise#1382: each attempt's guard nonce is new.
    nonce = call["env"].get(opencode_runtime.GUARD_NONCE_ENV)
    if nonce:
        inner = fix

        def fix(value):
            return inner(value).replace(nonce, "<guard-nonce>")

    return {
        "cmd": [fix(part) for part in call["cmd"]],
        "env": {k: fix(v) for k, v in sorted(call["env"].items())},
        "file": fix(call["raw"]),
        "refused": execution_env.refused_env_names(container.env_file),
    }
