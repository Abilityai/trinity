"""Credential files stay out of an agent's repository.

An agent's repository root is its home directory, so every file a CLI or the
platform writes there is a commit candidate, and the managed ignore rules decide
what the unattended auto-sync's `git add -A` commits. Two properties are pinned:

1. The managed rules ignore every credential and secret file class the
   platform's own catalogs name (`services/file_path_policy.py`,
   `services/credential_paths.py`), read at test time, so a class added there
   later fails here until the rules follow. Credential stores sit in the
   protected region an agent cannot override; each exemption carries its reason.
2. An ignore rule never untracks a file git already tracks. An agent start, an
   agent creation, turning auto-sync on and repository initialization therefore
   untrack a committed file that a credential rule matches (index only), so the
   next sync commits the deletion instead of re-committing every refresh of the
   credential. Initialization refuses to commit when it cannot untrack.

Every behaviour test runs the shipped commands against a real temporary git
repository. Ignore semantics are git's, never re-implemented here.
"""

from __future__ import annotations

import asyncio
import shlex
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = str(_REPO / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

AGENT = "a1"


# --- harness -----------------------------------------------------------------

def _modules():
    import services.git_service.gitignore as gs
    import services.git_service.gitignore_clone as gc
    import services.git_service.gitignore_sweep as sw
    return gs, gc, sw


def _env(home: Path, gitconfig: Path | None = None, path_prefix: str = "") -> dict:
    return {
        "PATH": path_prefix + "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(gitconfig) if gitconfig else "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }


def _git(repo: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(
        ["git", *args], cwd=repo, env=_env(repo), capture_output=True, text=True,
        timeout=20,
    )
    if check:
        assert out.returncode == 0, f"git {' '.join(args)} failed: {out.stderr}"
    return out.stdout


def _write(repo: Path, rel: str, body: str = "placeholder\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def _repo(tmp_path: Path, name: str = "developer") -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    _git(home, "init", "-q", "-b", "main", ".")
    _git(home, "config", "user.email", "t@example.com")
    _git(home, "config", "user.name", "t")
    _git(home, "config", "commit.gpgsign", "false")
    return home


def _commit_all_forced(repo: Path, message: str = "committed before any rule") -> None:
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-qm", message)


def _run_builder(command: str, repo: Path, path_prefix: str = "") -> subprocess.CompletedProcess:
    """Run a builder's command the way the backend does: docker-py splits a
    string command with shlex."""
    return subprocess.run(
        shlex.split(command), cwd=repo, env=_env(repo, path_prefix=path_prefix),
        capture_output=True, text=True, timeout=30,
    )


def _merge(repo: Path) -> None:
    gs, _, _ = _modules()
    out = _run_builder(gs._build_gitignore_merge_command(str(repo)), repo)
    assert out.returncode == 0, out.stderr


def _staged(repo: Path) -> set[str]:
    _git(repo, "add", "-A")
    return set(_git(repo, "diff", "--cached", "--name-only", "-z").split("\0")) - {""}


def _status(repo: Path, rel: str) -> str:
    """Two-letter porcelain status of one path after `git add -A`."""
    _git(repo, "add", "-A")
    line = _git(repo, "status", "--porcelain", "--", rel)
    return line[:2] if line else ""


class _Alerts:
    """Stand-in for `platform_alerts.observe`: records what would be filed."""

    def __init__(self):
        self.calls: list[dict] = []

    def install(self, monkeypatch):
        import services

        fake = types.ModuleType("services.platform_alerts")

        def observe(*args, **kwargs):
            self.calls.append({"args": args, **kwargs})
            return "created"

        fake.observe = observe
        monkeypatch.setitem(sys.modules, "services.platform_alerts", fake)
        monkeypatch.setattr(services, "platform_alerts", fake, raising=False)
        return self


def _route_to_repo(monkeypatch, repo: Path, *, fail_when=None, raise_when=None, path_prefix=""):
    """Make `merge_gitignore_after_clone` reach a ready agent whose repository
    is `repo`, and run every container exec there for real."""
    gs, gc, _ = _modules()
    commands: list[str] = []

    async def fake_exec(container_name, command, timeout=60, **_kwargs):
        commands.append(command)
        if fail_when and fail_when(command):
            return {"exit_code": 1, "output": "fatal: index.lock exists"}
        if raise_when and raise_when(command):
            raise TimeoutError("exec timed out")
        out = _run_builder(command, repo, path_prefix)
        return {"exit_code": out.returncode, "output": out.stdout + out.stderr}

    monkeypatch.setattr(gc, "_MERGE_READY_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(gc, "_MERGE_READY_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(gc, "_MERGE_EXEC_TIMEOUT_SECONDS", 30)
    monkeypatch.setattr(gc, "_gitignore_merge_semaphore", asyncio.Semaphore(4))
    monkeypatch.setattr(gc, "_probe_agent_server_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(gc, "_container_has_git_dir", AsyncMock(return_value=True))
    monkeypatch.setattr(gs, "_git_toplevel", AsyncMock(return_value=str(repo)))
    monkeypatch.setattr(gc, "execute_command_in_container", fake_exec)
    return commands


def _start(**kwargs) -> None:
    """The start/recreate call `lifecycle.start_agent_internal` makes."""
    _, gc, _ = _modules()
    asyncio.run(gc.merge_gitignore_after_clone(AGENT, untrack_dropped_documents=True, **kwargs))


def _create() -> None:
    """The creation call `crud._materialize_agent_files` makes."""
    _, gc, _ = _modules()
    asyncio.run(gc.merge_gitignore_after_clone(AGENT))


# --- 1. the platform's catalogs are all ignored --------------------------------

# Catalog entries that stay committable, each with the reason.
_COMMITTABLE = {
    ".mcp.json.template": "committed by design: `${VAR}` placeholders, rendered into `.mcp.json` at start",
    ".credentials.enc": "committed by design: the platform's encrypted credential export",
    ".claude/settings.json": "a template's project settings; credential-bearing content is kept out of every platform commit by a content guard instead",
    ".git/config": "git never tracks its own directory",
    "*.crt": "public certificate material, legitimately committed",
    "*.cert": "public certificate material, legitimately committed",
}


def _catalog() -> list[str]:
    from services import credential_paths as cp
    from services import file_path_policy as fpp

    patterns = (
        *fpp.CREDENTIAL_PATH_PATTERNS,
        *fpp.RUNTIME_CONFIG_PATTERNS,
        *fpp.SECRET_FILE_CLASS_PATTERNS,
        *fpp.TRINITY_CREDENTIAL_COPY_PATTERNS,
        *sorted(cp.ALLOW_EXACT),
        *cp.ALLOW_GLOBS,
    )
    # Absolute paths (`/var/lib/trinity/*`) live outside the home directory,
    # so outside the repository.
    return list(dict.fromkeys(p for p in patterns if not p.startswith("/")))


def _instances(pattern: str) -> list[str]:
    """Concrete paths for a catalog pattern. A leading `*` is a file-name glob
    in both catalogs (fnmatch's `*` crosses `/`), so it is tried at the root
    and deeper down."""
    concrete = pattern.replace("**", "a/b").replace("*", "x")
    if pattern.startswith("*"):
        return [concrete, f"deep/dir/{concrete}"]
    return [concrete]


def test_every_catalogued_credential_class_is_ignored(tmp_path):
    repo = _repo(tmp_path)
    expected_ignored: dict[str, str] = {}
    committable: list[str] = []
    for pattern in _catalog():
        for path in _instances(pattern):
            if pattern in _COMMITTABLE:
                if pattern != ".git/config":
                    committable.append(path)
                    _write(repo, path)
                continue
            expected_ignored[path] = pattern
            _write(repo, path)
    _merge(repo)
    staged = _staged(repo)

    leaked = sorted(f"{path} (catalog: {pat})" for path, pat in expected_ignored.items() if path in staged)
    assert not leaked, f"`git add -A` would commit credential files: {leaked}"
    lost = sorted(set(committable) - staged)
    assert not lost, f"committed-by-design files stopped being committable: {lost}"
    assert len(expected_ignored) >= 30, "the catalogs were not read"


# --- 2. the field shapes and the floor ---------------------------------------

# Credential stores beyond the catalogs: browser profiles, a credentials folder,
# a dotenv under another name, backup copies of the MCP config, the Codex login.
FIELD_SHAPES = (
    ".config/gh/hosts.yml",
    ".config/gcloud/application_default_credentials.json",
    ".config/google-chrome/Crash Reports/pending/a.dmp",
    ".config/chromium/Default/Login Data",
    ".claude/.credentials.json",
    ".credentials/service-account.json",
    ".mcp.json.bak",
    ".mcp.json.backup-1",
    "credentials.env",
    ".codex/auth.json",
    ".claude.json",
    ".claude.json.backup",
)

FLOOR_PATHS = FIELD_SHAPES + (
    ".git-credentials",
    ".netrc",
    ".pypirc",
    ".docker/config.json",
    ".aws/credentials",
    ".gcp/key.json",
    ".kube/config",
    ".config/rclone/rclone.conf",
    ".terraform.d/credentials.tfrc.json",
    "certs/client.p12",
    "client.pfx",
    ".tmp/codex/auth.json",
)


def test_the_field_shapes_are_never_staged(tmp_path):
    repo = _repo(tmp_path)
    for rel in FIELD_SHAPES:
        _write(repo, rel)
    _merge(repo)
    leaked = sorted(set(FIELD_SHAPES) & _staged(repo))
    assert not leaked, f"`git add -A` would commit: {leaked}"


def _hostile_negations(paths) -> str:
    lines: list[str] = []
    for rel in paths:
        lines += [f"!{rel}", f"!/{rel}", f"!**/{Path(rel).name}"]
        parts = Path(rel).parts[:-1]
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            lines += [f"!{d}/", f"!{d}", f"!/{d}/"]
    return "\n".join(dict.fromkeys(lines)) + "\n"


def test_an_agent_cannot_negate_a_credential_store(tmp_path):
    """The agent's own rules sit between the managed regions and win over the
    defaults; credential stores are in the protected region below them."""
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text(_hostile_negations(FLOOR_PATHS))
    for rel in FLOOR_PATHS:
        _write(repo, rel)
    _merge(repo)
    leaked = sorted(set(FLOOR_PATHS) & _staged(repo))
    assert not leaked, f"an agent negation un-ignored a credential store: {leaked}"


def test_no_over_reach(tmp_path):
    """Committed-by-design and ordinary authored files stay committable, a
    project fixture that merely looks like a home store is not swept (the home
    stores are root-anchored), and an agent may re-include its own Codex config."""
    keep = (
        ".env.example", ".mcp.json.template", ".mcp.json.example", ".credentials.enc", "CLAUDE.md",
        "certs/server.crt", ".trinity/setup.sh", ".claude/skills/demo/SKILL.md",
        "tests/fixtures/.aws/config", "app/fixtures/.kube/config",
        ".codex/config.toml",
    )
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("!.codex/config.toml\n")
    for rel in keep:
        _write(repo, rel)
    _merge(repo)
    missing = sorted(set(keep) - _staged(repo))
    assert not missing, f"stopped being committable: {missing}"


# --- 3. start, creation: a committed credential file is untracked --------------

def _upgraded_agent(tmp_path) -> Path:
    """An agent whose credential files were committed before a rule covered
    them: auto-sync on, never Pushed."""
    repo = _repo(tmp_path)
    _write(repo, "CLAUDE.md", "# agent\n")
    _write(repo, ".env", "TOKEN=placeholder-old\n")
    _write(repo, ".claude/.credentials.json", '{"token": "placeholder-old"}\n')
    _write(repo, ".gitignore", "notes/\n")
    _commit_all_forced(repo)
    return repo


def test_start_untracks_an_already_committed_credential_file(tmp_path, monkeypatch):
    """The other shape: an upgraded agent. Without the untrack, every refresh
    of the credential (a rotation included) is committed again: `M`, not `D`."""
    repo = _upgraded_agent(tmp_path)
    _route_to_repo(monkeypatch, repo)
    alerts = _Alerts().install(monkeypatch)

    _start()
    _write(repo, ".env", "TOKEN=placeholder-rotated\n")
    _write(repo, ".claude/.credentials.json", '{"token": "placeholder-rotated"}\n')

    assert _status(repo, ".env") == "D ", "the rotated .env would be committed again"
    assert _status(repo, ".claude/.credentials.json") == "D "
    assert (repo / ".env").read_text() == "TOKEN=placeholder-rotated\n", "working tree touched"
    assert "CLAUDE.md" in _git(repo, "ls-files").split()
    assert len(alerts.calls) == 1


def test_creation_untracks_a_credential_file_but_never_a_document(tmp_path, monkeypatch):
    repo = _upgraded_agent(tmp_path)
    _write(repo, "inbox/ada/contract.pdf")
    _commit_all_forced(repo, "a document")
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)

    _create()

    tracked = set(_git(repo, "ls-files").split())
    assert ".env" not in tracked and ".claude/.credentials.json" not in tracked
    assert "inbox/ada/contract.pdf" in tracked, "creation must not untrack documents"


def test_start_leaves_other_ignored_files_to_the_push(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    for rel in ("notes.log", "node_modules/pkg/index.js", ".env"):
        _write(repo, rel)
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files").split())
    assert {"notes.log", "node_modules/pkg/index.js"} <= tracked, "start untrack is not narrow"
    assert ".env" not in tracked


def test_a_nested_reinclude_is_respected_and_does_not_churn(tmp_path, monkeypatch):
    """A deeper `.gitignore` beats the root's protected rules under git's own
    precedence. The untrack asks git, so it leaves such a file alone instead of
    untracking it at start and re-adding it on the next `git add -A`, forever."""
    repo = _repo(tmp_path)
    _write(repo, "sub/.credentials.json")
    _write(repo, "sub/.gitignore", "!.credentials.json\n")
    _write(repo, ".claude/.credentials.json")
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)

    for _round in range(2):
        _start()
        tracked = set(_git(repo, "ls-files").split())
        assert "sub/.credentials.json" in tracked, "start untracked a re-included file"
        assert ".claude/.credentials.json" not in tracked
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "sync", "--allow-empty")
    assert _git(repo, "status", "--porcelain") == "", "two rounds left the index churning"


def test_start_untracks_a_key_file_inside_the_authored_subtree_and_push_does_not(tmp_path, monkeypatch):
    """Credentials win over the authored `.trinity/` exemption at start; the
    Push sweep keeps its exemption."""
    gs, _, _ = _modules()
    rel = ".trinity/pipelines/signing.pem"
    started = _repo(tmp_path, "started")
    pushed = _repo(tmp_path, "pushed")
    for repo in (started, pushed):
        _write(repo, rel)
        _write(repo, ".trinity/pipelines/flow.yaml", "stages: []\n")
        _commit_all_forced(repo)

    _route_to_repo(monkeypatch, started)
    _Alerts().install(monkeypatch)
    _start()
    assert rel not in _git(started, "ls-files").split()
    assert ".trinity/pipelines/flow.yaml" in _git(started, "ls-files").split()

    _merge(pushed)
    out = _run_builder(gs._build_rm_cached_ignored_command(str(pushed)), pushed)
    assert out.returncode == 0, out.stderr
    assert rel in _git(pushed, "ls-files").split()


def test_unusual_names_are_untracked_exactly(tmp_path, monkeypatch):
    names = (
        ".config/gh/my hosts.yml",
        ".config/gh/h*sts.yml",
        ".config/gh/café.yml",
        "keys/a b*.pem",
    )
    bystanders = ("keys/a b.txt", "keys/h.yml", "café.md")
    repo = _repo(tmp_path)
    for rel in names + bystanders:
        _write(repo, rel)
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo)
    alerts = _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files", "-z").split("\0")) - {""}
    assert not (set(names) & tracked), sorted(set(names) & tracked)
    assert set(bystanders) <= tracked
    assert len(alerts.calls) == 1
    context = alerts.calls[0]["context"]
    assert context["removed_count"] == len(names)
    assert "keys/a b*.pem" in context["removed_paths"]


def test_a_failed_untrack_reports_nothing_and_start_carries_on(tmp_path, monkeypatch):
    repo = _upgraded_agent(tmp_path)
    _write(repo, "inbox/ada/contract.pdf")
    _commit_all_forced(repo, "a document")
    _route_to_repo(monkeypatch, repo, fail_when=lambda c: "rm --cached" in c and "--exclude-from" in c)
    alerts = _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files").split())
    assert ".env" in tracked, "the failed exec did not run"
    assert "inbox/ada/contract.pdf" not in tracked, "the document untrack still runs"
    assert len(alerts.calls) == 1
    assert ".env" not in str(alerts.calls[0]), "an alert named a file that is still tracked"


def test_start_untracks_every_catalogued_secret_class_and_keeps_a_re_include(tmp_path, monkeypatch):
    """Not only the protected rules: the platform's own credential-helper file
    and its backups, an `*.env`, a token-bearing `.npmrc` and a shell history
    are catalogued too, and another managed rule already ignores each of them.
    An agent's own `!` re-include still keeps its file."""
    catalogued = (
        ".trinity/git-credential", ".trinity/backup/creds.json", "deploy.env",
        ".npmrc", ".zsh_history", ".claude/history.jsonl",
    )
    repo = _repo(tmp_path)
    for rel in catalogued + ("keep.env", "CLAUDE.md"):
        _write(repo, rel)
    _write(repo, ".gitignore", "!keep.env\n")
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files").split())
    assert not (set(catalogued) & tracked), sorted(set(catalogued) & tracked)
    assert {"keep.env", "CLAUDE.md"} <= tracked, "an agent's re-include was overridden"


def test_a_file_staged_differently_from_head_and_disk_is_still_untracked(tmp_path, monkeypatch):
    """`git rm --cached` refuses such a file without `-f`, and the refusal
    used to abort the whole batch, so every credential file stayed tracked."""
    repo = _repo(tmp_path)
    _write(repo, ".env", "TOKEN=placeholder-1\n")
    _write(repo, ".netrc", "machine example.com\n")
    _commit_all_forced(repo)
    _write(repo, ".env", "TOKEN=placeholder-2\n")
    _git(repo, "add", "-f", ".env")
    _write(repo, ".env", "TOKEN=placeholder-3\n")
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files").split())
    assert ".env" not in tracked and ".netrc" not in tracked
    assert (repo / ".env").read_text() == "TOKEN=placeholder-3\n", "working tree touched"


def test_a_name_that_looks_like_pathspec_magic_untracks_only_itself(tmp_path, monkeypatch):
    """Names cross from one git call to the next as pathspecs. Read as magic,
    `:!a.key` means "everything but a.key", and every ignored tracked file
    would be untracked and reported as a credential file."""
    repo = _repo(tmp_path)
    for rel in (":!a.key", "notes.log", "build.tmp", "a.key.txt"):
        _write(repo, rel)
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo)
    alerts = _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files", "-z").split("\0")) - {""}
    assert ":!a.key" not in tracked
    assert {"notes.log", "build.tmp", "a.key.txt"} <= tracked
    assert alerts.calls[0]["context"]["credential_paths"] == [":!a.key"]


def _gnu_xargs(tmp_path) -> str:
    """A directory whose `xargs` behaves as GNU's does (the agent image's):
    without `-r`, it runs the command once even on empty input. BSD xargs
    never does, so on a Mac a dropped `-r` would otherwise go unseen."""
    bindir = tmp_path / "gnu-bin"
    bindir.mkdir()
    real = shutil.which("xargs")
    shim = bindir / "xargs"
    shim.write_text(
        "#!/bin/bash\n"
        'r=0; for a in "$@"; do [ "$a" = "-r" ] && r=1; done\n'
        't=$(mktemp); cat > "$t"\n'
        'if [ ! -s "$t" ] && [ $r = 0 ]; then rm -f "$t"\n'
        '  while [ $# -gt 0 ] && [ "${1#-}" != "$1" ]; do shift; done; exec "$@"\n'
        "fi\n"
        f'"{real}" "$@" < "$t"; rc=$?; rm -f "$t"; exit $rc\n'
    )
    shim.chmod(0o755)
    return f"{bindir}:"


def test_a_repo_without_credential_files_untracks_nothing(tmp_path, monkeypatch):
    """The empty-input case, on every healthy agent at every start."""
    repo = _repo(tmp_path)
    for rel in ("a.log", "b.tmp", "CLAUDE.md"):
        _write(repo, rel)
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo, path_prefix=_gnu_xargs(tmp_path))
    alerts = _Alerts().install(monkeypatch)

    _start()

    assert set(_git(repo, "ls-files").split()) >= {"a.log", "b.tmp", "CLAUDE.md"}
    assert alerts.calls == []


