"""The OpenCode guard plugin's JavaScript (trinity-enterprise#1382).

Target: `docker/base-image/opencode-guard/index.js`, the root-owned plugin
OpenCode loads. It holds no policy: it spawns the bridge, throws or replaces
what the bridge says, lifts the `"*": "deny"` gate from the turn agent the
runtime names, only with the bridge's files intact, and writes the marker the
agent server reads after the turn.

The plugin runs here under `node` from PATH (the file imports only node
built-ins, so Node and Bun load it the same way), as a copy whose path
constants point at a stub bridge, so each outcome is driven exactly. One case
runs through the REAL bridge and the REAL `bash-guardrail.py`. This proves the
plugin's logic, not Bun's loader: that was measured on OpenCode 1.18.32 (the
plan's §4.1) and is exercised again in the image by /verify-local.

Fails, not skips, when `CI` is set and `node` is missing.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _ent1382_bridge_harness import (  # noqa: E402
    HOOKS,
    PLUGIN,
    Bridge,
    read_only_tree,
    write_test_plugin,
)

pytestmark = pytest.mark.unit

NODE = shutil.which("node")
if NODE is None:
    if os.environ.get("CI"):
        raise RuntimeError("node is required on CI for the OpenCode guard plugin tests")
    pytest.skip("node is not installed", allow_module_level=True)

SOURCE = PLUGIN.read_text()
WITHHELD = "[Output withheld: Trinity's credential check failed. Do not try to get this output another way.]"

_STUB = r"""
import json, os, sys, time
mode = sys.argv[1]
data = sys.stdin.read()
with open({calls!r}, "a") as fh:
    fh.write(json.dumps({{"mode": mode, "input": json.loads(data) if data else None}}) + "\n")
