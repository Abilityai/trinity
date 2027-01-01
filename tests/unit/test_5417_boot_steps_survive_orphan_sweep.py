"""#5417 — the boot steps that run after the agent server starts survive the
orphan sweep.

``startup.sh`` starts the agent server, then runs ``~/.trinity/setup.sh``
(protected since #4002), then renders ``.mcp.json.template`` and re-installs
the declared Claude Code plugins. The sweep's first pass runs 90 s after the
agent server starts and SIGKILLs everything in the cgroup that is not on the
allowlist, so a long ``setup.sh`` or a slow ``claude plugin install`` (up to
180 s) put the two later steps inside the sweep window, unprotected.

Three surfaces:

  * ``orphan_allowlist.resolve_allowlist`` protects each step, run with its
    exact ``startup.sh`` command, and its descendant tree; a leftover child
    that outlives the step is still swept.
  * a sweep pass (``orphan_sweep._kill_cgroup_orphans``, dry run) over the
    same synthetic /proc tree selects the leaked orphan and nothing of the
    running step.
  * ``startup.sh`` invokes each step with exactly that command, and with
    ``exec`` so no intermediate subshell (whose cmdline is ``startup.sh``'s
    own, so unprotectable) sits between ``startup.sh`` and the step. The
    invocation lines are run for real under bash to show it.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_BASE_IMAGE = _REPO / "docker" / "base-image"
if str(_BASE_IMAGE) not in sys.path:
    sys.path.insert(0, str(_BASE_IMAGE))

from agent_server.utils import orphan_allowlist as oa
from agent_server.utils import orphan_sweep as osw

_STARTUP = _BASE_IMAGE / "startup.sh"
_PLUGINS_CMD = "python3 -m agent_server.plugins_reinstall"
_MCP_TEMPLATE_CMD = "python3 -m agent_server.mcp_template"
_STEPS = [_PLUGINS_CMD, _MCP_TEMPLATE_CMD]


# ---------------------------------------------------------------------------
# Synthetic /proc
# ---------------------------------------------------------------------------
#   1    ppid 0    startup.sh
#   50   ppid 1    agent server (sweep caller)
#   900  ppid 1    the boot step (exact startup.sh command)
#   901  ppid 900  claude plugin install ...
#   902  ppid 901  git clone (marketplace fetch)
#   600  ppid 1    leaked orphan
#   601  ppid 1    an earlier step's child that outlived it
def _tree(cmd_900: str):
    ppid = {1: 0, 50: 1, 900: 1, 901: 900, 902: 901, 600: 1, 601: 1}
    cmd = {
        1: "/bin/bash /app/startup.sh",
        50: "python3 /app/agent-server.py",
        900: cmd_900,
        901: "claude plugin install trinity@abilityai",
        902: "git clone --depth 1 https://example.com/marketplace.git",
        600: "python3 leaked.py",
        601: "claude plugin marketplace update",
    }
    return ppid, cmd


def _fake_proc(monkeypatch, cmd_900: str):
    ppid, cmd = _tree(cmd_900)
    monkeypatch.setattr(oa.os, "listdir", lambda p: [str(p_) for p_ in ppid])
    monkeypatch.setattr(oa, "_read_ppid", lambda pid: ppid.get(pid))
    monkeypatch.setattr(oa, "_read_comm", lambda pid: None)
    monkeypatch.setattr(oa, "_read_cmdline", lambda pid: cmd.get(pid))
    return sorted(ppid)


@pytest.mark.parametrize("step", _STEPS)
def test_running_step_and_its_children_are_protected(monkeypatch, step):
    _fake_proc(monkeypatch, step)
    allow = oa.resolve_allowlist(50, cmdline_patterns=[])
    assert {900, 901, 902}.issubset(allow)
    assert 600 not in allow
    assert 601 not in allow  # a child reparented to PID 1 is swept as before


@pytest.mark.parametrize("step", _STEPS)
def test_protection_ignores_the_user_allow_file(monkeypatch, tmp_path, step):
    """Loaded from the file path (the production default), not passed in."""
    _fake_proc(monkeypatch, step)
    monkeypatch.setenv(oa._ALLOWLIST_ENV, str(tmp_path / "absent.allow"))
    assert {900, 901, 902}.issubset(oa.resolve_allowlist(50))


@pytest.mark.parametrize("near_miss", [
    "python3 -m agent_server.plugins_reinstall --extra",
    "python3 -m agent_server.plugins_reinstall_x",
    "python3 /tmp/agent_server/plugins_reinstall.py",
    "python3 -m agent_server.mcp_template2",
    "python -m agent_server.mcp_template",
])
def test_near_miss_cmdline_is_not_protected(monkeypatch, near_miss):
    _fake_proc(monkeypatch, near_miss)
    assert not {900, 901, 902} & oa.resolve_allowlist(50, cmdline_patterns=[])


@pytest.mark.parametrize("step", _STEPS)
def test_a_sweep_during_the_step_leaves_it_running(monkeypatch, step):
    """The sweep pass itself, not only the allowlist: dry run over the same
    tree, inside a (faked) agent container cgroup."""
    pids = _fake_proc(monkeypatch, step)
    monkeypatch.setattr(osw, "is_agent_container", lambda: True)
    monkeypatch.setattr(osw, "read_cgroup_procs", lambda *a, **k: list(pids))
    monkeypatch.setattr(osw, "cgroup_is_container_root", lambda _pids: True)
    monkeypatch.setattr(osw, "_read_cmdline", lambda pid: _tree(step)[1].get(pid))
    selected: list[int] = []

    class _Log:
        def info(self, msg, *args):
            if "cgroup orphan: pid=" in msg and args[0] == "would kill":
                selected.append(args[1])

        warning = info

    monkeypatch.setattr(osw, "logger", _Log())
    count = osw._kill_cgroup_orphans((), 50, True)
    assert sorted(selected) == [600, 601]
    assert count == 2


# ---------------------------------------------------------------------------
# startup.sh parity
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("step", _STEPS)
def test_startup_sh_runs_the_step_with_the_protected_cmdline(step):
    """The pattern only works while startup.sh invokes the step exactly so."""
    line = f"(cd /app && exec {step}) || \\"
    assert re.search(r"^\s*" + re.escape(line) + r"$", _STARTUP.read_text(), re.MULTILINE)
    assert step in oa._PLATFORM_TREE_PATTERNS


@pytest.mark.parametrize("step", _STEPS)
def test_the_step_is_a_direct_child_of_startup_sh(tmp_path, step):
    """Run the startup.sh invocation line under bash with a stub module: the
    step's parent is the shell running startup.sh, so no unprotected subshell
    sits between them (a SIGKILLed subshell would report the step as failed and
    move boot on while the step still runs)."""
    m = re.search(
        r"^\s*(\(cd /app && .*" + re.escape(step) + r"\) \|\| \\\n.*)$",
        _STARTUP.read_text(), re.MULTILINE,
    )
    assert m, f"invocation of {step!r} missing from startup.sh"
    app = tmp_path / "app"
    (app / "agent_server").mkdir(parents=True)
    (app / "agent_server" / "__init__.py").write_text("")
    module = step.rsplit(".", 1)[1]
    out = tmp_path / "ppid"
    (app / "agent_server" / f"{module}.py").write_text(
        "import os\n"
        f"open({str(out)!r}, 'w').write(str(os.getppid()))\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    script = f"echo $$ > {tmp_path / 'outer'}\n" + m.group(1).replace("/app", str(app))
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, check=False,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "Warning" not in proc.stdout
    assert out.read_text() == (tmp_path / "outer").read_text().strip()
