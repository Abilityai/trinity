"""Template-declared read-only paths (#4983).

A template lists paths under the agent home that the agent must not change
(`read_only_paths:` in template.yaml). The platform mounts each one that exists
in the agent's workspace volume READ-ONLY at the same place, as a volume-subpath
mount of that same volume, on create and on every recreate. Claude Code deny
rules and the read-only-mode guard cover the file tools only; a mount covers
every process, `Bash` and root included (agents run with cap_drop ALL, so
nothing inside can remount it).

No Docker daemon: `containers_run` and the docker client are stubbed.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from services.agent_service import read_only_paths as rop

_ROOT = Path(__file__).resolve().parents[2]
_CRUD = _ROOT / "src" / "backend" / "services" / "agent_service" / "crud.py"
_LIFECYCLE = _ROOT / "src" / "backend" / "services" / "agent_service" / "lifecycle.py"

HOME = "/home/developer"
VOLUMES = {
    "/cfg/agent-config.yaml": {"bind": "/config/agent-config.yaml", "mode": "ro"},
    "agent-keeper-workspace": {"bind": HOME, "mode": "rw"},
    "agent-keeper-public": {"bind": HOME + "/public", "mode": "rw"},
}


# --- parse: the declaration is validated before any side effect -------------

def test_parse_accepts_files_and_directories_and_normalises():
    assert rop.parse(["policy.yaml", "bin/", ".claude/settings.json", "bin"]) == [
        "policy.yaml", "bin", ".claude/settings.json"]


@pytest.mark.parametrize("raw", [None, []])
def test_parse_absent_is_empty(raw):
    assert rop.parse(raw) == []


@pytest.mark.parametrize("bad", [
    "/etc/passwd", "../x", "a/../b", "./a", "a//b", "", "  ", "*.yaml", "bin/?", "a[1]",
    ".trinity/x", ".env", ".mcp.json", ".git", ".git/config", ".credentials.enc", "a\\b", "a\x00b", ".",
    "x" * 256,
])
def test_parse_refuses_bad_entries(bad):
    with pytest.raises(ValueError):
        rop.parse([bad])


@pytest.mark.parametrize("raw", ["policy.yaml", {"a": 1}, [1], [None]])
def test_parse_refuses_non_lists_of_strings(raw):
    with pytest.raises(ValueError):
        rop.parse(raw)


def test_parse_caps_the_number_of_entries():
    with pytest.raises(ValueError):
        rop.parse(["f%d" % i for i in range(rop.MAX_ENTRIES + 1)])


def test_label_round_trip_and_tolerant_read():
    v = rop.label_value(["policy.yaml", "bin"])
    assert rop.from_labels({rop.LABEL: v}) == ["policy.yaml", "bin"]
    assert rop.from_labels({}) == []
    # Labels are platform-written; a corrupt one is logged and ignored rather
    # than blocking a recreate.
    assert rop.from_labels({rop.LABEL: "not json"}) == []
    assert rop.from_labels({rop.LABEL: json.dumps(["../x"])}) == []


# --- mounts ------------------------------------------------------------------

def test_workspace_volume_is_the_rw_home_mount():
    assert rop.workspace_volume(VOLUMES) == "agent-keeper-workspace"
    assert rop.workspace_volume({"x": {"bind": HOME, "mode": "ro"}}) is None
    assert rop.workspace_volume({}) is None   # ephemeral, volume-less agent


def test_build_mounts_are_read_only_subpaths_of_the_workspace_volume():
    (m,) = rop.build_mounts("agent-keeper-workspace", ["bin"])
    assert m["Type"] == "volume"
    assert m["Source"] == "agent-keeper-workspace"
    assert m["Target"] == HOME + "/bin"
    assert m["ReadOnly"] is True
    assert m["VolumeOptions"]["Subpath"] == "bin"
    assert m["VolumeOptions"]["NoCopy"] is True


@pytest.mark.asyncio
async def test_probe_keeps_existing_paths_and_skips_missing_and_symlinked(monkeypatch):
    seen = {}

    async def fake_run(image, command=None, **kw):
        seen.update(image=image, command=command, **kw)
        return b"ok policy.yaml\nmissing tests\nsymlink bin\n"

    monkeypatch.setattr(rop, "containers_run", fake_run)
    assert await rop.existing_paths("agent-keeper-workspace", ["policy.yaml", "tests", "bin"]) == ["policy.yaml"]
    # Paths ride as positional arguments, never inside the shell text.
    cmd = seen["command"]
    assert cmd[:2] == ["sh", "-c"] and cmd[-3:] == ["policy.yaml", "tests", "bin"]
    assert "policy.yaml" not in cmd[2]
    assert seen["volumes"] == {"agent-keeper-workspace": {"bind": "/w", "mode": "ro"}}
    assert seen["network_mode"] == "none" and seen["remove"] is True
    assert seen["cap_drop"] == ["ALL"]


@pytest.mark.asyncio
async def test_resolve_without_a_declaration_never_touches_docker(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("no probe for an undeclared agent")

    monkeypatch.setattr(rop, "containers_run", boom)
    assert await rop.resolve_mounts(VOLUMES, []) == []
    assert await rop.resolve_mounts({}, ["policy.yaml"]) == []   # no workspace volume


@pytest.mark.asyncio
async def test_resolve_mounts_only_existing_paths(monkeypatch):
    async def probe(volume, paths):
        assert volume == "agent-keeper-workspace"
        return [p for p in paths if p != "tests"]

    monkeypatch.setattr(rop, "existing_paths", probe)
    mounts = await rop.resolve_mounts(VOLUMES, ["policy.yaml", "tests", "bin"])
    assert [m["Target"] for m in mounts] == [HOME + "/policy.yaml", HOME + "/bin"]


@pytest.mark.asyncio
async def test_a_failed_probe_fails_closed(monkeypatch):
    async def fail(*a, **k):
        raise RuntimeError("docker down")

    monkeypatch.setattr(rop, "containers_run", fail)
    with pytest.raises(rop.ReadOnlyPathsError):
        await rop.resolve_mounts(VOLUMES, ["policy.yaml"])


# --- the docker client: subpath mounts need API 1.45 -------------------------

def test_subpath_mounts_go_through_a_client_pinned_to_the_minimum_api(monkeypatch):
    from services import docker_utils as du

    calls = []

    class FakeContainers:
        def __init__(self, tag):
            self.tag = tag

        def run(self, image, command=None, **kw):
            calls.append(self.tag)
            return self.tag

    class FakeClient:
        def __init__(self, tag):
            self.containers = FakeContainers(tag)

    monkeypatch.setattr(du, "docker_client", FakeClient("default"))
    monkeypatch.setattr(du, "_subpath_client", lambda: FakeClient("pinned"))
    monkeypatch.setattr(du, "_cap_nano_cpus_to_host", lambda kw: None)

    du._run_container_sync("img", None, {"mounts": rop.build_mounts("v", ["bin"])})
    du._run_container_sync("img", None, {"volumes": {}})
    du._run_container_sync("img", None, {"mounts": []})
    assert calls == ["pinned", "default", "default"]
    assert rop.MIN_API_VERSION == du.SUBPATH_API_VERSION == "1.45"


# --- wiring: create and the shared recreate tail ------------------------------

class _Captured(Exception):
    pass


def _capture_run(seen):
    async def fake_run(image, command=None, **kw):
        seen.update(kw)
        raise _Captured()   # stop right at the docker call
    return fake_run


@pytest.mark.asyncio
async def test_create_labels_and_mounts_the_declared_paths(monkeypatch):
    from models import AgentConfig, User
    from services.agent_service import crud

    async def fake_resolve(volumes, paths):
        assert volumes is VOLUMES and paths == ["policy.yaml", "bin"]
        return rop.build_mounts("agent-keeper-workspace", paths)

    seen = {}
    monkeypatch.setattr(crud, "containers_run", _capture_run(seen))
    monkeypatch.setattr(rop, "resolve_mounts", fake_resolve)
    cfg = AgentConfig(name="keeper", port=2299, resources={"cpu": "1", "memory": "2g"},
                      read_only_paths=["policy.yaml", "bin"])
    user = User(id=1, username="owner", role="admin")
    with pytest.raises(Exception):
        await crud._create_agent_container(cfg, VOLUMES, {}, user, None)
    assert json.loads(seen["labels"][rop.LABEL]) == ["policy.yaml", "bin"]
    assert [m["Target"] for m in seen["mounts"]] == [HOME + "/policy.yaml", HOME + "/bin"]
    assert seen["volumes"] is VOLUMES


@pytest.mark.asyncio
async def test_create_without_a_declaration_is_unchanged(monkeypatch):
    from models import AgentConfig, User
    from services.agent_service import crud

    async def boom(*a, **k):
        raise AssertionError("no probe for an undeclared agent")

    seen = {}
    monkeypatch.setattr(crud, "containers_run", _capture_run(seen))
    monkeypatch.setattr(rop, "existing_paths", boom)
    cfg = AgentConfig(name="plain", port=2298, resources={"cpu": "1", "memory": "2g"})
    with pytest.raises(Exception):
        await crud._create_agent_container(cfg, VOLUMES, {}, User(id=1, username="o", role="admin"), None)
    assert rop.LABEL not in seen["labels"] and seen["mounts"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [True, False])
async def test_the_shared_recreate_tail_reapplies_the_label(monkeypatch, declared):
    from services.agent_service import lifecycle

    monkeypatch.setattr(lifecycle.db, "get_shared_folder_config", lambda name: None)
    monkeypatch.setattr(lifecycle.db, "get_file_sharing_enabled", lambda name: False)

    async def fake_resolve(volumes, paths):
        return rop.build_mounts("agent-keeper-workspace", paths) if paths else []

    seen = {}
    monkeypatch.setattr(lifecycle, "containers_run", _capture_run(seen))
    monkeypatch.setattr(rop, "resolve_mounts", fake_resolve)
    labels = {"trinity.agent-name": "keeper"}
    if declared:
        labels[rop.LABEL] = rop.label_value(["rules.yaml"])
    base = {"agent-keeper-workspace": {"bind": HOME, "mode": "rw"}}
    with pytest.raises(Exception):
        await lifecycle._provision_folders_and_run_agent_container(
            "keeper", image="img", env_vars={}, labels=labels, base_volumes=base,
            ssh_port=2299, cpu="1", memory="2g", full_capabilities=False)
    if declared:
        assert [m["Target"] for m in seen["mounts"]] == [HOME + "/rules.yaml"]
    else:
        assert seen["mounts"] is None


def _func(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(path.read_text(), node)
    raise AssertionError(name)


def test_create_validates_the_template_declaration_before_side_effects():
    # The create flow is not runnable without Docker; this pins that the parse
    # sits next to _check_runtime, before the MCP key, volumes and container.
    body = _func(_CRUD, "create_agent_internal") if "async def create_agent_internal" in _CRUD.read_text() else _CRUD.read_text()
    i_parse = body.index("read_only_paths.parse(")
    assert body.index("_check_runtime(config)") < i_parse < body.index("_mint_agent_mcp_key(")


def test_recovery_rebuild_reads_the_declaration_from_the_workspace_template():
    body = _func(_LIFECYCLE, "recreate_missing_container")
    assert 'read_only_paths.parse(tmpl.get("read_only_paths"))' in body
    assert "labels[read_only_paths.LABEL]" in body


def test_agent_config_carries_the_declaration():
    from models import AgentConfig
    assert AgentConfig(name="x").read_only_paths is None
