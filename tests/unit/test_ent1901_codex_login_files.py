"""Codex's login files stay out of an agent's repository
(abilityai/trinity-enterprise#1901).

The platform keeps a Codex agent's login files in CODEX_HOME (`~/.tmp/codex`); the
CLI's default folder is `~/.codex`. There, `auth.json` (the Codex login) and
`.credentials.json` (the tokens of MCP servers signed in from Codex) are in the
protected ignore rules, are taken out of the index at an agent's start and at a
Push, and take the owner tier to read.

The Git tests run the shipped commands against a real temporary repository, as
`test_ent1845_conversations_not_committed.py` does. The start tests go through
`merge_gitignore_after_clone` itself and through the real notice builder.
"""
import asyncio
import importlib.util
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the sibling below, as `_route_census`

from test_ent1373_uploaded_documents_ignored import (  # noqa: E402
    _init_repo, _load_clone, _load_gitignore, _merge, _run_shell, _staged, _write,
)

_ROOT = Path(__file__).resolve().parents[2]
_POLICY_COPIES = (
    "src/backend/services/file_path_policy.py",
    "docker/base-image/agent_server/file_path_policy.py",
    "docker/base-image/hooks/file_path_policy.py",
)

LOGIN, TOKENS = LOGINS = (".codex/auth.json", ".codex/.credentials.json")
NEIGHBOURS = (".codex/config.toml", ".codex/prompts/p.md", ".codex/auth.json.example", ".codex/auth.toml")
AUTHORED = (*NEIGHBOURS, "docs/auth.json", "docs/.credentials.json", "notes.md")
ENV = ".env"
CHAT = ".codex/sessions/2026/12/01/rollout-1.jsonl"
DOC = "inbox/ada-1a2b3c4d/contract.pdf"
OLD_COPY, LIVE_COPY = "old copy", "live copy"
_REAL_GIT = f'exec {shlex.quote(shutil.which("git"))} "$@"'
_RM_DOES_NOTHING = 'for a in "$@"; do [ "$a" = rm ] && exit 0; done\n' + _REAL_GIT
_INDEX_UNREADABLE_AFTER_RM = (
    'for a in "$@"; do [ "$a" = rm ] && { : > "$0.rm"; exit 1; }; done\n'
    '[ -e "$0.rm" ] && exit 128\n' + _REAL_GIT)


def _tracked(git):
    return set(git("ls-files").stdout.splitlines())


def _commit(repo, git, *paths):
    for rel in paths:
        _write(repo, rel, OLD_COPY)
    git("add", "-f", "--", *paths)
    git("commit", "-q", "-m", "before the rule")


@pytest.fixture(params=[(LOGIN,), (TOKENS,), LOGINS], ids=["login", "tokens", "both"])
def logins(request):
    """Which of the two files the agent has."""
    return request.param


@pytest.fixture(params=["image with the guard", "image without the guard"])
def image(request, tmp_path):
    """Applied after the module is loaded: which agent server the container has."""
    def apply(gs, monkeypatch):
        if not apply.guarded:
            _no_guard(gs, monkeypatch, tmp_path)
    apply.guarded = request.param == "image with the guard"
    return apply


def _no_guard(gs, monkeypatch, tmp_path):
    old = tmp_path / "old-git.py"
    old.write_text("def something_else(): ...\n")
    monkeypatch.setattr(gs, "_SETTINGS_GUARD_PROBE_PATH", str(old))


@pytest.fixture
def notices(monkeypatch):
    """What the platform-alert seam is asked to file, by the real builder."""
    filed = []
    fake = types.ModuleType("services.platform_alerts")
    fake.observe = lambda agent, kind, key, **kw: filed.append({"agent": agent, "kind": kind, **kw}) or "created"
    monkeypatch.setitem(sys.modules, "services.platform_alerts", fake)
    import services
    monkeypatch.setattr(services, "platform_alerts", fake, raising=False)
    return filed


def _container_exec(fails=None, path=None):
    """Each container exec, run here. `fails(command)` true makes that exec raise,
    as a timed-out one does; `path` is a folder searched for programs first."""
    env = {**os.environ, "PATH": f"{path}{os.pathsep}{os.environ['PATH']}"} if path else None

    async def run(*, container_name, command, timeout):
        if fails and fails(command):
            raise asyncio.TimeoutError()
        done = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=15, env=env)
        return {"exit_code": done.returncode, "output": done.stdout + done.stderr}
    return run