spec = json.load(open({scenario!r})).get(mode, {{}})
time.sleep(spec.get("sleep", 0))
sys.stdout.write(spec.get("stdout", ""))
sys.stderr.write(spec.get("stderr", ""))
sys.stdout.flush(); sys.stderr.flush()
os._exit(spec.get("code", 0))
"""

_DRIVER = r"""
import { readFileSync } from "fs";
const spec = JSON.parse(readFileSync(process.argv[2], "utf8"));
const mod = await import(spec.plugin);
const names = Object.keys(mod);
const hooks = await mod[names[0]]({ directory: "/home/developer", worktree: "/home/developer" });
async function one(step) {
  const t0 = Date.now();
  try {
    if (step.hook === "config") await hooks.config(step.output);
    else if (step.hook === "transform") await hooks["experimental.chat.messages.transform"]({}, step.output);
    else await hooks["tool.execute." + step.hook](step.input, step.output);
    return { threw: null, output: step.output, ms: Date.now() - t0 };
  } catch (e) {
    return { threw: String(e && e.message), output: step.output, ms: Date.now() - t0 };
  }
}
const results = [];
for (const step of spec.steps) {
  if (step.parallel) results.push(await Promise.all(step.parallel.map(one)));
  else results.push(await one(step));
}
console.log(JSON.stringify({
  names, results,
  nonceLeft: process.env.TRINITY_GUARD_NONCE ?? null,
  turnAgentLeft: process.env.TRINITY_TURN_AGENT ?? null,
}));
"""


class World:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.calls = tmp / "calls.jsonl"
        self.scenario_path = tmp / "scenario.json"
        self.stub = tmp / "stub_bridge.py"
        self.stub.write_text(
            _STUB.format(calls=str(self.calls), scenario=str(self.scenario_path))
        )
        self.config_home = tmp / "xdg"
        self.config_home.mkdir()
        self.guard_dir = tmp / "guard"
        self.guard_files = read_only_tree(self.guard_dir)
        self.scenario({})

    def scenario(self, spec: dict) -> None:
        self.scenario_path.write_text(json.dumps(spec))

    def plugin(
        self, *, bridge=None, env="/usr/bin/env", deadline=None, files=None
    ) -> Path:
        return write_test_plugin(
            self.tmp / "plugin.mjs",
            bridge=bridge or self.stub,
            guard_files=files if files is not None else self.guard_files,
            env=env,
            deadline=deadline,
        )

    def run(self, steps, *, plugin=None, nonce="nonce-1", turn_agent="trinity-0123abcd") -> dict:
        spec = self.tmp / "spec.json"
        spec.write_text(
            json.dumps({"plugin": str(plugin or self.plugin()), "steps": steps})
        )
        driver = self.tmp / "driver.mjs"
        driver.write_text(_DRIVER)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "XDG_CONFIG_HOME": str(self.config_home),
        }
        if nonce is not None:
            env["TRINITY_GUARD_NONCE"] = nonce
        if turn_agent is not None:
            env["TRINITY_TURN_AGENT"] = turn_agent
        r = subprocess.run(
            [NODE, str(driver), str(spec)],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout.strip().splitlines()[-1])

    def calls_made(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def marker(self):
        path = self.config_home / "trinity-guard-loaded"
        return json.loads(path.read_text()) if path.exists() else None

    def cleanup(self):
        self.guard_dir.chmod(0o755)


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.cleanup()


def _before(tool="bash", args=None):
    return {
        "hook": "before",
        "input": {"tool": tool, "sessionID": "s", "callID": "c"},
        "output": {"args": args or {"command": "ls"}},
    }


def _after(tool="bash", output="out"):
    return {
        "hook": "after",
        "input": {"tool": tool, "args": {}},
        "output": {"title": "", "output": output, "metadata": {}},
    }


# -- before ---------------------------------------------------------------------


def test_deny_throws_the_bridges_words(w):
    w.scenario(
        {"before": {"code": 2, "stderr": "Guardrail blocked: recursive deletion\n"}}
    )
    (res,) = w.run([_before()])["results"]
    assert res["threw"] == "Guardrail blocked: recursive deletion"
    call = w.calls_made()[0]
    assert call["mode"] == "before" and call["input"]["tool"] == "bash"
    assert (
        call["input"]["args"] == {"command": "ls"}
        and call["input"]["context"]["directory"] == "/home/developer"
    )


def test_allow_does_not_throw(w):
    (res,) = w.run([_before()])["results"]
    assert res["threw"] is None


@pytest.mark.parametrize(
    "spec",
    [
        {"code": 0, "stdout": "{}"},  # a reply on stdout is not an allow
        {"code": 1, "stderr": "Traceback"},  # a crash
        {"code": 3},
    ],
)
def test_anything_else_fails_closed(w, spec):
    w.scenario({"before": spec})
    (res,) = w.run([_before()])["results"]
    assert res["threw"] == "Guardrail: internal error (fail-closed)"


def test_its_own_deadline_fails_closed(w):
    w.scenario({"before": {"sleep": 5}})
    (res,) = w.run([_before()], plugin=w.plugin(deadline=300))["results"]
    assert res["threw"] == "Guardrail: internal error (fail-closed)"
    assert res["ms"] < 3000


def test_a_spawn_error_fails_closed(w):
    (res,) = w.run([_before()], plugin=w.plugin(env="/nonexistent/env"))["results"]
    assert res["threw"] == "Guardrail: internal error (fail-closed)"


def test_the_spawn_is_asynchronous(w):
    """Parallel tool calls must not serialise behind one synchronous spawn."""
    w.scenario({"before": {"sleep": 1.0}})
    (pair,) = w.run([{"parallel": [_before(), _before()]}])["results"]
    assert all(r["threw"] is None for r in pair)
    assert max(r["ms"] for r in pair) < 1900


# -- after ------------------------------------------------------------------------


def test_after_replaces_the_output_with_the_mapped_text(w):
    w.scenario(
        {
            "after": {"stdout": '{"hookSpecificOutput": {}}'},
            "map-out": {"stdout": '{"output": "red"}'},
        }
    )
    (res,) = w.run([_after(output="secret")])["results"]
    assert res["output"]["output"] == "red"
    modes = [c["mode"] for c in w.calls_made()]
    assert modes == ["after", "map-out"]
    assert w.calls_made()[1]["input"]["scanner"] == '{"hookSpecificOutput": {}}'


def test_clean_output_is_left_alone(w):
    (res,) = w.run([_after(output="fine")])["results"]
    assert res["output"]["output"] == "fine"
    assert [c["mode"] for c in w.calls_made()] == ["after"]


_MCP_CONTENT = [
    {"type": "text", "text": "a"},
    {"type": "image", "data": "zz", "mimeType": "image/png"},
    {"type": "resource", "resource": {"uri": "u", "text": "r"}},
]


def _mcp_after():
    return {
        "hook": "after",
        "input": {"tool": "s_echo", "args": {}},
        "output": {"content": json.loads(json.dumps(_MCP_CONTENT))},
    }


def test_mcp_content_is_sent_whole_and_replaced_by_the_mapped_content(w):
    mapped = [
        {"type": "text", "text": "A"},
        {"type": "image", "data": "zz", "mimeType": "image/png"},
        {"type": "resource", "resource": {"uri": "u", "text": "R"}},
    ]
    w.scenario(
        {"after": {"stdout": "x"}, "map-out": {"stdout": json.dumps({"content": mapped})}}
    )
    (res,) = w.run([_mcp_after()])["results"]
    assert res["output"]["content"] == mapped
    after, map_out = w.calls_made()
    assert after["input"]["content"] == _MCP_CONTENT
    assert map_out["input"]["content"] == _MCP_CONTENT


@pytest.mark.parametrize(
    "scenario",
    [
        {"after": {"code": 3}},
        {"after": {"code": 1}},
        {"after": {"sleep": 5}},
        {"after": {"stdout": "x"}, "map-out": {"stdout": "not json"}},
        {"after": {"stdout": "x"}, "map-out": {"code": 3}},
    ],
)
def test_any_scanner_failure_withholds(w, scenario):
    w.scenario(scenario)
    (res,) = w.run([_after(output="secret")], plugin=w.plugin(deadline=500))["results"]
    assert res["output"]["output"] == WITHHELD


@pytest.mark.parametrize(
    "scenario",
    [
        {"after": {"code": 3}},
        {"after": {"stdout": "x"}, "map-out": {"code": 3}},
        {"after": {"stdout": "x"}, "map-out": {"stdout": '{"texts": ["A"]}'}},
    ],
)
def test_an_mcp_failure_withholds_every_item_whatever_its_type(w, scenario):
    """The notice is the only item left: no text, resource or image of the
    result reaches the model when its check failed."""
    w.scenario(scenario)
    (res,) = w.run([_mcp_after()])["results"]
    assert res["output"]["content"] == [{"type": "text", "text": WITHHELD}]


# -- liveness: the config hook ------------------------------------------------------
#
# The gate is `"*": "deny"` first on the turn agent the runtime names in
# TRINITY_TURN_AGENT (option A). The hook lifts that one rule from that one
# agent; it never touches a config `permission`.

AGENT = "trinity-0123abcd"


def _cfg(agent_permission=None, permission=None, agents=None):
    cfg = {"agent": dict(agents or {})}
    if agent_permission is not None:
        cfg["agent"][AGENT] = {"mode": "primary", "permission": agent_permission}
    if permission is not None:
        cfg["permission"] = permission
    return cfg


def test_the_config_hook_lifts_only_the_turn_agents_gate_with_the_bridge_intact(w):
    cfg = _cfg({"*": "deny", "edit": "deny", "bash": "deny", "task": "deny"})
    cfg.update(mcp={"github": {}}, skills={"paths": ["~/more"], "urls": []})
    (res,) = w.run([{"hook": "config", "output": cfg}], nonce="n-42")["results"]
    assert res["output"]["agent"][AGENT]["permission"] == {
        "edit": "deny", "bash": "deny", "task": "deny",
    }
    assert w.marker() == {"nonce": "n-42", "state": "loaded"}


def test_the_lift_leaves_every_config_permission_and_other_agents_alone(w):
    """dolho's I1 on #4836: an owner's own workspace `"*": "deny"` merges into
    the config `permission`, which the plugin no longer touches. Read-only's
    denies in that object stay too, and another agent's `*` is not the gate."""
    cfg = _cfg(
        {"*": "deny"},
        permission={"*": "deny", "edit": "deny", "bash": "deny"},
        agents={"trinity-other": {"permission": {"*": "deny"}}, "build": {"permission": {"*": "deny"}}},
    )
    (res,) = w.run([{"hook": "config", "output": cfg}], nonce="n-7")["results"]
    out = res["output"]
    assert out["agent"][AGENT]["permission"] == {}
    assert out["permission"] == {"*": "deny", "edit": "deny", "bash": "deny"}
    assert out["agent"]["trinity-other"]["permission"] == {"*": "deny"}
    assert out["agent"]["build"]["permission"] == {"*": "deny"}
    assert w.marker() == {"nonce": "n-7", "state": "loaded"}