def test_a_failing_git_call_inside_the_untrack_fails_the_command(tmp_path):
    """A failed upstream listing must not read as "nothing to untrack":
    initialization relies on a failure to refuse."""
    gs, _, _ = _modules()
    from services.git_service import gitignore_credentials

    repo = _repo(tmp_path)
    _write(repo, ".env")
    _commit_all_forced(repo)
    _merge(repo)
    bindir = tmp_path / "broken-bin"
    bindir.mkdir()
    (bindir / "git").write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case "$a" in --exclude-from=*) echo "fatal: injected" >&2; exit 128;; esac; done\n'
        f'exec "{shutil.which("git")}" "$@"\n'
    )
    (bindir / "git").chmod(0o755)

    out = _run_builder(
        gitignore_credentials.build_untrack_credential_files_command(
            str(repo), gs._GITIGNORE_UNTRACK_PATTERNS
        ),
        repo, path_prefix=f"{bindir}:",
    )

    assert out.returncode != 0, out.stdout
    assert ".env" in _git(repo, "ls-files").split()


def test_a_raising_credential_untrack_does_not_stop_the_documents_untrack(tmp_path, monkeypatch):
    repo = _upgraded_agent(tmp_path)
    _write(repo, "inbox/ada/contract.pdf")
    _commit_all_forced(repo, "a document")
    _route_to_repo(monkeypatch, repo, raise_when=lambda c: "rm --cached" in c and "--exclude-from" in c)
    alerts = _Alerts().install(monkeypatch)

    _start()

    tracked = set(_git(repo, "ls-files").split())
    assert "inbox/ada/contract.pdf" not in tracked, "the documents untrack was skipped"
    assert ".env" in tracked
    assert len(alerts.calls) == 1 and ".env" not in str(alerts.calls[0])


