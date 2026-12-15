"""GitLab git sync behaviour (requirements/github.md §11.22).

* Initialize without pushing the default branch (protected branches):
  remote default present / empty remote, never `--force`, working branch only.
* The first commit message survives the `bash -c "..."` wrapper's shlex
  split (docker-py), on both paths.
* The git host is pinned in the running container for a non-github.com host,
  and NOT touched on a default GitHub install.
* Per-agent host: `update_remote_pat` repoints origin to the agent's OWN host,
  the recreate env carries it, the credential helper reads the pin first.
* Nested GitLab paths survive origin parsing.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = str(_ROOT / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

_ENV = (
    "TRINITY_GIT_PROVIDER",
    "TRINITY_GIT_BASE_URL",
    "TRINITY_GIT_API_BASE",
    "TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH",
)


_MONKEYPATCH = None


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    global _MONKEYPATCH
    _MONKEYPATCH = monkeypatch  # _load_provisioning stubs and evicts through it
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _load_provisioning():
    """services.git_service.provisioning with docker/redis/database mocked
    (the test_github_init_push.py pattern)."""
    mock_modules = {}
    for mod in [
        "docker", "docker.errors", "docker.types",
        "redis", "redis.asyncio",
        "database",
        "services.docker_service",
    ]:
        mock_modules[mod] = Mock()
    mock_modules["database"].db = Mock()
    mock_modules["database"].AgentGitConfig = Mock
    mock_modules["database"].GitSyncResult = Mock
    from module_split_guard import evict

    mp = _MONKEYPATCH
    for name, stub in mock_modules.items():
        mp.setitem(sys.modules, name, stub)
    evict(mp, "services.git_service")
    import services.git_service.provisioning as prov
    import services.git_service.remotes as remotes
    return prov, remotes


class _FakeExec:
    """Records every exec; answers the sweep, the origin probe and verify."""

    def __init__(self, remote_has_default: bool, default_branch: str = "main"):
        self.remote_has_default = remote_has_default
        self.default_branch = default_branch
        self.calls: list[str] = []
        self.raw: list[tuple] = []

    async def __call__(self, container_name, command, timeout=60, *, environment=None, user="developer"):
        self.raw.append((command, user))
        if "TRINITY_SCRUB" in command or "base64 -d" in command:
            return {"exit_code": 0, "output": (
                "TRINITY_SCRUB_REPORT remotes_scrubbed=0 harvested=0 seeded=1 "
                "refused=0 gitmodules_hits=0 helper_ok=1 competing_helpers=0")}
        inner = command
        if " && " in command:
            inner = command.split(" && ", 1)[1].rstrip('"')
        self.calls.append(inner)
        if f"git rev-parse --verify origin/{self.default_branch}" in inner:
            return {"exit_code": 0 if self.remote_has_default else 1, "output": ""}
        if "git rev-parse --verify origin/" in inner:
            return {"exit_code": 1, "output": ""}
        if "git rev-parse --git-dir" in inner:
            return {"exit_code": 0, "output": ".git"}
        return {"exit_code": 0, "output": ""}


def _run_init(prov, remotes, fake, **kwargs):
    import asyncio

    async def _detect(_c):
        return "/home/developer"

    with patch.object(prov, "execute_command_in_container", fake), \
            patch.object(remotes, "execute_command_in_container", fake), \
            patch.object(prov.gitignore, "execute_command_in_container", fake), \
            patch.object(prov.token_scrub, "execute_command_in_container", fake), \
            patch.object(prov.initial_push, "execute_command_in_container", fake), \
            patch.object(prov.gitignore, "_detect_git_dir", _detect), \
            patch.object(prov, "_agent_server_sees_repo", AsyncMock(return_value=True)):
        return asyncio.run(prov.initialize_git_in_container(
            agent_name="cornelius",
            github_repo="group/sub/team/project",
            github_pat="glpat-test",
            create_working_branch=False,
            working_branch="trinity/cornelius/abc12345",
            **kwargs,
        ))


def _pushes(fake):
    return [c for c in fake.calls if "git push" in c]


class TestNeverPushDefaultBranch:
    def test_remote_default_exists_bases_working_branch_on_it_and_pushes_only_it(self):
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True, default_branch="develop")
        result = _run_init(prov, remotes, fake, never_push_default_branch=True,
                           default_branch="develop", base_url="https://gitlab.com")
        assert result.success, result.error
        assert result.working_branch == "trinity/cornelius/abc12345"
        assert "git reset origin/develop" in fake.calls
        assert _pushes(fake) == ["git push -u origin trinity/cornelius/abc12345"]
        assert not any("--force" in c for c in fake.calls)
        checkout = fake.calls.index("git checkout -b trinity/cornelius/abc12345")
        assert fake.calls.index("git reset origin/develop") < checkout
        assert any(c.startswith("git commit") for c in fake.calls[:checkout])

    def test_empty_remote_pushes_only_the_working_branch_never_force(self):
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=False)
        result = _run_init(prov, remotes, fake, never_push_default_branch=True,
                           base_url="https://gitlab.com")
        assert result.success, result.error
        assert not any(c.startswith("git reset") for c in fake.calls)
        assert _pushes(fake) == ["git push -u origin trinity/cornelius/abc12345"]
        assert not any("--force" in c or "origin main" in c for c in fake.calls)

    @pytest.mark.parametrize("bad", ['main"; id; "', "main$(id)", "ma`id`in", "-x"])
    def test_a_default_branch_with_shell_characters_is_refused(self, bad):
        """The default branch name comes from the provider API (the project
        owner); it must never reach the two-level shell wrapper."""
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        result = _run_init(prov, remotes, fake, never_push_default_branch=True,
                           base_url="https://gitlab.com", default_branch=bad)
        assert not result.success and "Branch name" in result.error
        assert not any(bad and bad in c for c in fake.calls)
        assert _pushes(fake) == []

    def test_working_branch_push_failure_fails_the_init(self):
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        inner_call = fake.__call__

        async def failing(container_name, command, timeout=60, *, environment=None, user="developer"):
            if "git push -u origin trinity/" in command:
                fake.calls.append("PUSH")
                return {"exit_code": 1, "output": "remote: rejected"}
            return await inner_call(container_name, command, timeout, environment=environment, user=user)

        result = _run_init(prov, remotes, failing, never_push_default_branch=True,
                           base_url="https://gitlab.com")
        assert not result.success and "git push -u origin trinity/" in result.error

    def test_setting_defaults_on_for_a_gitlab_platform(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        assert _run_init(prov, remotes, fake).success
        assert _pushes(fake) == ["git push -u origin trinity/cornelius/abc12345"]

    def test_github_default_still_pushes_main_as_before(self):
        """GitHub path unchanged: push main (force only on an empty remote),
        then the working branch."""
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        assert _run_init(prov, remotes, fake).success
        assert _pushes(fake) == ["git push -u origin main",
                                 "git push -u origin trinity/cornelius/abc12345"]
        fake = _FakeExec(remote_has_default=False)
        assert _run_init(prov, remotes, fake).success
        assert _pushes(fake)[0] == "git push -u origin main --force"


class TestHostPin:
    def test_non_github_host_is_pinned_as_root_before_the_sweep(self):
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        _run_init(prov, remotes, fake, never_push_default_branch=True,
                  base_url="https://gitlab.com")
        pins = [i for i, (cmd, user) in enumerate(fake.raw) if "/etc/trinity/git-base-url" in cmd]
        sweeps = [i for i, (cmd, _u) in enumerate(fake.raw) if "base64 -d" in cmd]
        assert pins and fake.raw[pins[0]][1] == "root"
        assert "https://gitlab.com" in fake.raw[pins[0]][0]
        assert pins[0] < sweeps[0]
        assert any("https://gitlab.com/group/sub/team/project.git" in c for c, _u in fake.raw)

    def test_default_github_install_writes_no_pin(self):
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        _run_init(prov, remotes, fake)
        assert not any("/etc/trinity/git-base-url" in c for c, _u in fake.raw)
        assert any("https://github.com/group/sub/team/project.git" in c for c, _u in fake.raw)

    def test_pin_refuses_an_unexpected_value(self):
        import asyncio
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        with patch.object(remotes, "execute_command_in_container", fake):
            assert asyncio.run(remotes.pin_container_git_base_url("a", "https://x.com/$(id)")) is False
        assert fake.raw == []


class TestInitialCommitMessage:
    @pytest.mark.parametrize("never_push", [False, True])
    def test_message_survives_the_wrapper_split(self, never_push):
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)
        _run_init(prov, remotes, fake, never_push_default_branch=never_push)
        raw_commit = next(cmd for cmd, _u in fake.raw if "git commit" in cmd)
        argv = shlex.split(raw_commit)  # what docker-py hands the container
        assert argv[:2] == ["bash", "-c"] and len(argv) == 3
        bash_words = shlex.split(argv[2].split(" && ", 1)[1].split(" || ")[0])
        assert bash_words == ["git", "commit", "-m", "Initial commit from Trinity Agent"]
        assert "|| echo 'Nothing to commit'" in argv[2]


class TestPerAgentHost:
    def test_update_remote_pat_uses_the_agents_own_host(self, monkeypatch):
        """Cornelius before rebinding: a NULL row on a GitLab platform keeps
        github.com; a GitLab-bound row uses gitlab.com."""
        import asyncio
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        prov, remotes = _load_provisioning()
        fake = _FakeExec(remote_has_default=True)

        async def _detect(_c):
            return "/home/developer"

        for stored, expected in ((None, "https://github.com/Abilityai/cornelius.git"),
                                 ("https://gitlab.com", "https://gitlab.com/Abilityai/cornelius.git")):
            fake.raw.clear()
            remotes.db.get_git_config = Mock(return_value=SimpleNamespace(git_base_url=stored))
            with patch.object(remotes, "execute_command_in_container", fake), \
                    patch.object(remotes.gitignore, "_detect_git_dir", _detect), \
                    patch.object(remotes.token_scrub, "write_container_github_pat", AsyncMock(return_value=True)), \
                    patch.object(remotes.token_scrub, "scrub_git_remote_tokens", AsyncMock(return_value={"helper_ok": 1})):
                assert asyncio.run(remotes.update_remote_pat("cornelius", "tok", "Abilityai/cornelius"))
            assert any(expected in cmd for cmd, _u in fake.raw), fake.raw

    def test_nested_origin_path_is_kept_whole(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        _prov, remotes = _load_provisioning()
        assert remotes._parse_repo_from_remote_url(
            "https://oauth2:tok@gitlab.com/group/sub/team/project.git") == "group/sub/team/project"
        assert remotes._parse_repo_from_remote_url(
            "https://github.com/Abilityai/cornelius.git") == "Abilityai/cornelius"

    def test_base_path_prefix_is_not_part_of_the_repo(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://git.example.com/gitlab")
        monkeypatch.setenv("TRINITY_GIT_PROVIDER", "gitlab")
        _prov, remotes = _load_provisioning()
        assert remotes._parse_repo_from_remote_url(
            "https://git.example.com/gitlab/team/proj.git") == "team/proj"

    def test_reserve_records_a_non_default_host_and_probes_it(self, monkeypatch):
        import asyncio
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        prov, _r = _load_provisioning()
        seen = {}

        async def _probe(repo, branch, base_url=None):
            seen["base"] = base_url
            return False

        prov.db.create_git_config = Mock(return_value=object())
        with patch.object(prov, "check_remote_branch_exists", _probe):
            asyncio.run(prov.reserve_and_generate_instance_id(
                "a", "g/p", git_base_url="https://gitlab.com"))
        assert seen["base"] == "https://gitlab.com"
        assert prov.db.create_git_config.call_args.kwargs["git_base_url"] == "https://gitlab.com"

    def test_reserve_on_github_passes_no_new_arguments(self):
        import asyncio
        prov, _r = _load_provisioning()

        async def _probe(repo, branch):  # the pre-§11.22 two-argument shape
            return False

        prov.db.create_git_config = Mock(return_value=object())
        with patch.object(prov, "check_remote_branch_exists", _probe):
            asyncio.run(prov.reserve_and_generate_instance_id("a", "o/r"))
        assert "git_base_url" not in prov.db.create_git_config.call_args.kwargs


# ---------------------------------------------------------------------------
# lifecycle._apply_git_env_from_db — the recreate env carries the row's host
# ---------------------------------------------------------------------------


def _apply_env(monkeypatch, row, env, pat_gate="effective"):
    from services.agent_service import lifecycle

    monkeypatch.setattr(lifecycle.db, "get_git_config", lambda name: row, raising=False)
    monkeypatch.setattr(lifecycle.db, "get_agent_github_pat", lambda name: None, raising=False)
    import routers.git as rgit
    monkeypatch.setattr(rgit, "get_github_pat_for_agent", lambda name: "", raising=False)
    lifecycle._apply_git_env_from_db("cornelius", env, pat_gate=pat_gate)
    return env


def _row(**kw):
    base = dict(github_repo="Abilityai/cornelius", source_mode=True, source_branch="main",
                auto_sync_enabled=False, pull_sync_enabled=False, git_base_url=None)
    base.update(kw)
    return base


class TestRecreateEnv:
    def test_github_install_unchanged(self, monkeypatch):
        env = _apply_env(monkeypatch, _row(), {"TRINITY_GIT_BASE_URL": "stale"})
        assert "TRINITY_GIT_BASE_URL" not in env

    def test_gitlab_platform_keeps_a_github_bound_agent_on_github(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        env = _apply_env(monkeypatch, _row(), {})
        assert "TRINITY_GIT_BASE_URL" not in env  # container default: github.com

    def test_gitlab_bound_agent_gets_gitlab_even_without_a_carried_repo(self, monkeypatch):
        """The Initialize row shape: no GITHUB_REPO baked, no per-agent PAT —
        the introduce-guard returns early, but the host is still set."""
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        env = _apply_env(monkeypatch, _row(git_base_url="https://gitlab.com"), {},
                         pat_gate="per_agent_only")
        assert env.get("TRINITY_GIT_BASE_URL") == "https://gitlab.com"
        assert "GITHUB_REPO" not in env



# ---------------------------------------------------------------------------
# The credential helper reads the pin before the env (real script, sh)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
class TestHelperPin:
    def _run(self, tmp_path, pin_value, env_base, host):
        from services.git_credential_helper import HELPER_SCRIPT

        pin = tmp_path / "git-base-url"
        script = HELPER_SCRIPT.replace("/etc/trinity/git-base-url", str(pin))
        if pin_value is not None:
            pin.write_text(pin_value + "\n")
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        (home / ".env").write_text("GITHUB_PAT=tok123\n")
        path = tmp_path / "helper.sh"
        path.write_text(script)
        env = {"PATH": os.environ["PATH"], "TRINITY_AGENT_HOME": str(home)}
        if env_base:
            env["TRINITY_GIT_BASE_URL"] = env_base
        out = subprocess.run(["sh", str(path), "get"], input=f"protocol=https\nhost={host}\n\n",
                             capture_output=True, text=True, env=env, timeout=10)
        return out.stdout

    def test_pin_wins_over_a_stale_env(self, tmp_path):
        assert "password=tok123" in self._run(tmp_path, "https://gitlab.com", None, "gitlab.com")
        assert self._run(tmp_path, "https://gitlab.com", None, "github.com") == ""

    def test_no_pin_keeps_the_env_answer(self, tmp_path):
        assert "password=tok123" in self._run(tmp_path, None, None, "github.com")
        assert self._run(tmp_path, None, None, "gitlab.com") == ""