@pytest.mark.parametrize(
    "cfg,turn_agent",
    [
        (_cfg({"*": "deny"}), None),  # the runtime named no agent
        (_cfg({"*": "deny"}), ""),
        (_cfg({"*": "deny"}), "trinity-not-this-one"),  # no such agent
        (_cfg({"*": "deny"}, agents={"build": {"permission": {"*": "deny"}}}), "build"),  # not a turn agent
        (_cfg({"bash": "deny"}), AGENT),  # the agent carries no gate
        (_cfg({"*": "allow"}), AGENT),
        ({"agent": {AGENT: {"mode": "primary"}}}, AGENT),
        ({"permission": {"*": "deny"}}, AGENT),  # no agents at all
    ],
    ids=["unset", "empty", "unknown", "not-trinity", "no-gate", "star-allow", "no-permission", "no-agents"],
)
def test_without_the_turn_agents_gate_nothing_is_lifted_and_the_marker_says_so(w, cfg, turn_agent):
    before = json.loads(json.dumps(cfg))
    (res,) = w.run([{"hook": "config", "output": cfg}], nonce="n-9", turn_agent=turn_agent)["results"]
    assert res["output"] == before
    assert w.marker() == {"nonce": "n-9", "state": "turn_agent_missing"}


@pytest.mark.parametrize("break_it", ["writable", "missing"])
def test_a_broken_bridge_keeps_the_gate_and_says_so(w, break_it):
    files = list(w.guard_files)
    if break_it == "writable":
        w.guard_dir.chmod(0o755)
        (w.guard_dir / "lib.py").chmod(0o644)
    else:
        files.append(w.tmp / "absent.py")
    (res,) = w.run(
        [{"hook": "config", "output": _cfg({"*": "deny", "bash": "deny"})}],
        plugin=w.plugin(files=files),
    )["results"]
    assert res["output"]["agent"][AGENT]["permission"] == {"*": "deny", "bash": "deny"}
    assert w.marker()["state"] == "bridge_missing"