def test_start_leaves_example_files_and_nested_fixtures_alone(tmp_path, monkeypatch):
    keep = (".mcp.json.example", "tests/fixtures/.netrc", "tests/fixtures/.pypirc",
            "tests/fixtures/.git-credentials", "tests/fixtures/.aws/config")
    repo = _repo(tmp_path)
    for rel in keep:
        _write(repo, rel)
    _commit_all_forced(repo)
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)

    _start()

    assert set(keep) <= set(_git(repo, "ls-files").split())


# --- 4. the alert ---------------------------------------------------------------

def test_start_alert_names_the_credential_files_and_rotation(tmp_path, monkeypatch):
    repo = _upgraded_agent(tmp_path)
    _route_to_repo(monkeypatch, repo)
    alerts = _Alerts().install(monkeypatch)

    _start()

    assert len(alerts.calls) == 1, alerts.calls
    item = alerts.calls[0]
    assert item["title"] == "Credential files were tracked in this agent's repository"
    assert item["priority"] == "high"
    question = item["question"]
    assert question.startswith(f"{AGENT}: 2 tracked file(s) match a credential rule (")
    assert ".env" in question and ".claude/.credentials.json" in question
    assert "the next sync commits and pushes the removal" in question
    assert "rotate that credential" in question
    assert "git add -f" not in question, "never advise re-adding a credential file"
    assert "uploaded documents" not in item["title"] + question

    # A second start finds nothing left to untrack and files nothing.
    _start()
    assert len(alerts.calls) == 1


