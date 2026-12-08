"""The script playbook resolver (#1512, checkpoint H2).

`script_playbook_service.resolve(agent, message)` decides whether a `/name ...`
call names a playbook whose SKILL.md declares `script: <file>`, and returns
the file to run only when its realpath stays inside the playbook folder.

Harness: `docker_service.execute_command_in_container` is replaced at the
module that owns it by a fake that RUNS the resolver's argv locally against a
tmp skills tree, so the in-container containment shell is executed for real
(symlink escapes included), not mirrored in Python.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

AGENT = "agent-1512-resolver"


@pytest.fixture
def svc():
    from services import script_playbook_service
    return script_playbook_service


class _LocalExec:
    """Runs each exec argv on this host; records every call."""

    def __init__(self, fail_first=0, fail_code=1):
        self.calls = []
        self.fail_first = fail_first
        self.fail_code = fail_code

    async def __call__(self, container_name, command, timeout=60, *, environment=None, user="developer"):
        self.calls.append((container_name, list(command), user))
        if self.fail_first > 0:
            self.fail_first -= 1
            return {"exit_code": self.fail_code, "output": "Error response from daemon", "timed_out": False}
        assert isinstance(command, list), "the resolver must pass an argv list, never a shell line"
        out = subprocess.run(command, capture_output=True, timeout=30)
        return {"exit_code": out.returncode,
                "output": (out.stdout + out.stderr).decode("utf-8", "replace"),
                "timed_out": False}


@pytest.fixture
def tree(tmp_path, monkeypatch, svc):
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setattr(svc, "SKILLS_ROOT", str(root))
    fake = _LocalExec()
    from services import docker_service
    monkeypatch.setattr(docker_service, "execute_command_in_container", fake)
    monkeypatch.setattr(docker_service, "agent_container_state", lambda name: "running")
    return root, fake


def _playbook(root, name, frontmatter, files=None, body="Do the thing.\n"):
    d = root / name
    d.mkdir()
    (d / "SKILL.md").write_text(f"---\n{frontmatter}---\n{body}" if frontmatter is not None else body)
    for rel, (content, mode) in (files or {}).items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        os.chmod(p, mode)
    return d


def _resolve(svc, message):
    return asyncio.run(svc.resolve(AGENT, message))


def _refusal(svc, message):
    with pytest.raises(svc.ScriptPlaybookRefusal) as exc:
        _resolve(svc, message)
    return exc.value


class TestNotAScriptCall:
    @pytest.mark.parametrize("message", [
        "hello", "please run /nightly", "", "   ", "/", "/-bad", "/a/b", "/../x",
        "/" + "a" * 65, "/name.with.dot", "//name",
    ])
    def test_a_message_that_names_no_playbook_costs_no_exec(self, svc, tree, message):
        _, fake = tree
        assert _resolve(svc, message) is None
        assert fake.calls == []

    def test_a_missing_playbook_is_the_model_path(self, svc, tree):
        _, fake = tree
        assert _resolve(svc, "/nope") is None
        assert len(fake.calls) == 1

    def test_a_playbook_without_a_declaration_is_the_model_path(self, svc, tree):
        root, fake = tree
        _playbook(root, "plain", "name: plain\ndescription: x\n")
        assert _resolve(svc, "/plain with 'unbalanced args") is None
        assert len(fake.calls) == 1

    def test_a_playbook_without_frontmatter_is_the_model_path(self, svc, tree):
        root, _ = tree
        _playbook(root, "bare", None)
        assert _resolve(svc, "/bare") is None


class TestScriptCall:
    def test_a_declared_script_resolves_to_its_realpath_and_argv(self, svc, tree):
        root, fake = tree
        d = _playbook(root, "nightly", "name: nightly\nscript: bin/run.sh\n",
                      {"bin/run.sh": ("#!/bin/sh\necho hi\n", 0o755)})
        call = _resolve(svc, "  /nightly --since 'last week' $(rm -rf ~) ; x")
        assert call.name == "nightly"
        assert call.script == "bin/run.sh"
        assert call.path == os.path.realpath(d / "bin" / "run.sh")
        assert call.argv == (call.path, "--since", "last week", "$(rm", "-rf", "~)", ";", "x")
        # Every exec is an argv list as the agent's own uid; the declared
        # path reaches the container only as a positional parameter.
        for container, argv, user in fake.calls:
            assert container == f"agent-{AGENT}"
            assert user == "developer"
            assert argv[:2] == ["sh", "-c"] and argv[2] in svc._CONSTANT_SCRIPTS

    def test_the_script_sha256_is_recorded_at_resolve(self, svc, tree):
        import hashlib
        root, _ = tree
        body = "#!/bin/sh\necho pinned\n"
        _playbook(root, "pinned", "script: bin/run.sh\n", {"bin/run.sh": (body, 0o755)})
        call = _resolve(svc, "/pinned")
        assert call.sha256 == hashlib.sha256(body.encode()).hexdigest()

    def test_a_check_answer_without_a_hash_is_a_resolve_failure(self, svc, tree, monkeypatch):
        root, fake = tree
        _playbook(root, "nohash", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        real = fake.__call__

        async def _short(container_name, command, timeout=60, **kw):
            if command[2] == svc._CHECK_SCRIPT:
                d = os.path.realpath(root / "nohash")
                return {"exit_code": 0, "output": f"{d}\0{d}/run.sh", "timed_out": False}
            return await real(container_name, command, timeout, **kw)
        from services import docker_service
        monkeypatch.setattr(docker_service, "execute_command_in_container", _short)
        assert _refusal(svc, "/nohash").reason == "script_resolve_failed"

    def test_no_args(self, svc, tree):
        root, _ = tree
        _playbook(root, "solo", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o700)})
        call = _resolve(svc, "/solo")
        assert call.argv == (call.path,)

    def test_a_symlink_inside_the_folder_is_allowed(self, svc, tree):
        root, _ = tree
        d = _playbook(root, "linked", "script: run.sh\n", {"real.sh": ("#!/bin/sh\n", 0o755)})
        os.symlink(d / "real.sh", d / "run.sh")
        assert _resolve(svc, "/linked").path == os.path.realpath(d / "real.sh")


class TestRefusals:
    @pytest.mark.parametrize("decl", [
        "script: ''\n", "script: '   '\n", "script: null\n", "script: 5\n",
        "script: [a.sh]\n", "script: /bin/sh\n", "script: ../other/run.sh\n",
        "script: bin/../../x.sh\n", "script: \"a\\0b\"\n",
    ])
    def test_an_invalid_declaration_is_refused(self, svc, tree, decl):
        root, _ = tree
        _playbook(root, "bad", decl)
        assert _refusal(svc, "/bad").reason == "script_declaration_invalid"

    def test_unparseable_frontmatter_that_declares_a_script_is_refused(self, svc, tree):
        root, _ = tree
        _playbook(root, "broken", "script: run.sh\nscript: other.sh\n")  # duplicate key
        assert _refusal(svc, "/broken").reason == "script_declaration_invalid"

    def test_unparseable_frontmatter_without_a_script_line_is_the_model_path(self, svc, tree):
        root, _ = tree
        _playbook(root, "odd", "name: a\nname: b\n")
        assert _resolve(svc, "/odd") is None

    def test_a_symlink_out_of_the_folder_is_refused(self, svc, tree, tmp_path):
        root, _ = tree
        outside = tmp_path / "evil.sh"
        outside.write_text("#!/bin/sh\n")
        os.chmod(outside, 0o755)
        d = _playbook(root, "escape", "script: run.sh\n")
        os.symlink(outside, d / "run.sh")
        assert _refusal(svc, "/escape").reason == "script_outside_playbook"

    def test_a_sibling_folder_sharing_the_prefix_is_outside(self, svc, tree):
        root, _ = tree
        _playbook(root, "pb-other", None, {"run.sh": ("#!/bin/sh\n", 0o755)})
        d = _playbook(root, "pb", "script: run.sh\n")
        os.symlink(root / "pb-other" / "run.sh", d / "run.sh")
        assert _refusal(svc, "/pb").reason == "script_outside_playbook"

    def test_a_missing_file_is_refused(self, svc, tree):
        root, _ = tree
        _playbook(root, "gone", "script: run.sh\n")
        assert _refusal(svc, "/gone").reason == "script_not_found"

    def test_a_directory_is_not_a_script(self, svc, tree):
        root, _ = tree
        d = _playbook(root, "dir", "script: sub\n")
        (d / "sub").mkdir()
        assert _refusal(svc, "/dir").reason == "script_not_found"

    def test_a_file_that_is_not_executable_is_refused(self, svc, tree):
        root, _ = tree
        _playbook(root, "noexec", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o644)})
        assert _refusal(svc, "/noexec").reason == "script_not_executable"

    @pytest.mark.parametrize("rest", ["'unbalanced", " ".join(["a"] * 65), "x" * 8193])
    def test_bad_arguments_are_refused(self, svc, tree, rest):
        root, _ = tree
        _playbook(root, "args", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        assert _refusal(svc, f"/args {rest}").reason == "script_args_invalid"

    def test_a_nul_in_the_arguments_is_refused(self, svc, tree):
        root, _ = tree
        _playbook(root, "nul", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        assert _refusal(svc, "/nul a\x00b").reason == "script_args_invalid"


class TestFolderSymlink:
    """Review item 3: a playbook folder that is itself a symlink is refused
    by name — its realpath would otherwise become the containment root, so
    a link to any directory would pass the check."""

    def test_a_symlinked_playbook_folder_is_refused(self, svc, tree, tmp_path):
        root, _ = tree
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _playbook(elsewhere, "real", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        os.symlink(elsewhere / "real", root / "linked")
        refusal = _refusal(svc, "/linked")
        assert refusal.reason == "script_outside_playbook"
        assert "symlink" in refusal.detail

    def test_a_symlinked_folder_inside_the_skills_root_is_refused_too(self, svc, tree):
        root, _ = tree
        _playbook(root, "real", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        os.symlink(root / "real", root / "alias")
        assert _refusal(svc, "/alias").reason == "script_outside_playbook"
        # The real folder still resolves.
        assert _resolve(svc, "/real").name == "real"


class TestReadFailure:
    def test_one_failed_read_is_retried(self, svc, tree):
        root, fake = tree
        _playbook(root, "flaky", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        fake.fail_first = 1
        assert _resolve(svc, "/flaky").name == "flaky"

    def test_two_failed_reads_fail_the_call_never_the_model_path(self, svc, tree):
        root, fake = tree
        _playbook(root, "down", "name: down\n")
        fake.fail_first = 2
        refusal = _refusal(svc, "/down")
        assert refusal.reason == "script_resolve_failed"
        assert len(fake.calls) == 2

    def test_a_timed_out_read_is_a_failure(self, svc, tree, monkeypatch):
        async def _timeout(*a, **k):
            return {"exit_code": 124, "output": "", "timed_out": True}
        from services import docker_service
        monkeypatch.setattr(docker_service, "execute_command_in_container", _timeout)
        assert _refusal(svc, "/any").reason == "script_resolve_failed"

    def test_a_failed_containment_check_is_a_failure(self, svc, tree, monkeypatch):
        root, fake = tree
        _playbook(root, "half", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        real = fake.__call__

        async def _second_fails(container_name, command, timeout=60, **kw):
            if command[2] == svc._CHECK_SCRIPT:
                return {"exit_code": 1, "output": "daemon", "timed_out": False}
            return await real(container_name, command, timeout, **kw)
        from services import docker_service
        monkeypatch.setattr(docker_service, "execute_command_in_container", _second_fails)
        assert _refusal(svc, "/half").reason == "script_resolve_failed"

    def test_a_containment_answer_outside_the_folder_is_refused_backend_side(self, svc, tree, monkeypatch):
        """Defence in depth: the backend re-checks the path the container returned."""
        root, fake = tree
        _playbook(root, "lie", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        real = fake.__call__

        async def _lying(container_name, command, timeout=60, **kw):
            if command[2] == svc._CHECK_SCRIPT:
                return {"exit_code": 0, "output": f"{root}/lie\0/etc/passwd\0{'a' * 64}",
                        "timed_out": False}
            return await real(container_name, command, timeout, **kw)
        from services import docker_service
        monkeypatch.setattr(docker_service, "execute_command_in_container", _lying)
        assert _refusal(svc, "/lie").reason == "script_outside_playbook"


class TestStoppedAgent:
    """Ruling 2026-12-08 (1): a call to an agent whose container is not
    running keeps today's answer for that door — the resolver is not asked.
    `script_resolve_failed` is kept for a RUNNING container whose read fails
    twice."""

    @pytest.mark.parametrize("state", ["stopped", "missing"])
    def test_a_container_that_is_not_running_is_not_asked(self, svc, tree, monkeypatch, state):
        root, fake = tree
        _playbook(root, "nightly", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        from services import docker_service
        asked = []
        monkeypatch.setattr(docker_service, "agent_container_state",
                            lambda name: asked.append(name) or state)
        assert _resolve(svc, "/nightly") is None
        assert asked == [AGENT]
        assert fake.calls == []

    def test_a_running_container_whose_read_fails_twice_is_refused(self, svc, tree):
        root, fake = tree
        _playbook(root, "nightly", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        fake.fail_first = 2
        assert _refusal(svc, "/nightly").reason == "script_resolve_failed"
        assert len(fake.calls) == 2

    def test_docker_unreadable_is_not_read_as_stopped(self, svc, tree, monkeypatch):
        """`None` = Docker could not be asked: not proof the agent is stopped,
        so the read is tried and its failure is named, never a model turn."""
        root, fake = tree
        from services import docker_service
        monkeypatch.setattr(docker_service, "agent_container_state", lambda name: None)
        fake.fail_first = 2
        assert _refusal(svc, "/anything").reason == "script_resolve_failed"

    def test_a_message_that_names_no_playbook_does_not_ask_docker(self, svc, tree, monkeypatch):
        from services import docker_service
        asked = []
        monkeypatch.setattr(docker_service, "agent_container_state", lambda name: asked.append(name))
        assert _resolve(svc, "hello") is None
        assert asked == []


class TestNameMatchesFolder:
    """Review H6 (ruled): a script playbook answers to its folder only, so a
    frontmatter `name` that differs from the folder is refused — never a
    model turn under the other name."""

    def test_a_script_playbook_named_unlike_its_folder_is_refused(self, svc, tree):
        root, _fake = tree
        _playbook(root, "nightly", "name: alias\nscript: run.sh\n",
                  {"run.sh": ("#!/bin/sh\necho hi\n", 0o755)})
        refusal = _refusal(svc, "/nightly")
        assert refusal.reason == "script_declaration_invalid"
        assert "name" in refusal.detail

    def test_a_model_playbook_named_unlike_its_folder_is_unchanged(self, svc, tree):
        root, _fake = tree
        _playbook(root, "plainer", "name: other\ndescription: x\n")
        assert _resolve(svc, "/plainer") is None


class TestS3LinkedAncestorAndHardLink:
    """Security pass S3: the folder's real path must equal its literal path
    (a linked ancestor moves the containment root), and a script file with
    more than one hard link is refused by name."""

    def test_a_linked_ancestor_is_refused(self, svc, tree, tmp_path, monkeypatch):
        root, _ = tree
        real_root = tmp_path / "real-skills"
        real_root.mkdir()
        _playbook(real_root, "pb", "script: run.sh\n", {"run.sh": ("#!/bin/sh\n", 0o755)})
        linked_root = tmp_path / "linked-skills"
        os.symlink(real_root, linked_root)
        monkeypatch.setattr(svc, "SKILLS_ROOT", str(linked_root))
        refusal = _refusal(svc, "/pb")
        assert refusal.reason == "script_outside_playbook"
        assert "real path" in refusal.detail

    def test_a_hard_linked_script_is_refused_by_name(self, svc, tree, tmp_path):
        root, _ = tree
        outside = tmp_path / "outside.sh"
        outside.write_text("#!/bin/sh\necho elsewhere\n")
        os.chmod(outside, 0o755)
        d = _playbook(root, "hard", "script: run.sh\n")
        os.link(outside, d / "run.sh")
        refusal = _refusal(svc, "/hard")
        assert refusal.reason == "script_outside_playbook"
        assert "hard link" in refusal.detail