def test_a_plugin_started_without_a_nonce_leaves_the_turn_marker_alone(w):
    """A tool that runs opencode inside a turn starts a second plugin with no
    nonce and no turn agent (the outer one removed both from the env). Its
    marker would replace the turn's own and the turn would read as a guard that
    did not load; and it lifts nothing."""
    w.config_home.mkdir(parents=True, exist_ok=True)
    (w.config_home / "trinity-guard-loaded").write_text(
        json.dumps({"nonce": "outer-turn", "state": "loaded"})
    )
    (res,) = w.run(
        [{"hook": "config", "output": _cfg({"*": "deny"})}], nonce=None, turn_agent=None
    )["results"]
    assert w.marker() == {"nonce": "outer-turn", "state": "loaded"}
    assert res["output"]["agent"][AGENT]["permission"] == {"*": "deny"}


def test_the_context_comes_from_the_merged_config_and_the_nonce_is_not_inherited(w):
    out = w.run(
        [
            {
                "hook": "config",
                "output": {
                    "mcp": {"github": {}, "trinity": {}},
                    "skills": {"paths": ["p"], "urls": ["u"]},
                },
            },
            _before(),
        ]
    )
    assert out["nonceLeft"] is None and out["turnAgentLeft"] is None
    ctx = w.calls_made()[0]["input"]["context"]
    assert ctx["mcp_servers"] == ["github", "trinity"]
    assert ctx["skill_paths"] == ["p"] and ctx["skill_urls"] == ["u"]
    assert ctx["config_home"] == str(w.config_home)


# -- failures: the messages transform -------------------------------------------------


def _messages(error="boom SECRET"):
    return {
        "messages": [
            {
                "info": {},
                "parts": [
                    {"type": "text", "text": "hi"},
                    {
                        "type": "tool",
                        "tool": "s_fail",
                        "callID": "call_1",
                        "state": {"status": "error", "error": error},
                    },
                    {
                        "type": "tool",
                        "tool": "bash",
                        "callID": "call_2",
                        "state": {"status": "completed", "output": "ok"},
                    },
                ],
            }
        ]
    }


def test_an_errored_part_is_scanned_once_and_rewritten_in_place(w):
    w.scenario(
        {
            "failure": {"stdout": "x"},
            "map-out": {"stdout": '{"output": "boom [REDACTED:sk]"}'},
        }
    )
    first, second = w.run(
        [
            {"hook": "transform", "output": _messages()},
            {"hook": "transform", "output": _messages()},
        ]
    )["results"]
    for res in (first, second):
        parts = res["output"]["messages"][0]["parts"]
        assert parts[1]["state"]["error"] == "boom [REDACTED:sk]"
        assert parts[2]["state"] == {"status": "completed", "output": "ok"}
    modes = [c["mode"] for c in w.calls_made()]
    assert modes == ["failure", "map-out"]  # the second request reused the scan
    assert w.calls_made()[0]["input"]["error"] == "boom SECRET"


def test_a_failed_scan_withholds_the_error_text(w):
    w.scenario({"failure": {"code": 3}})
    (res,) = w.run([{"hook": "transform", "output": _messages()}])["results"]
    assert res["output"]["messages"][0]["parts"][1]["state"]["error"] == WITHHELD