def test_push_alert_says_rotate_and_never_advises_re_adding_a_credential(tmp_path, monkeypatch):
    gs, _, sw = _modules()
    repo = _repo(tmp_path)
    _write(repo, ".env")
    _write(repo, "notes.log")
    _commit_all_forced(repo)
    _merge(repo)
    alerts = _Alerts().install(monkeypatch)
    out = _run_builder(gs._build_rm_cached_ignored_command(str(repo)), repo)
    assert out.returncode == 0, out.stderr
    sweep = sw._parse_gitignore_sweep("", out.stdout)

    asyncio.run(sw._emit_gitignore_untracked_alert(AGENT, sweep))

    item = alerts.calls[0]
    assert item["title"] == "Push stopped tracking credential files"
    question = item["question"]
    cred_part, _, rest = question.partition(" this Push removed ")
    assert "1 tracked file(s) match a credential rule (.env)" in cred_part
    assert "this Push commits the removal" in cred_part
    assert "rotate that credential" in cred_part
    assert "git add -f" not in cred_part
    # The non-credential file keeps today's advice.
    assert "1 other file(s)" in rest and "git add -f" in rest


def test_the_credential_wording_survives_the_path_cap(tmp_path, monkeypatch):
    gs, _, sw = _modules()
    monkeypatch.setattr(sw, "_SWEEP_PROBE_LINE_CAP", 3)
    repo = _repo(tmp_path)
    for i in range(5):
        _write(repo, f"a{i}.log")
    _write(repo, "zz/client.p12")
    _commit_all_forced(repo)
    _merge(repo)
    alerts = _Alerts().install(monkeypatch)
    out = _run_builder(gs._build_rm_cached_ignored_command(str(repo)), repo)
    assert out.returncode == 0, out.stderr
    sweep = sw._parse_gitignore_sweep("", out.stdout)
    assert "zz/client.p12" not in sweep.removed, "fixture: the credential must fall past the cap"

    asyncio.run(sw._emit_gitignore_untracked_alert(AGENT, sweep))

    item = alerts.calls[0]
    assert item["title"] == "Push stopped tracking credential files"
    assert "1 tracked file(s) match a credential rule (zz/client.p12)" in item["question"]
    assert item["context"]["removed_count"] == 6