def _push(gs, monkeypatch, repo, *, path=None):
    """The part of a Push on `repo` that untracks files and tells the owner."""
    monkeypatch.setattr(gs, "_detect_git_dir", AsyncMock(return_value=str(repo)))
    monkeypatch.setattr(gs, "execute_command_in_container", _container_exec(path=path))
    sweep = asyncio.run(gs._migrate_workspace_gitignore("a1"))
    asyncio.run(gs.gitignore_sweep._emit_gitignore_untracked_alert("a1", sweep))
    return sweep


def _program(folder, name, script):
    """A stand-in for `name`, found first when `folder` is on the path."""
    _write(folder, name, f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)


def _start(gs, gc, monkeypatch, repo, *, fails=None, path=None, **kwargs):
    """An agent start on `repo`: the real function."""
    monkeypatch.setattr(gc, "_gitignore_merge_semaphore", asyncio.Semaphore(8))
    monkeypatch.setattr(gc, "_probe_agent_server_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(gc, "_container_has_git_dir", AsyncMock(return_value=True))
    monkeypatch.setattr(gs, "_git_toplevel", AsyncMock(return_value=str(repo)))
    monkeypatch.setattr(gc, "execute_command_in_container", _container_exec(fails, path))
    kwargs = kwargs or {"untrack_personal_files": True}
    asyncio.run(gc.merge_gitignore_after_clone("a1", **kwargs))


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo, _init_repo(repo)


# --- the ignore rule ---------------------------------------------------------

@pytest.mark.parametrize("own_rules", [
    (), tuple(f"!{p}" for p in LOGINS), tuple(f"!/{p}" for p in LOGINS), ("!.codex/", "!.codex/**"),
    ("!auth.json", "!.credentials.json"), ("!*.json",),
], ids=["none", "the-files", "anchored", "the-folder", "the-names", "every-json"])
def test_add_all_leaves_the_login_files_out(tmp_path, monkeypatch, own_rules):
    """In the protected part: no rule in the repository's top-level `.gitignore`
    brings them back. What people write under `.codex/` keeps syncing."""
    gs = _load_gitignore(monkeypatch)
    git = _init_repo(tmp_path)
    for rel in (*LOGINS, *AUTHORED):
        _write(tmp_path, rel)
    if own_rules:
        (tmp_path / ".gitignore").write_text("\n".join(own_rules) + "\n")
    _merge(gs, tmp_path)
    git("add", "-A")
    assert _staged(git) == {".gitignore", *AUTHORED}


# --- a committed copy --------------------------------------------------------

def _write_all(repo, paths, content):
    for rel in paths:
        _write(repo, rel, content)


def _stat(repo, paths):
    """What a change to a file on disk would alter."""
    return [((repo / rel).read_text(), (s := (repo / rel).stat()).st_ino, s.st_mode, s.st_mtime_ns)
            for rel in paths]


def test_a_push_takes_committed_login_files_out(tmp_path, monkeypatch, image, logins):
    gs = _load_gitignore(monkeypatch)
    image(gs, monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins, *AUTHORED)
    _write_all(repo, logins, LIVE_COPY)
    before = _stat(repo, logins)
    _merge(gs, repo)
    out = _run_shell(gs._build_rm_cached_ignored_command(str(repo)), repo)
    assert set(gs.gitignore_sweep._parse_gitignore_sweep("", out).removed) == set(logins)
    assert _tracked(git) == set(AUTHORED)
    assert _stat(repo, logins) == before


def test_a_push_takes_out_copies_that_were_staged_and_then_changed(tmp_path, monkeypatch, image, logins):
    """And the commit the same Push makes does not hold them."""
    gs = _load_gitignore(monkeypatch)
    image(gs, monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins, "node_modules/p/i.js", *AUTHORED)
    _write_all(repo, logins, "staged copy")
    git("add", *logins)
    _write_all(repo, logins, LIVE_COPY)
    before = _stat(repo, logins)
    _merge(gs, repo)
    out = _run_shell(gs._build_rm_cached_ignored_command(str(repo)), repo)
    removed = gs.gitignore_sweep._parse_gitignore_sweep("", out).removed
    assert set(removed) == {*logins, "node_modules/p/i.js"}
    git("add", "-A")
    git("commit", "-q", "-m", "Push")
    in_commit = set(git("ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines())
    assert in_commit == {".gitignore", *AUTHORED}
    assert _stat(repo, logins) == before


def test_a_push_names_the_login_files_however_many_files_it_takes_out(tmp_path, monkeypatch, notices, logins):
    """The listed paths are capped, and other folders sort before `.codex/`."""
    gs = _load_gitignore(monkeypatch)
    repo, git = _repo(tmp_path)
    many = gs.gitignore_sweep._SWEEP_PROBE_LINE_CAP + 1
    _commit(repo, git, *logins, *(f".cache/uv/{n:05d}" for n in range(many)))
    _merge(gs, repo)
    out = _run_shell(gs._build_rm_cached_ignored_command(str(repo)), repo)
    sweep = gs.gitignore_sweep._parse_gitignore_sweep("", out)
    assert sweep.removed_count == many + len(logins)
    assert [sweep.removed.count(rel) for rel in logins] == [1] * len(logins)
    asyncio.run(gs.gitignore_sweep._emit_gitignore_untracked_alert("a1", sweep))
    (item,) = notices
    assert f". It {_TEXT[logins]}. " in item["question"]


def _committed(tmp_path, gs, *paths):
    """A repository that holds `paths` and the managed `.gitignore`; the files on
    the agent have changed since."""
    repo, git = _repo(tmp_path)
    _merge(gs, repo)
    git("add", ".gitignore")
    _commit(repo, git, *paths)
    _write_all(repo, paths, LIVE_COPY)
    return repo, git


@pytest.mark.parametrize("flagged", [
    (ENV,), (LOGIN,), (TOKENS,), LOGINS, (LOGIN, ENV), (*LOGINS, ENV),
], ids=["another-file", "login", "tokens", "both", "login-and-another", "all"])
def test_a_push_files_one_notice_whichever_files_git_was_told_to_skip(
        tmp_path, monkeypatch, image, notices, flagged):
    """The login files leave on every image. Another file Git was told to skip
    leaves only where the image keeps the agent's own copy safe."""
    gs = _load_gitignore(monkeypatch)
    image(gs, monkeypatch)
    repo, git = _committed(tmp_path, gs, *LOGINS, ENV, *AUTHORED)
    git("update-index", "--skip-worktree", *flagged)
    before = _stat(repo, (*LOGINS, ENV, *AUTHORED))
    stays = {ENV} if ENV in flagged and not image.guarded else set()

    _push(gs, monkeypatch, repo)
    git("add", "-A")
    git("commit", "-q", "-m", "Push")
    _push(gs, monkeypatch, repo)

    assert _tracked(git) == {".gitignore", *AUTHORED, *stays}
    assert _stat(repo, (*LOGINS, ENV, *AUTHORED)) == before
    (notice,) = notices
    assert set(notice["context"]["removed_paths"]) == {*LOGINS, ENV} - stays
    assert notice["question"].endswith(f"{_TEXT[LOGINS]}." if stays else f". It {_TEXT[LOGINS]}.")


def test_a_push_takes_out_another_ignored_file_git_was_told_to_skip_only_behind_the_guard(
        tmp_path, monkeypatch, image, notices, caplog):
    """A flagged file no rule ignores stays tracked, flag and all, on every image."""
    gs = _load_gitignore(monkeypatch)
    image(gs, monkeypatch)
    repo, git = _committed(tmp_path, gs, ENV, *AUTHORED)
    git("update-index", "--skip-worktree", ENV, "notes.md")
    before = _stat(repo, (ENV, *AUTHORED))

    with caplog.at_level(logging.WARNING):
        sweep = _push(gs, monkeypatch, repo)
    git("add", "-A")
    git("commit", "-q", "--allow-empty", "-m", "Push")

    in_commit = set(git("ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines())
    flags = set(git("ls-files", "-t").stdout.splitlines())
    assert "S notes.md" in flags
    assert _stat(repo, (ENV, *AUTHORED)) == before
    if image.guarded:
        assert sweep.removed == (ENV,) and in_commit == {".gitignore", *AUTHORED}
        assert [n["title"] for n in notices] == ["Push untracked files that now match .gitignore"]
        assert not _log_lines(caplog)
    else:
        assert not sweep.removed and not notices and len(_log_lines(caplog)) == 1
        assert f"S {ENV}" in flags and in_commit == {".gitignore", ENV, *AUTHORED}
        assert git("show", f"HEAD:{ENV}").stdout == OLD_COPY


def test_without_the_guard_a_file_git_was_told_to_skip_survives_the_next_rebase(tmp_path, monkeypatch, notices):
    """What the flag is worth there: a new commit arrives, and nothing puts back a
    file that Git no longer tracks."""
    gs = _load_gitignore(monkeypatch)
    _no_guard(gs, monkeypatch, tmp_path)
    repo, git = _committed(tmp_path, gs, *LOGINS, ENV, *AUTHORED)
    other = tmp_path / "other"
    git("clone", "-q", str(repo), str(other))
    other_git = _init_repo(other)
    _write(other, "new.md")
    other_git("add", "new.md")
    other_git("commit", "-q", "-m", "a new commit")
    git("checkout", "-q", "--", *AUTHORED)
    git("update-index", "--skip-worktree", *LOGINS, ENV)
    before = _stat(repo, (ENV,))

    _push(gs, monkeypatch, repo)
    git("commit", "-q", "-m", "Push")
    git("fetch", "-q", str(other), "HEAD")
    git("rebase", "-q", "FETCH_HEAD")

    assert (repo / "new.md").exists() and _stat(repo, (ENV,)) == before
    assert _tracked(git) == {".gitignore", "new.md", ENV, *AUTHORED}
    assert len(notices) == 1


def test_a_push_reads_an_ignored_files_name_literally(tmp_path, monkeypatch, image, notices):
    """`custom/[ab].cfg` is one file, not also `custom/a.cfg` and `custom/b.cfg`."""
    gs = _load_gitignore(monkeypatch)
    image(gs, monkeypatch)
    odd, kept = "custom/[ab].cfg", ("custom/a.cfg", "custom/b.cfg")
    repo, git = _committed(tmp_path, gs, odd, *kept, *LOGINS)
    with (repo / ".gitignore").open("a") as rules:
        rules.write("custom/\\[ab\\].cfg\n")
    git("update-index", "--skip-worktree", kept[0])
    before = _stat(repo, (odd, *kept, *LOGINS))

    sweep = _push(gs, monkeypatch, repo)

    assert _tracked(git) == {".gitignore", *kept}
    assert set(sweep.removed) == {odd, *LOGINS} and len(notices) == 1
    assert f"S {kept[0]}" in git("ls-files", "-t").stdout.splitlines()
    assert _stat(repo, (odd, *kept, *LOGINS)) == before


def _log_lines(caplog):
    return [r.getMessage() for r in caplog.records if "untrack failed" in r.getMessage()]


def test_a_failed_push_untrack_is_logged_and_reports_no_removal(tmp_path, monkeypatch, notices, caplog, logins):
    """Another Git process holds the index. The line carries no path and no output."""
    gs = _load_gitignore(monkeypatch)
    repo, git = _committed(tmp_path, gs, *logins)
    (repo / ".git" / "index.lock").write_text("")
    with caplog.at_level(logging.WARNING):
        sweep = _push(gs, monkeypatch, repo)
    assert _tracked(git) == {".gitignore", *logins}
    assert not sweep.removed and not notices
    (line,) = _log_lines(caplog)
    assert re.fullmatch(r"Push untrack failed for agent-a1: exit code [1-9]\d*", line)


@pytest.mark.parametrize("program", [_RM_DOES_NOTHING, _INDEX_UNREADABLE_AFTER_RM],
                         ids=["rm-does-nothing", "index-unreadable-after"])
def test_a_push_reports_a_removal_only_when_the_files_left_the_index(
        tmp_path, monkeypatch, notices, caplog, logins, program):
    """Whatever `git rm` answers, and only what a second look at the index shows."""
    gs = _load_gitignore(monkeypatch)
    repo, git = _committed(tmp_path, gs, *logins)
    _program(tmp_path / "bin", "git", program)
    with caplog.at_level(logging.WARNING):
        sweep = _push(gs, monkeypatch, repo, path=tmp_path / "bin")
    assert _tracked(git) == {".gitignore", *logins}
    assert not sweep.removed and not notices
    assert len(_log_lines(caplog)) == 1


def test_a_push_that_failed_in_part_reports_what_left(tmp_path, monkeypatch, notices, caplog):
    """A long list goes to `git rm` in several calls. Here each file is its own
    call, and the one for `node_modules/` fails."""
    gs = _load_gitignore(monkeypatch)
    repo, git = _committed(tmp_path, gs, *LOGINS, "node_modules/p/i.js")
    _program(tmp_path / "bin", "xargs", f'shift; exec {shlex.quote(shutil.which("xargs"))} -0 -n 1 "$@"')
    _program(tmp_path / "bin", "git", 'case "$*" in *" rm "*node_modules*) exit 1;; esac\n' + _REAL_GIT)
    with caplog.at_level(logging.WARNING):
        sweep = _push(gs, monkeypatch, repo, path=tmp_path / "bin")
    assert _tracked(git) == {".gitignore", "node_modules/p/i.js"}
    assert set(sweep.removed) == set(LOGINS) and sweep.removed_count == 2
    (notice,) = notices
    assert notice["question"] == f"a1: this Push {_TEXT[LOGINS]}."
    assert len(_log_lines(caplog)) == 1


def test_a_push_that_failed_on_the_login_files_reports_the_others(tmp_path, monkeypatch, notices, caplog):
    """The login files have a call of their own. Git was told to skip them, so
    where the image has no guard only that call can take them out: here it fails."""
    gs = _load_gitignore(monkeypatch)
    _no_guard(gs, monkeypatch, tmp_path)
    repo, git = _committed(tmp_path, gs, *LOGINS, ENV)
    git("update-index", "--skip-worktree", *LOGINS)
    _program(tmp_path / "bin", "git", 'case "$*" in *" rm "*--sparse*) exit 1;; esac\n' + _REAL_GIT)
    with caplog.at_level(logging.WARNING):
        sweep = _push(gs, monkeypatch, repo, path=tmp_path / "bin")
    assert _tracked(git) == {".gitignore", *LOGINS}
    assert sweep.removed == (ENV,) and len(_log_lines(caplog)) == 1
    (notice,) = notices
    assert "Codex" not in notice["question"]


@pytest.mark.parametrize("stays, left", [
    (ENV, ".env.local"), ("node_modules/[ab].js", "node_modules/a.js"),
], ids=["its-name-starts-another", "its-name-is-a-pattern"])
def test_a_file_that_stays_hides_no_file_that_left(tmp_path, monkeypatch, notices, stays, left):
    """What left is worked out by whole names, read literally."""
    gs = _load_gitignore(monkeypatch)
    _no_guard(gs, monkeypatch, tmp_path)
    repo, git = _committed(tmp_path, gs, stays, left, *LOGINS)
    git("update-index", "--skip-worktree", stays)
    sweep = _push(gs, monkeypatch, repo)
    assert _tracked(git) == {".gitignore", stays}
    assert set(sweep.removed) == {left, *LOGINS} and sweep.removed_count == 3
    (notice,) = notices
    assert set(notice["context"]["removed_paths"]) == {left, *LOGINS}


def test_a_push_with_nothing_to_take_out_says_nothing(tmp_path, monkeypatch, image, notices, caplog):
    gs = _load_gitignore(monkeypatch)
    image(gs, monkeypatch)
    repo, _ = _committed(tmp_path, gs, *AUTHORED)
    with caplog.at_level(logging.WARNING):
        _push(gs, monkeypatch, repo)
    assert not notices and not _log_lines(caplog)


def test_a_start_takes_committed_login_files_out_and_tells_the_owner_once(
        tmp_path, monkeypatch, image, notices, logins):
    """On every image, and nothing else but people's files: the other rules stay
    a Push's job."""
    gs, gc = _load_clone(monkeypatch)
    image(gs, monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins, "node_modules/p/i.js", *AUTHORED)
    _write_all(repo, logins, LIVE_COPY)
    before = _stat(repo, logins)

    _start(gs, gc, monkeypatch, repo)

    assert _tracked(git) == {"node_modules/p/i.js", *AUTHORED}
    assert _stat(repo, logins) == before
    (notice,) = notices
    assert (notice["agent"], notice["kind"]) == ("a1", "gitignore_untracked")
    assert set(notice["context"]["removed_paths"]) == set(logins)
    assert notice["question"] == f"a1: starting the agent {_TEXT[logins]}."
    git("add", "-A")
    assert not _tracked(git) & set(LOGINS)

    _start(gs, gc, monkeypatch, repo)
    assert len(notices) == 1, "nothing left to take out, nothing to say"


def test_a_start_takes_out_copies_that_were_staged_and_then_changed(tmp_path, monkeypatch, notices, logins):
    """Git refuses a plain `rm --cached` when the index matches neither the last
    commit nor the file."""
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins, *AUTHORED)
    _write_all(repo, logins, "staged copy")
    git("add", *logins)
    _write_all(repo, logins, LIVE_COPY)
    before = _stat(repo, logins)

    _start(gs, gc, monkeypatch, repo)

    assert _tracked(git) == set(AUTHORED)
    assert _stat(repo, logins) == before
    assert len(notices) == 1


def test_a_start_takes_out_copies_git_was_told_to_skip(tmp_path, monkeypatch, notices, logins):
    """Git's skip-worktree flag: a plain `git rm --ignore-unmatch` passes over such
    a file and still exits 0."""
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins, *AUTHORED)
    git("update-index", "--skip-worktree", *logins)
    _start(gs, gc, monkeypatch, repo)
    _start(gs, gc, monkeypatch, repo)
    assert _tracked(git) == set(AUTHORED)
    assert len(notices) == 1


def test_a_failed_start_untrack_is_logged_and_reports_no_removal(tmp_path, monkeypatch, notices, caplog, logins):
    """Another Git process holds the index. The line carries no path and no output."""
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins)
    (repo / ".git" / "index.lock").write_text("")
    with caplog.at_level(logging.WARNING):
        _start(gs, gc, monkeypatch, repo)
    assert _tracked(git) == set(logins) and not notices
    (line,) = [r.getMessage() for r in caplog.records if "start untrack" in r.getMessage()]
    assert re.fullmatch(r"start untrack failed for agent-a1: exit code [1-9]\d*", line)


def test_a_removal_is_reported_only_when_the_files_left_the_index(tmp_path, monkeypatch, notices, logins):
    """Whatever `git rm` answers: here one that removes nothing and exits 0."""
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *logins)
    _program(tmp_path / "bin", "git", _RM_DOES_NOTHING)
    _start(gs, gc, monkeypatch, repo, path=tmp_path / "bin")
    assert _tracked(git) == set(logins) and not notices


def test_the_start_untrack_runs_no_repository_hook(tmp_path, monkeypatch, notices):
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *LOGINS)
    hook = repo / ".hooks" / "post-index-change"
    _write(repo, ".hooks/post-index-change", f"#!/bin/sh\necho ran >> '{tmp_path}/ran'\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", ".hooks")
    _start(gs, gc, monkeypatch, repo)
    assert not _tracked(git)
    assert not (tmp_path / "ran").exists()


