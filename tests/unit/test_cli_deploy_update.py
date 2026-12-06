"""`trinity deploy --update` updates an existing agent in place (update-local).

FAST TESTS - No backend required (the HTTP client is stubbed).
"""

from pathlib import Path

import pytest
from click.testing import CliRunner

from trinity_cli.main import cli
from trinity_cli.commands import deploy as deploy_cmd

pytestmark = pytest.mark.unit


class _Client:
    calls = []

    def __init__(self, *a, **kw):
        pass

    def post(self, path, json=None):
        _Client.calls.append((path, json))
        if path.endswith("/update-local"):
            return {"status": "success", "agent_name": "bot-2", "files_written": 3,
                    "files_removed": ["old.md"], "restarted": True, "verified": True, "warnings": []}
        return {"status": "success", "agent": {"name": "bot-3"}, "versioning": {}}


@pytest.fixture
def agent_dir(tmp_path, monkeypatch):
    d = tmp_path / "bot"
    d.mkdir()
    (d / "template.yaml").write_text("name: bot\nresources:\n  cpu: '1'\n  memory: 1g\n")
    (d / "CLAUDE.md").write_text("# bot\n")
    monkeypatch.setattr(deploy_cmd, "TrinityClient", _Client)
    monkeypatch.setattr(deploy_cmd, "get_instance_url", lambda p: "http://localhost:8000")
    monkeypatch.setattr(deploy_cmd, "_resolve_profile_name", lambda p: "default")
    _Client.calls = []
    return d


def test_update_posts_to_the_agents_update_local_route(agent_dir):
    r = CliRunner().invoke(cli, ["deploy", str(agent_dir), "--update", "--name", "bot-2"])
    assert r.exit_code == 0, r.output
    path, body = _Client.calls[0]
    assert path == "/api/agents/bot-2/update-local"
    assert body["require_manifest"] is True and body["archive"]
    assert "name" not in body
    assert "updated" in r.output and "restarted: True" in r.output
    assert not (Path(agent_dir) / ".trinity-remote.yaml").exists()


def test_plain_deploy_still_uses_deploy_local(agent_dir):
    r = CliRunner().invoke(cli, ["deploy", str(agent_dir)])
    assert r.exit_code == 0, r.output
    assert _Client.calls[0][0] == "/api/agents/deploy-local"


def test_update_without_a_name_uses_the_deployed_version_from_tracking(agent_dir):
    (Path(agent_dir) / ".trinity-remote.yaml").write_text(
        "instance: http://localhost:8000\nagent: bot\ndeployed_agent: bot-2\nprofile: default\n")
    r = CliRunner().invoke(cli, ["deploy", str(agent_dir), "--update"])
    assert r.exit_code == 0, r.output
    assert _Client.calls[0][0] == "/api/agents/bot-2/update-local"


def test_update_without_a_name_refuses_a_tracking_file_with_only_the_base_name(agent_dir):
    # Older tracking files record versioning.base_name ("bot"), which may be a stopped
    # older version while the live agent is bot-2: never update that silently.
    (Path(agent_dir) / ".trinity-remote.yaml").write_text(
        "instance: http://localhost:8000\nagent: bot\nprofile: default\n")
    r = CliRunner().invoke(cli, ["deploy", str(agent_dir), "--update"])
    assert r.exit_code == 2
    assert "--name" in r.output
    assert _Client.calls == []


def test_update_without_a_name_or_tracking_refuses(agent_dir):
    r = CliRunner().invoke(cli, ["deploy", str(agent_dir), "--update"])
    assert r.exit_code == 2
    assert "--name" in r.output
    assert _Client.calls == []


def test_deploy_records_the_deployed_version_in_tracking(agent_dir):
    r = CliRunner().invoke(cli, ["deploy", str(agent_dir)])
    assert r.exit_code == 0, r.output
    import yaml
    t = yaml.safe_load((Path(agent_dir) / ".trinity-remote.yaml").read_text())
    assert t["deployed_agent"] == "bot-3"


def test_update_refuses_repo(agent_dir):
    r = CliRunner().invoke(cli, ["deploy", "--repo", "user/repo", "--update"])
    assert r.exit_code == 2