# --- 5. turning auto-sync on --------------------------------------------------

def _router():
    import routers.git as git_router
    return git_router


@pytest.mark.parametrize(
    ("enabled", "state", "spawned"),
    [(True, "running", True), (True, "stopped", False), (True, None, False), (False, "running", False)],
    ids=["on-running", "on-stopped", "on-docker-unreadable", "off"],
)
def test_turning_auto_sync_on_runs_the_merge_and_untrack(monkeypatch, enabled, state, spawned):
    """An agent started with auto-sync off never got the start-time merge and
    untrack; switching it on later must not begin unattended commits without
    them."""
    git_router = _router()
    from models import AutoSyncToggle
    from services.git_service import gitignore_clone

    db = types.SimpleNamespace(
        get_git_config=lambda name: types.SimpleNamespace(auto_sync_enabled=False),
        set_git_auto_sync_enabled=lambda name, value: None,
    )
    monkeypatch.setattr(git_router, "db", db)
    from services import docker_utils

    async def state_of(name):
        return state

    monkeypatch.setattr(docker_utils, "agent_container_state_async", state_of)
    spawns = []
    monkeypatch.setattr(
        gitignore_clone, "spawn_gitignore_merge_after_clone",
        lambda name, **kwargs: spawns.append((name, kwargs)),
    )

    result = asyncio.run(git_router.set_auto_sync_config(AGENT, AutoSyncToggle(enabled=enabled)))

    assert result == {"agent_name": AGENT, "auto_sync_enabled": enabled}
    if spawned:
        assert spawns == [(AGENT, {"trigger": "auto_sync"})]
    else:
        assert spawns == []