def test_creation_takes_nothing_out(tmp_path, monkeypatch, notices):
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *LOGINS)
    _start(gs, gc, monkeypatch, repo, untrack_personal_files=False)
    assert _tracked(git) == set(LOGINS) and not notices


# --- the two start untracks do not depend on each other ----------------------

def test_the_login_notice_is_filed_when_the_documents_untrack_fails(tmp_path, monkeypatch, notices):
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *LOGINS, DOC)
    documents = gc._build_untrack_personal_files_command(str(repo))
    _start(gs, gc, monkeypatch, repo, fails=lambda command: command == documents)
    assert _tracked(git) == {DOC}
    assert [set(n["context"]["removed_paths"]) for n in notices] == [set(LOGINS)]


def test_documents_are_taken_out_when_the_login_untrack_fails(tmp_path, monkeypatch, notices):
    gs, gc = _load_clone(monkeypatch)
    repo, git = _repo(tmp_path)
    _commit(repo, git, *LOGINS, DOC)
    others = (gs._build_gitignore_merge_command(str(repo)), gc._build_untrack_personal_files_command(str(repo)))
    _start(gs, gc, monkeypatch, repo, fails=lambda command: command not in others)
    assert _tracked(git) == set(LOGINS), "the failed one took nothing out"
    assert [n["context"]["removed_paths"] for n in notices] == [[DOC]], "and is not reported"


