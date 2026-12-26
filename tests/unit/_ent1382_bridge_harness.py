"""Shared harness for the OpenCode guard bridge (trinity-enterprise#1382).

Runs the REAL `docker/base-image/hooks/opencode-bridge.py` in a subprocess
under `-I -S` through an import-level seam: a wrapper loads the bridge as a
module, sets its constants (`HOOK_ARGV_PREFIX`, `MARKER`, `USER_HOME`) and
calls `main`. The bridge then `execv`s the REAL hook it routes to; the hook
argv prefix puts a second wrapper in front of the hook that points `lib`'s
config and log paths at test files (the hooks hard-code `/opt/trinity/...`)
and, for `skill-gate.py`, applies the `_ent752` harness's module overrides.

Because the bridge `execv`s, the hook keeps the bridge's pid, so its parent is
this pytest process: the `_ent752` fake `/proc` tree (`<pytest pid>/environ`,
`cwd`) is what the skill gate reads, as it reads the opencode process's in the
image.

Underscore-prefixed so pytest never collects it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, Optional

REPO = Path(__file__).resolve().parents[2]
BASE = REPO / "docker" / "base-image"
HOOKS = BASE / "hooks"
BRIDGE = HOOKS / "opencode-bridge.py"
PLUGIN = BASE / "opencode-guard" / "index.js"
BASELINE = HOOKS / "guardrails-baseline.json"
PYTHON = getattr(sys, "_base_executable", None) or sys.executable

# What JavaScript's `String.prototype.trim` removes (ECMA-262, WhiteSpace and
# LineTerminator): TAB, VT, FF, ZWNBSP, every space separator, LF, CR, LS, PS.
# Written out here from the language's definition, not taken from the bridge.
JS_TRIMS = frozenset(
    "\t\x0b\x0c\ufeff\n\r\u2028\u2029"
    + "".join(chr(c) for c in range(0x3001) if unicodedata.category(chr(c)) == "Zs")
)
# Python's `str.strip()` set, which is not the same.
PY_STRIPS = frozenset(chr(c) for c in range(0x3001) if chr(c).isspace())
# Every character one of the two trims and the other keeps, and some both trim.
TRIM_CASES = sorted((JS_TRIMS ^ PY_STRIPS) | {" ", "\t", "\u00a0", "\u3000"})


def js_trim(text: str) -> str:
    """JavaScript's `trim()`, from `JS_TRIMS`."""
    start, end = 0, len(text)
    while start < end and text[start] in JS_TRIMS:
        start += 1
    while end > start and text[end - 1] in JS_TRIMS:
        end -= 1
    return text[start:end]

_BRIDGE_WRAPPER = r"""
import importlib.util, json, os, sys
sys.path.insert(0, {hooks!r})
import lib
lib.LOG_PATH = {log!r}
spec = importlib.util.spec_from_file_location("opencode_bridge", {bridge!r})
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
for _k, _v in json.loads({over!r}).items():
    setattr(b, _k, tuple(_v) if isinstance(_v, list) else _v)
sys.argv = [{bridge!r}] + sys.argv[1:]   # the hook name lib derives for a log record
code = b.main(sys.argv[1:])
sys.stdout.flush()
sys.stderr.flush()
os._exit(code)
"""

_HOOK_WRAPPER = r"""
import importlib.util, json, os, sys
sys.path.insert(0, {hooks!r})
import lib
lib.RUNTIME_CONFIG_PATH = {runtime!r}
lib.BASELINE_CONFIG_PATH = {baseline!r}
lib.LOG_PATH = {log!r}
script = sys.argv[1]
sys.argv = [script]
if os.path.basename(script) == "skill-gate.py":
    import _skill_gate as g
    for _k, _v in json.loads({gate!r}).items():
        setattr(g, _k, _v)
    code = g.main([])
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
spec = importlib.util.spec_from_file_location("guard_hook", script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
lib.run_hook(mod.main)
"""