def test_auto_sync_on_untracks_with_its_own_alert_wording(tmp_path, monkeypatch):
    repo = _upgraded_agent(tmp_path)
    _route_to_repo(monkeypatch, repo)
    alerts = _Alerts().install(monkeypatch)
    _, gc, _ = _modules()

    asyncio.run(gc.merge_gitignore_after_clone(AGENT, trigger="auto_sync"))

    assert ".env" not in _git(repo, "ls-files").split()
    assert alerts.calls[0]["title"] == "Credential files were tracked in this agent's repository"


# --- 6. repository initialization ---------------------------------------------

def _init_harness(tmp_path, monkeypatch, home: Path, remote: Path, *, fail_untrack=False,
                  fail_merge=False, fail_history=False, alerts=None, path_prefix=""):
    """Drive `initialize_git_in_container` with every exec run for real in
    `home` against a local bare remote."""
    import services.git_service.provisioning as prov
    from services.git_service import gitignore, remotes, token_scrub

    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\temail = t@example.com\n\tname = t\n")
    commands: list[str] = []

    async def fake_exec(container_name, command, timeout=60, **_kwargs):
        commands.append(command)
        if fail_untrack and "rm --cached" in command and "--exclude-from" in command:
            return {"exit_code": 1, "output": "fatal: index.lock exists"}
        if fail_merge and ".gitignore.tmp" in command:
            return {"exit_code": 1, "output": "grep: .gitignore: Permission denied"}
        if fail_history and "history-credential" in command:
            return {"exit_code": 128, "output": "fatal: unable to read tree"}
        out = subprocess.run(
            shlex.split(command), cwd=home, env=_env(home, gitconfig, path_prefix),
            capture_output=True, text=True, timeout=60,
        )
        return {"exit_code": out.returncode, "output": out.stdout + out.stderr}

    monkeypatch.setattr(prov, "execute_command_in_container", fake_exec)
    monkeypatch.setattr(gitignore, "execute_command_in_container", fake_exec)
    monkeypatch.setattr(gitignore, "_detect_git_dir", AsyncMock(return_value=str(home)))
    monkeypatch.setattr(remotes, "_credentialless_remote_url", lambda repo: str(remote))
    monkeypatch.setattr(
        token_scrub, "scrub_git_remote_tokens", AsyncMock(return_value={"helper_ok": True})
    )
    monkeypatch.setattr(prov, "_agent_server_sees_repo", AsyncMock(return_value=True))
    (alerts or _Alerts()).install(monkeypatch)
    return asyncio.run(
        prov.initialize_git_in_container(
            AGENT, "owner/repo", "", create_working_branch=False, working_branch=None
        )
    )


def _bare(tmp_path) -> Path:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "-q", "--bare", "-b", "main")
    return remote


def _remote_files(remote: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "main"], cwd=remote, env=_env(remote),
        capture_output=True, text=True,
    )
    return out.stdout.split() if out.returncode == 0 else []


def _commits_holding(remote: Path, rel: str, since: str | None = None) -> list[str]:
    """Every commit on the remote (or every one after ``since``) whose tree
    holds ``rel``: the whole pushed history, not only the tip."""
    revs = _git(remote, "rev-list", "--all", *([f"^{since}"] if since else []), check=False).split()
    return [
        c for c in revs
        if subprocess.run(["git", "cat-file", "-e", f"{c}:{rel}"], cwd=remote,
                          env=_env(remote), capture_output=True).returncode == 0
    ]