# --- what the owner is told --------------------------------------------------

_LOGIN_ADVICE = (
    "The Codex login in .codex/auth.json: revoke it with its provider, then log in again. On an "
    "agent that runs on Codex the command is `CODEX_HOME=~/.tmp/codex codex login --device-auth`"
)
_TOKENS_ADVICE = (
    "The MCP server tokens in .codex/.credentials.json: revoke them where they were issued, then "
    "sign those servers in again"
)


def _text(named, *advice):
    return (
        f"removed the Codex login {named} from the next commit; nothing changed on the agent. "
        "Copies committed earlier are still in the repository's history, so do not add them back: "
        "replace what they hold. " + ". ".join(advice)
    )


_TEXT = {
    (LOGIN,): _text("file .codex/auth.json", _LOGIN_ADVICE),
    (TOKENS,): _text("file .codex/.credentials.json", _TOKENS_ADVICE),
    LOGINS: _text("files .codex/auth.json and .codex/.credentials.json", _LOGIN_ADVICE, _TOKENS_ADVICE),
}
_UNIGNORED_START = "The same sync also newly UN-ignored 1 path(s)"


def _notice(monkeypatch, notices, sweep, **kwargs):
    gs = _load_gitignore(monkeypatch)
    asyncio.run(gs.gitignore_sweep._emit_gitignore_untracked_alert(
        "a1", gs.gitignore_sweep.GitignoreSweep(**sweep), **kwargs))
    (item,) = notices
    return item