# -- the file's shape -----------------------------------------------------------------


def test_the_file_is_an_es_module_with_a_named_export_and_node_builtins_only():
    imports = re.findall(r'^import .* from "([^"]+)";$', SOURCE, re.M)
    assert imports and set(imports) <= {"fs", "path", "child_process"}
    assert "require(" not in SOURCE and "module.exports" not in SOURCE
    assert "@opencode-ai/plugin" not in SOURCE
    assert re.search(r"^export const TrinityGuard = async \(", SOURCE, re.M)
    assert "spawnSync" not in SOURCE and "execSync" not in SOURCE


def test_the_constants_match_the_agent_server_and_the_scanner():
    from agent_server.services import opencode_runtime

    files = json.loads(
        re.search(r"const GUARD_FILES = (\[[^\]]*\]);", SOURCE)
        .group(1)
        .replace(",\n]", "]")
    )
    assert tuple(files) == opencode_runtime.GUARD_FILES
    assert (
        re.search(r'^const MARKER_NAME = "([^"]+)";', SOURCE, re.M).group(1)
        == opencode_runtime.GUARD_MARKER_NAME
    )
    assert (
        re.search(r'^const NONCE_ENV = "([^"]+)";', SOURCE, re.M).group(1)
        == opencode_runtime.GUARD_NONCE_ENV
    )
    from agent_server.services import opencode_authority

    assert (
        re.search(r'^const TURN_AGENT_ENV = "([^"]+)";', SOURCE, re.MULTILINE).group(1)
        == opencode_runtime.GUARD_TURN_AGENT_ENV
    )
    assert (
        re.search(r'^const TURN_AGENT_PREFIX = "([^"]+)";', SOURCE, re.MULTILINE).group(1)
        == opencode_authority.TURN_AGENT_PREFIX
    )
    # The hook never writes to a config-level `permission`.
    assert "cfg.permission" not in SOURCE
    assert (
        re.search(r'^const BRIDGE = "([^"]+)";', SOURCE, re.M).group(1)
        == opencode_runtime.GUARD_BRIDGE
    )
    scanner = (HOOKS / "output-scanner.py").read_text()
    notice = re.search(r'^_DO_NOT_REFETCH = "([^"]+)"', scanner, re.M).group(1)
    assert WITHHELD == "[Output withheld: Trinity's credential check failed. " + notice
    assert f'"{WITHHELD}"' in SOURCE.replace("\n  ", "")


# -- end to end: the real bridge and the real hook --------------------------------------


def test_through_the_real_bridge_and_the_real_bash_guardrail(w, tmp_path):
    real = Bridge(tmp_path / "real")
    plugin = w.plugin(bridge=real.bridge_wrapper)
    secret = "sk-ant-api03-" + "B" * 90 + "ZZ"
    deny, allow, after = w.run(
        [
            _before(args={"command": "rm -rf /"}),
            _before(args={"command": "ls"}),
            _after(output=f"token {secret}"),
        ],
        plugin=plugin,
    )["results"]
    assert (
        deny["threw"]
        == "Guardrail blocked: recursive deletion of root or home directory"
    )
    assert allow["threw"] is None
    assert after["output"]["output"] == "token [REDACTED:sk]"
    assert [e["hook"] for e in real.events() if e.get("kind")] == [
        "bash_guardrail",
        "output_scanner",
    ]


def test_an_mcp_resource_item_is_redacted_through_the_real_bridge_and_scanner(w, tmp_path):
    """The reviewer's case: one text item and one resource item, each holding a
    key. Both reach the model redacted; the image comes back byte for byte."""
    real = Bridge(tmp_path / "real")
    secret = "sk-ant-api03-" + "R" * 90 + "BB"
    step = {
        "hook": "after",
        "input": {"tool": "res_getdoc", "args": {}},
        "output": {
            "content": [
                {"type": "text", "text": f"text item {secret}"},
                {
                    "type": "resource",
                    "resource": {"uri": "file:///doc.txt", "mimeType": "text/plain", "text": f"resource item {secret}"},
                },
                {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
            ]
        },
    }
    config = {"hook": "config", "output": {"mcp": {"res": {}}}}
    _cfg, (res) = w.run([config, step], plugin=w.plugin(bridge=real.bridge_wrapper))["results"]
    assert res["output"]["content"] == [
        {"type": "text", "text": "text item [REDACTED:sk]"},
        {
            "type": "resource",
            "resource": {"uri": "file:///doc.txt", "mimeType": "text/plain", "text": "resource item [REDACTED:sk]"},
        },
        {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
    ]