class Bridge:
    """One bridge world: a home, a marker path, a spool, optional skill-gate
    overrides. `run(mode, payload)` is one bridge process."""

    def __init__(
        self,
        tmp: Path,
        *,
        home: Optional[Path] = None,
        marker: Optional[Path] = None,
        gate_overrides: Optional[Dict[str, Any]] = None,
        runtime_config: Optional[dict] = None,
    ):
        self.tmp = tmp
        self.home = home or (tmp / "home")
        self.home.mkdir(parents=True, exist_ok=True)
        self.marker = marker or (tmp / "opt" / "skill-gates-active")
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.log = tmp / "logs" / "guardrails.jsonl"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        runtime = tmp / "guardrails-runtime.json"
        if runtime_config is not None:
            runtime.write_text(json.dumps(runtime_config))
        self.hook_wrapper = tmp / "hook_wrapper.py"
        self.hook_wrapper.write_text(
            _HOOK_WRAPPER.format(
                hooks=str(HOOKS),
                runtime=str(runtime),
                baseline=str(BASELINE),
                log=str(self.log),
                gate=json.dumps(gate_overrides or {}),
            )
        )
        self.bridge_wrapper = tmp / "bridge_wrapper.py"
        self.write_bridge_wrapper()

    def write_bridge_wrapper(self, **extra) -> None:
        over = {
            "HOOK_ARGV_PREFIX": [PYTHON, "-I", "-S", str(self.hook_wrapper)],
            "HOOKS_DIR": str(HOOKS),
            "MARKER": str(self.marker),
            "USER_HOME": str(self.home),
        }
        over.update(extra)
        self.bridge_wrapper.write_text(
            _BRIDGE_WRAPPER.format(
                hooks=str(HOOKS),
                bridge=str(BRIDGE),
                log=str(self.log),
                over=json.dumps(over),
            )
        )

    def argv(self, mode: str) -> list:
        return [PYTHON, "-I", "-S", str(self.bridge_wrapper), mode]

    def run(
        self,
        mode: str,
        payload: Any,
        *,
        raw: Optional[bytes] = None,
        timeout: float = 60,
    ) -> subprocess.CompletedProcess:
        data = raw if raw is not None else json.dumps(payload).encode()
        return subprocess.run(
            self.argv(mode),
            input=data,
            capture_output=True,
            timeout=timeout,
            env={"PATH": os.environ.get("PATH", ""), "HOME": str(self.home)},
        )

    def gate(self, present: bool = True) -> None:
        if present:
            self.marker.write_text("1\n")
        elif self.marker.exists():
            self.marker.unlink()

    def events(self):
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text().splitlines()
            if line.strip()
        ]


def context(home: Path, **extra) -> Dict[str, Any]:
    ctx = {
        "directory": str(home),
        "worktree": str(home),
        "config_home": None,
        "config_dir": None,
        "mcp_servers": [],
        "skill_paths": [],
        "skill_urls": [],
    }
    ctx.update(extra)
    return ctx


def _const(text: str, name: str, value: str) -> str:
    new, n = re.subn(
        rf"^const {name} = [^;]+;", f"const {name} = {value};", text, flags=re.M
    )
    assert n == 1, name
    return new


def write_test_plugin(
    dest: Path,
    *,
    bridge: Path,
    guard_files,
    env: str = "/usr/bin/env",
    deadline: Optional[int] = None,
) -> Path:
    """A copy of the REAL plugin whose path constants point at test files: the
    bridge it spawns, the interpreter, the files it checks (owned by this uid
    instead of root). Nothing else in the file changes."""
    text = PLUGIN.read_text()
    text = _const(text, "ENV", json.dumps(env))
    text = _const(text, "PYTHON", json.dumps(PYTHON))
    text = _const(text, "BRIDGE", json.dumps(str(bridge)))
    text = _const(text, "ROOT_UID", str(os.getuid()))
    if deadline is not None:
        text = _const(text, "DEADLINE_MS", str(deadline))
    files = json.dumps([str(f) for f in guard_files])
    text, n = re.subn(
        r"const GUARD_FILES = \[[^\]]*\];", "const GUARD_FILES = " + files + ";", text
    )
    assert n == 1
    dest.write_text(text)
    return dest


def read_only_tree(root: Path, names=("index.js", "bridge.py", "lib.py")) -> list:
    """A directory and files this process cannot write: the plugin's
    `bridgeIntact()` reads them as intact (with ROOT_UID set to this uid)."""
    root.mkdir(parents=True, exist_ok=True)
    files = [root]
    for name in names:
        f = root / name
        f.write_text("x")
        f.chmod(0o444)
        files.append(f)
    root.chmod(0o555)
    return files


def load_bridge():
    """The bridge imported IN-PROCESS (side-effect free) for its pure pieces."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("opencode_bridge_inproc", str(BRIDGE))
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HOOKS))
    spec.loader.exec_module(mod)
    return mod