@pytest.mark.parametrize("kwargs,title,who", [
    ({"trigger": "start"}, "Agent start untracked", "starting the agent "),
    ({}, "Push untracked", "this Push "),
], ids=["start", "push"])
def test_the_notice_says_history_and_what_to_replace(monkeypatch, notices, logins, kwargs, title, who):
    # Git lists the tokens file first; the notice keeps its own order.
    item = _notice(monkeypatch, notices, {"removed": tuple(sorted(logins))}, **kwargs)
    assert item["title"] == f"{title} {'login files' if logins == LOGINS else 'a login file'}"
    assert item["question"] == f"a1: {who}{_TEXT[logins]}."
    assert item["priority"] == "high"


@pytest.mark.parametrize("others", [("node_modules/p/i.js",), (CHAT,), (CHAT, DOC)],
                         ids=["a-dependency", "a-conversation", "both-kinds"])
def test_a_push_that_took_out_more_says_it_of_the_login_files_too(monkeypatch, notices, logins, others):
    item = _notice(monkeypatch, notices, {"removed": (*others, *logins)})
    assert item["title"] == "Push untracked files that now match .gitignore"
    assert f"removed {len(others) + len(logins)} file(s) from the index" in item["question"]
    assert item["question"].endswith(f". It {_TEXT[logins]}.")