def test_initialize_does_not_push_a_credential_the_remote_main_tracks(tmp_path, monkeypatch):
    remote = _bare(tmp_path)
    seed = _repo(tmp_path, "seed")
    _write(seed, "README.md")
    _write(seed, ".claude/.credentials.json", '{"token": "placeholder-old"}\n')
    _commit_all_forced(seed)
    _git(seed, "push", "-q", str(remote), "main")
    seeded = _git(seed, "rev-parse", "HEAD").strip()
    home = tmp_path / "developer"
    home.mkdir()
    _write(home, "CLAUDE.md")
    _write(home, ".claude/.credentials.json", '{"token": "placeholder-live"}\n')

    result = _init_harness(tmp_path, monkeypatch, home, remote)

    assert result.success, result.error
    assert "CLAUDE.md" in _remote_files(remote)
    # The remote's own earlier history is what it is; no commit this
    # initialization pushed holds the file.
    assert _commits_holding(remote, ".claude/.credentials.json", since=seeded) == []


def test_initialize_does_not_push_a_credential_the_local_index_tracks(tmp_path, monkeypatch):
    """Staged, never committed: the untrack keeps it out of every pushed commit."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _commit_all_forced(home, "authored work")
    _write(home, ".claude/.credentials.json")
    _git(home, "add", "-f", ".claude/.credentials.json")

    result = _init_harness(tmp_path, monkeypatch, home, remote)

    assert result.success, result.error
    assert "CLAUDE.md" in _remote_files(remote)
    assert _commits_holding(remote, ".claude/.credentials.json") == []


def test_initialize_refuses_when_the_local_history_holds_a_credential_file(tmp_path, monkeypatch):
    """An empty remote receives the whole local history: untracking would only
    commit the deletion on top, and the earlier commit would be published. The
    connection is refused and nothing is pushed; the history is left alone."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _write(home, ".claude/.credentials.json", '{"token": "placeholder"}\n')
    _commit_all_forced(home)
    _write(home, "notes.md")
    _commit_all_forced(home, "later work, the credential still in an earlier commit")
    before = _git(home, "rev-parse", "HEAD")
    alerts = _Alerts()

    result = _init_harness(tmp_path, monkeypatch, home, remote, alerts=alerts)

    assert not result.success
    assert ".claude/.credentials.json" in result.error and "Nothing was pushed" in result.error
    assert _git(remote, "rev-list", "--all", check=False).strip() == "", "a commit reached the remote"
    assert _git(home, "rev-parse", "HEAD") == before, "the agent's history was rewritten"
    item = next(c for c in alerts.calls if "history" in c["title"])
    assert item["title"] == "Repository connection refused: credential files in the history"
    assert ".claude/.credentials.json" in item["question"]
    assert "start the repository fresh" in item["question"]
    assert "!config/app.env" in item["question"] and "!config/app.env" in result.error


def _history_check(repo: Path) -> subprocess.CompletedProcess:
    """The empty-remote history check, run on `repo` after the managed merge."""
    gs, _, _ = _modules()
    from services.git_service import gitignore_credentials

    _merge(repo)
    return _run_builder(gitignore_credentials.build_history_credential_check_command(
        str(repo), gs._GITIGNORE_UNTRACK_PATTERNS
    ), repo)


def test_a_re_included_file_in_the_history_does_not_refuse(tmp_path, monkeypatch):
    """A subfolder's own re-include is the agent's decision: the history check
    asks the repository's own rules after the credential rules, as the untrack
    does, so the connection goes ahead and the file is pushed as the agent chose."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _write(home, "sub/.gitignore", "!.credentials.json\n")
    _write(home, "sub/.credentials.json", '{"fixture": "placeholder"}\n')
    _commit_all_forced(home)

    result = _init_harness(tmp_path, monkeypatch, home, remote)

    assert result.success, result.error
    assert "sub/.credentials.json" in _remote_files(remote)


def test_an_agents_own_re_include_clears_the_refusal_for_a_harmless_file(tmp_path, monkeypatch):
    """What the refusal's remedy says: `*.env` is an overridable default, so a
    root `!config/app.env` in the agent's own rules keeps the file."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _write(home, "config/app.env", "PORT=8080\n")
    _commit_all_forced(home)
    (tmp_path / "first").mkdir()
    assert not _init_harness(tmp_path / "first", monkeypatch, home, remote).success

    _write(home, ".gitignore", "!config/app.env\n")
    result = _init_harness(tmp_path, monkeypatch, home, remote)

    assert result.success, result.error
    assert "config/app.env" in _remote_files(remote)


def test_an_info_exclude_entry_is_not_a_credential_rule(tmp_path, monkeypatch):
    """`.git/info/exclude` is the repository's own ignore list, not a credential
    rule: a path ignored only there must not refuse the connection as a
    credential file."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _write(home, "notes/plan.md")
    _commit_all_forced(home)
    (home / ".git" / "info").mkdir(exist_ok=True)
    (home / ".git" / "info" / "exclude").write_text("notes/\n")

    result = _init_harness(tmp_path, monkeypatch, home, remote)

    assert result.success, result.error
    assert "notes/plan.md" in _remote_files(remote)


def test_the_history_check_reads_local_main_when_head_is_elsewhere(tmp_path, monkeypatch):
    """The empty-remote branch pushes `main`, wherever HEAD is: a credential
    file on local `main` refuses the connection even when HEAD's own history is
    clean."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, ".env", "TOKEN=placeholder\n")
    _commit_all_forced(home)
    _git(home, "checkout", "-q", "--orphan", "work")
    _git(home, "rm", "-q", "--cached", "-r", ".")
    (home / ".env").unlink()
    _write(home, "CLAUDE.md")
    _commit_all_forced(home, "clean work branch")

    result = _init_harness(tmp_path, monkeypatch, home, remote)

    assert not result.success
    assert ".env" in result.error
    assert _git(remote, "rev-list", "--all", check=False).strip() == "", "a commit reached the remote"


def test_initialize_refuses_when_the_history_check_cannot_run(tmp_path, monkeypatch):
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _write(home, ".env", "TOKEN=placeholder\n")
    _commit_all_forced(home)

    result = _init_harness(tmp_path, monkeypatch, home, remote, fail_history=True)

    assert not result.success
    assert "Could not check the local history" in result.error
    assert _git(remote, "rev-list", "--all", check=False).strip() == "", "a commit reached the remote"


def test_a_failing_git_log_fails_the_history_check(tmp_path, monkeypatch):
    """pipefail: a `git log` that cannot read the history must not read as
    "no credential files" just because the end of the pipeline succeeded."""
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _write(home, ".env", "TOKEN=placeholder\n")
    _commit_all_forced(home)
    bindir = tmp_path / "broken-log-bin"
    bindir.mkdir()
    shim = bindir / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = log ]; then echo "fatal: unable to read tree" >&2; exit 128; fi\n'
        f'exec {shutil.which("git")} "$@"\n'
    )
    shim.chmod(0o755)

    result = _init_harness(tmp_path, monkeypatch, home, remote, path_prefix=f"{bindir}:")

    assert not result.success
    assert "Could not check the local history" in result.error
    assert _git(remote, "rev-list", "--all", check=False).strip() == "", "a commit reached the remote"


def test_the_history_refusal_names_each_path_once_and_caps_the_list(tmp_path, monkeypatch):
    """Every commit that touched a path names it again, so the check lists each
    path once, at most HISTORY_CREDENTIAL_CAP of them, and counts the rest."""
    _, _, sweep = _modules()
    cap = sweep.HISTORY_CREDENTIAL_CAP
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    for i in range(cap + 5):
        _write(home, f"keys/k{i:02d}.key")
    _commit_all_forced(home)
    for n in range(3):
        _write(home, "keys/k00.key", f"rotated {n}\n")
        _commit_all_forced(home, f"rotate {n}")

    out = _history_check(home)
    assert out.returncode == 0, out.stderr
    listed = [ln for ln in out.stdout.splitlines() if ln.startswith(sweep._SWEEP_TAG_HISTORY_CREDENTIAL)]
    assert len(listed) == cap and len(set(listed)) == cap
    assert f"{sweep._SWEEP_TAG_HISTORY_CREDENTIAL_COUNT}{cap + 5}" in out.stdout

    remote = _bare(tmp_path)
    alerts = _Alerts()
    result = _init_harness(tmp_path, monkeypatch, home, remote, alerts=alerts)

    assert not result.success
    assert result.error.count("keys/k00.key") == 1 and "and 5 more" in result.error
    item = next(c for c in alerts.calls if "history" in c["title"])
    assert f"{cap + 5} file(s)" in item["question"] and "and 5 more" in item["question"]
    assert item["context"]["history_credential_count"] == cap + 5
    assert len(item["context"]["history_credential_paths"]) == cap


def test_initialize_refuses_when_the_gitignore_merge_fails(tmp_path, monkeypatch):
    """With no managed rules written, the untrack finds nothing ignored and
    `git add .` would stage every credential file in the home directory."""
    remote = _bare(tmp_path)
    home = tmp_path / "developer"
    home.mkdir()
    _write(home, "CLAUDE.md")
    _write(home, ".env", "TOKEN=placeholder\n")

    result = _init_harness(tmp_path, monkeypatch, home, remote, fail_merge=True)

    assert not result.success, "initialization reported success without its ignore rules"
    assert ".gitignore" in (result.error or "")
    assert _remote_files(remote) == [], "a commit reached the remote"


def test_initialize_refuses_to_commit_when_it_cannot_untrack(tmp_path, monkeypatch):
    remote = _bare(tmp_path)
    home = _repo(tmp_path)
    _write(home, "CLAUDE.md")
    _commit_all_forced(home, "authored work")
    _write(home, ".claude/.credentials.json")
    _git(home, "add", "-f", ".claude/.credentials.json")

    result = _init_harness(tmp_path, monkeypatch, home, remote, fail_untrack=True)

    assert not result.success
    assert "credential" in (result.error or "").lower()
    assert _remote_files(remote) == [], "a commit reached the remote"


# --- 7. known residual: reset-to-main re-adopts the remote's index ------------

@pytest.mark.xfail(
    strict=True,
    reason=(
        "reset-to-main re-adopts origin/main's index, so a credential file the "
        "remote main still tracks is tracked again and its restored live value "
        "is committed; closed only by a per-commit guard in the agent server"
    ),
)
def test_reset_to_main_can_re_track_an_untracked_credential_file(tmp_path, monkeypatch):
    from agent_server.routers import git as agent_git

    remote = _bare(tmp_path)
    repo = _upgraded_agent(tmp_path)
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    _route_to_repo(monkeypatch, repo)
    _Alerts().install(monkeypatch)
    _start()  # untracked locally; the deletion has not been pushed yet

    result = agent_git.reset_to_main_preserve_state_impl(
        repo, read_allowlist=lambda: [".claude/.credentials.json"], skip_push=False
    )

    assert "error" not in result, result
    assert ".claude/.credentials.json" not in _remote_files(remote)