@pytest.mark.parametrize("others", [(), (DOC,)], ids=["alone", "mixed"])
def test_what_stands_after_the_login_files_is_its_own_sentence(monkeypatch, notices, logins, others):
    item = _notice(monkeypatch, notices, {"removed": (*others, *logins), "unignored": ("notes.key",)})
    assert f"{_TEXT[logins]}. {_UNIGNORED_START}" in item["question"]


def test_a_capped_list_is_not_called_login_files_alone(monkeypatch, notices, logins):
    item = _notice(monkeypatch, notices, {"removed": logins, "removed_total": 7})
    assert item["title"] == "Push untracked files that now match .gitignore"
    assert "removed 7 file(s) from the index" in item["question"] and _TEXT[logins] in item["question"]


# --- who may open them -------------------------------------------------------

def _policy(copy):
    spec = importlib.util.spec_from_file_location("_test1901_policy", _ROOT / copy)
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    return policy


@pytest.mark.parametrize("path", LOGINS)
@pytest.mark.parametrize("copy", _POLICY_COPIES)
def test_the_owner_tier_opens_them_in_every_policy_copy(copy, path):
    policy = _policy(copy)
    for spelling in (path, f"/home/developer/{path}", f"docs/../{path}"):
        for verb in (policy.READ, policy.WRITE, policy.DELETE):
            assert policy.decide(policy.OWNER, verb, spelling).allowed, (verb, spelling)
            assert not policy.decide(policy.SHARE, verb, spelling).allowed, (verb, spelling)
            assert not policy.decide(policy.KEY, verb, spelling).allowed, (verb, spelling)


def test_git_and_the_file_policy_hold_the_same_login_files(monkeypatch):
    """A file added to the Git list belongs in the owner-tier read list too."""
    gs = _load_gitignore(monkeypatch)
    assert gs.personal_files._CODEX_LOGIN_FILES == LOGINS
    assert set(LOGINS) <= set(_policy(_POLICY_COPIES[0]).SECRET_FILE_CLASS_PATTERNS)


@pytest.mark.parametrize("path", NEIGHBOURS)
@pytest.mark.parametrize("copy", _POLICY_COPIES)
def test_the_files_beside_them_stay_readable(copy, path):
    policy = _policy(copy)
    for tier in (policy.OWNER, policy.SHARE, policy.KEY):
        assert policy.decide(tier, policy.READ, path).allowed, tier
