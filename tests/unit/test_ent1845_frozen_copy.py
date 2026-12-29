"""On an agent image without the untracked-file guard, a committed conversation
or document stays tracked, and its new turns stay out of the repository
(abilityai/trinity-enterprise#1845).

Taking such a file out of the index there would let the next rebase delete the
live copy. Leaving it alone committed every new turn. So a Push and an agent
start set Git's skip-worktree flag on it: the repository keeps the old copy, the
agent keeps the live one, as long as that has content the old copy lacks. The
image with the guard clears the flag first, because `git rm --cached` refuses a
flagged path.

The shipped backend builders against real repositories, then the real cycle and
route functions. An older image is one whose agent server lacks the guard's name;
the Git steps the two versions run are the same, and the guard passes over a file
that is still tracked.
"""
import asyncio
import json
import sys
import types
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the siblings below, as `_route_census`

from test_ent1373_uploaded_documents_ignored import (  # noqa: E402
    _load_clone, _merge, _run_shell,
)
from test_ent1845_untracked_guard import (  # noqa: E402,F401
    CHAT, DOC, OLD, SETTINGS, _git, _out, _pull, _remote_moves, _sync, _tracked,
    _write, git_router, world,
)
from db_harness import db_backend  # noqa: E402,F401
from test_3254_sync_health_alerts import (  # noqa: E402,F401
    _payload, db, pa, seed_agent, service,
)

FRESH = CHAT.replace("a88a6ce7", "d8168462")
TURN = "a turn after the flag\n"
ENTRY = ("push", "start")


@pytest.fixture
def platform(monkeypatch, tmp_path):
    """The platform's side: `.run(agent, entry)` is what a start or a Push
    executes in the container, `.old()` / `.new()` say which image it runs."""
    gs, gc = _load_clone(monkeypatch)
    shipped = gs._SETTINGS_GUARD_PROBE_PATH
    old = tmp_path / "old-git.py"
    old.write_text(f"def {gs._SETTINGS_GUARD_PROBE_TOKEN}(): ...\n")
    command = {"start": gc._build_untrack_personal_files_command,
               "push": gs._build_rm_cached_ignored_command}

    def run(agent, entry):
        _merge(gs, agent)
        out = _run_shell(command[entry](str(agent)), agent)
        return gs.gitignore_sweep._parse_gitignore_sweep("", out)

    def image(path):
        monkeypatch.setattr(gs, "_SETTINGS_GUARD_PROBE_PATH", str(path))

    image(old)
    return types.SimpleNamespace(run=run, old=lambda: image(old), new=lambda: image(shipped))


def _add_turn(agent, *paths):
    for rel in paths:
        with open(agent / rel, "a") as fh:
            fh.write(TURN)


def _flagged(agent):
    return {line[2:] for line in _out(agent, "-c", "core.quotePath=false", "ls-files", "-t")
            .splitlines() if line.startswith("S ")}


def _remote(origin, rel, branch="main"):
    shown = _git(origin, "show", f"{branch}:{rel}", check=False)
    return shown.stdout if shown.returncode == 0 else None


# --- an older image ----------------------------------------------------------

@pytest.mark.parametrize("entry", ENTRY)
def test_new_turns_are_not_committed(world, platform, entry):
    agent, origin, _other = world
    _add_turn(agent, CHAT, DOC)

    report = platform.run(agent, entry)
    _add_turn(agent, CHAT, DOC)
    _write(agent, FRESH, "another conversation\n")
    assert git_router._run_auto_sync_once(agent)["status"] == "success"

    assert not {CHAT, DOC} & set(report.removed)
    for rel in (CHAT, DOC):
        assert (agent / rel).read_text() == OLD + TURN + TURN
        assert _remote(origin, rel) == OLD, f"{rel}: new turns reached the repository"
    assert _remote(origin, FRESH) is None
    assert _remote(origin, "README.md"), "the rest of the agent still syncs"


OPERATIONS = {
    "auto-sync": lambda agent: git_router._run_auto_sync_once(agent),
    "pull cycle": lambda agent: git_router._run_pull_once(agent),
    "push": lambda agent: _sync("normal"),
    "push, pull first": lambda agent: _sync("pull_first"),
    "pull": lambda agent: _pull("clean"),
    "pull, stash": lambda agent: _pull("stash_reapply"),
    "pull, force reset": lambda agent: _pull("force_reset"),
    "adopt main": lambda agent: git_router.reset_to_main_preserve_state_impl(
        agent, read_allowlist=lambda: []),
}


@pytest.mark.parametrize("branch", ["main", "trinity/a1"])
@pytest.mark.parametrize("operation", sorted(OPERATIONS))
def test_every_git_operation_keeps_the_live_file(world, platform, operation, branch):
    """The remote moved, the live files have turns no commit holds. `trinity/a1`
    is the working branch that takes updates from `main`."""
    agent, origin, other = world
    if branch != "main":
        _git(agent, "checkout", "-q", "-b", branch)
        _git(agent, "push", "-q", "-u", "origin", branch)
    platform.run(agent, "start")
    _add_turn(agent, CHAT, DOC)
    _write(agent, "notes.md", "the agent's own work\n")
    if operation != "push":  # a plain push is refused there, before it touches a file
        _remote_moves(other)

    result = OPERATIONS[operation](agent)

    assert isinstance(result, dict), result.body
    assert result.get("success") or result.get("status") == "success" or "commit_sha" in result, result
    for rel in (CHAT, DOC):
        assert (agent / rel).read_text() == OLD + TURN, f"{rel} lost its last turn"
        assert _remote(origin, rel, branch) == OLD
    assert _flagged(agent) == {CHAT, DOC}


def test_a_push_still_takes_a_credential_out(world, platform):
    agent, _origin, _other = world
    _write(agent, ".env", "KEY=dummy\n")
    _git(agent, "add", "-f", ".env")
    _git(agent, "commit", "-q", "-m", "an old commit")
    assert ".env" in platform.run(agent, "push").removed
    assert _flagged(agent) == {CHAT, DOC}


def test_a_failed_freeze_does_not_keep_a_credential_in(world, platform, tmp_path, monkeypatch):
    import os
    import shutil
    agent, _origin, _other = world
    _write(agent, ".env", "KEY=dummy\n")
    _git(agent, "add", "-f", ".env")
    _git(agent, "commit", "-q", "-m", "an old commit")
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    # The verb may follow a `-c` option (trinity-enterprise#1770).
    shim.write_text('#!/bin/sh\nfor a in "$@"; do [ "$a" = update-index ] && exit 128; done\n'
                    f'exec {shutil.which("git")} "$@"\n')
    shim.chmod(0o755)
    with monkeypatch.context() as m:
        m.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
        assert ".env" in platform.run(agent, "push").removed
    assert not _flagged(agent), "the stand-in did not fail the freeze"


@pytest.mark.parametrize("entry", ENTRY)
def test_a_document_the_agent_keeps_syncing_is_not_frozen(world, platform, entry):
    """Its own `!` line decides, also when the file was frozen before."""
    agent, origin, _other = world
    platform.run(agent, entry)
    assert DOC in _flagged(agent)
    with open(agent / ".gitignore", "a") as fh:
        fh.write(f"!{DOC}\n")
    platform.run(agent, entry)
    _add_turn(agent, CHAT, DOC)

    assert _flagged(agent) == {CHAT}
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert _remote(origin, DOC) == OLD + TURN
    assert _remote(origin, CHAT) == OLD


def test_a_second_run_does_not_write_the_index(world, platform):
    """A running agent's own Git commands want the index lock."""
    agent, _origin, _other = world
    platform.run(agent, "start")
    before = (agent / ".git/index").stat().st_mtime_ns
    platform.run(agent, "start")
    assert _flagged(agent) == {CHAT, DOC}
    assert (agent / ".git/index").stat().st_mtime_ns == before


# --- the update to the image with the guard ----------------------------------

@pytest.mark.parametrize("entry", ENTRY)
def test_the_new_image_clears_the_flag_and_untracks(world, platform, entry):
    agent, origin, other = world
    platform.run(agent, "start")
    _add_turn(agent, CHAT, DOC)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"

    platform.new()
    report = platform.run(agent, entry)
    _remote_moves(other)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"

    assert {CHAT, DOC} <= set(report.removed)
    assert not _flagged(agent)
    assert not {CHAT, DOC} & _tracked(agent)
    for rel in (CHAT, DOC):
        assert (agent / rel).read_text() == OLD + TURN
        assert _remote(origin, rel) is None


@pytest.mark.parametrize("entry", ENTRY)
def test_the_new_image_frees_a_document_the_agent_keeps_syncing(world, platform, entry):
    agent, origin, _other = world
    platform.run(agent, "start")
    with open(agent / ".gitignore", "a") as fh:
        fh.write(f"!{DOC}\n")
    platform.new()
    platform.run(agent, entry)
    _add_turn(agent, DOC)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert not _flagged(agent)
    assert _remote(origin, DOC) == OLD + TURN


# --- the repository changes the same file ------------------------------------

def _remote_touches(other, change, rel):
    if change == "edits":
        _write(other, rel, OLD + "someone else's edit\n")
    else:
        (other / rel).unlink()
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", change)
    _git(other, "push", "-q", "origin", "main")


def _error_text(operation, agent):
    """What the agent server answers, as the backend receives it."""
    try:
        result = OPERATIONS[operation](agent)
    except HTTPException as exc:
        return exc.detail
    if not isinstance(result, dict):
        return json.loads(result.body)["detail"]
    return result.get("error") if "status" in result else result.get("stderr", "")


def _explain(text):
    from services.git_service import personal_files
    return personal_files.explain_kept_file_refusal(text)


RAW_GIT = ("error:", "fatal:", "stash", "commit your changes", "overwritten", "uptodate", "\n")


@pytest.mark.parametrize("change,rel", [("edits", CHAT), ("deletes", DOC)])
@pytest.mark.parametrize("operation", sorted(set(OPERATIONS) - {"push"}))
def test_the_person_reads_a_sentence_not_a_git_error(world, platform, operation, change, rel):
    agent, _origin, other = world
    platform.run(agent, "start")
    _add_turn(agent, CHAT, DOC)
    _remote_touches(other, change, rel)

    raw = _error_text(operation, agent)
    said = _explain(raw)

    assert said, f"not recognised: {raw!r}"
    assert not [word for word in RAW_GIT if word in said], said
    assert "The agent's copy is safe" in said and "Delete it from the repository, update the agent's base image" in said
    # The two background cycles record only Git's first line, which names no file.
    assert (rel in said) == (operation not in ("auto-sync", "pull cycle")), said
    assert (agent / rel).read_text() == OLD + TURN
    assert _flagged(agent) == {CHAT, DOC}


@pytest.mark.parametrize("new_turn,stays", [(False, False), (True, True)])
def test_a_frozen_file_is_protected_only_while_it_has_new_content(world, platform, new_turn, stays):
    """The limit: Git compares the live file with its committed copy, so an idle
    one follows the repository, and the sync reports success."""
    agent, _origin, other = world
    platform.run(agent, "start")
    if new_turn:
        _add_turn(agent, CHAT)
    _remote_touches(other, "deletes", CHAT)

    status = git_router._run_pull_once(agent)["status"]

    assert (agent / CHAT).exists() == stays
    assert status == ("failed" if stays else "success")


def test_what_the_sentence_advises_works(world, platform):
    """The file is deleted from the repository, then the agent starts on the
    new image."""
    agent, origin, other = world
    platform.run(agent, "start")
    _add_turn(agent, CHAT, DOC)
    _remote_touches(other, "edits", CHAT)
    assert git_router._run_auto_sync_once(agent)["status"] == "failed"
    _remote_touches(other, "deletes", CHAT)
    platform.new()
    platform.run(agent, "start")

    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert (agent / CHAT).read_text() == OLD + TURN
    assert _remote(origin, CHAT) is None


@pytest.mark.parametrize("text", [
    None, "", "diverged: rebase conflict on main",
    "remote: Write access to repository not granted.",
    "error: Your local changes to the following files would be overwritten by merge:\n"
    "\tnotes.md\nPlease commit your changes or stash them before you merge.",
    "Pull failed: The update would overwrite files you created: notes.md. "
    "Move or rename them, then pull again.",
    "Git reset failed: error: Entry 'inbox/batch.json' not uptodate. Cannot merge.",
])
def test_any_other_error_stays_as_it_is(text):
    assert _explain(text) is None


# --- where a person reads it -------------------------------------------------

RAW_PULL = ("Pull failed with conflicts: error: Your local changes to the following files would be "
            f"overwritten by merge:\n\t{CHAT}\nPlease commit your changes or stash them.\nAborting\n")
RAW_RESET = f"Git reset failed: error: Entry '{CHAT}' not uptodate. Cannot merge.\nfatal: x\n"


class _Agent:
    def __init__(self, status, detail):
        self.answer = types.SimpleNamespace(
            status_code=status, text=json.dumps({"detail": detail}),
            headers={"X-Conflict-Type": "merge_conflict", "X-Conflict-Class": "UNCOMMITTED_LOCAL"},
            json=lambda: {"detail": detail, "conflict_class": "UNCOMMITTED_LOCAL"})

    def __call__(self, *_a, **_kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, *_a, **_kw):
        return self.answer


@pytest.fixture
def proxy(monkeypatch):
    """`services.git_service.sync` with a stand-in agent."""
    from unittest.mock import AsyncMock
    from db_models import GitSyncResult
    from services.git_service import sync
    # A sibling suite may have imported this module over a stubbed `database`.
    monkeypatch.setattr(sync, "GitSyncResult", GitSyncResult)
    monkeypatch.setattr(sync, "get_agent_container",
                        lambda _n: types.SimpleNamespace(status="running"))
    monkeypatch.setattr(sync, "_agent_can_push", AsyncMock(return_value=True))
    monkeypatch.setattr(sync.gitignore, "_migrate_workspace_gitignore",
                        AsyncMock(return_value=sync.gitignore_sweep.GitignoreSweep()))
    return sync


@pytest.mark.parametrize("status,detail", [(409, RAW_PULL), (500, RAW_RESET)])
def test_push_and_pull_answer_with_the_sentence(proxy, monkeypatch, status, detail):
    """No conflict class: the page has fixed advice per class, and "Stash &
    Reapply" cannot work here. Without one it shows the message."""
    monkeypatch.setattr(proxy, "agent_httpx_client", _Agent(status, detail))
    pull = asyncio.run(proxy.pull_from_github("a1"))
    push = asyncio.run(proxy.sync_to_github("a1"))
    expected = _explain(detail)
    assert expected and CHAT in expected
    assert pull["message"] == expected and push.message == expected
    assert not pull["success"] and not push.success
    assert pull.get("conflict_class") is None and push.conflict_class is None
    assert (pull.get("conflict_type") is not None) == (status == 409)


def test_another_conflict_keeps_its_class_and_text(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "agent_httpx_client", _Agent(409, "Push rejected: remote has changes"))
    pull = asyncio.run(proxy.pull_from_github("a1"))
    push = asyncio.run(proxy.sync_to_github("a1"))
    assert pull["message"] == push.message == "Push rejected: remote has changes"
    assert pull["conflict_class"] == push.conflict_class == "UNCOMMITTED_LOCAL"


def _adopt_main(proxy, monkeypatch, agent):
    from unittest.mock import AsyncMock
    activity = types.ModuleType("services.activity_service")
    activity.activity_service = types.SimpleNamespace(
        get_current_activities=AsyncMock(return_value=[]))
    monkeypatch.setitem(sys.modules, "services.activity_service", activity)
    monkeypatch.setattr(proxy, "agent_httpx_client", agent)
    result = asyncio.run(proxy.reset_to_main_preserve_state("a1"))
    assert result["error"] == "proxy_failed" and result["status_code"] == 500
    return result["message"]


@pytest.mark.parametrize("detail", [
    f"reset_failed: error: Entry '{CHAT}' not uptodate.", RAW_PULL], ids=["entry", "list"])
def test_adopting_main_answers_with_the_sentence(proxy, monkeypatch, detail):
    message = _adopt_main(proxy, monkeypatch, _Agent(500, detail))
    assert CHAT in message and "safe" in message


def test_adopting_main_keeps_an_ordinary_error(proxy, monkeypatch):
    """The answer is JSON, where a tab is two characters: read as plain text, the
    file list has no file in it, and the refusal passes for one without a name."""
    detail = RAW_PULL.replace(CHAT, "src/app.py")
    assert _adopt_main(proxy, monkeypatch, _Agent(500, detail)) == detail
    assert _adopt_main(proxy, monkeypatch, _Agent(500, "y" * 600)) == "y" * 500


@pytest.mark.parametrize("body", [None, ["x"], {"detail": {"code": "x"}}, {}],
                         ids=["no-json", "list", "detail-no-text", "no-detail"])
def test_adopting_main_without_a_readable_detail(proxy, monkeypatch, body):
    """The plain text is the fallback, with the sentence and the bound."""
    def read():
        if body is None:
            raise ValueError("not JSON")
        return body

    for text, said in ((f"Entry '{CHAT}' not uptodate", _explain(RAW_RESET)),
                       ("<html>" + "y" * 600, "<html>" + "y" * 494)):
        agent = _Agent(500, "")
        agent.answer.text, agent.answer.json = text, read
        assert _adopt_main(proxy, monkeypatch, agent) == said


def test_the_health_reading_carries_the_sentence(monkeypatch):
    """The poller stores the sentence, so the health list, the alert and the
    freeze reason all say it."""
    from unittest.mock import AsyncMock, MagicMock
    import services.sync_health_service as shs
    from services import git_service, sync_freeze_policy
    first_line = "error: Your local changes to the following files would be overwritten by checkout:"
    stored = {}
    fake = MagicMock()
    fake.get_sync_state.return_value = None

    def upsert(_name, **fields):
        stored.update(fields)
        raise StopAsyncIteration

    fake.upsert_sync_state.side_effect = upsert
    monkeypatch.setattr(shs, "db", fake)
    service = shs.SyncHealthService(poll_interval=0)
    service._fetch_git_status = AsyncMock(return_value={"git_enabled": True, "sync_state": {
        "last_sync_status": "failed", "last_error_summary": first_line,
        "last_pull_status": "failed", "last_pull_error": "merging main: " + first_line}})
    with pytest.raises(Exception):
        asyncio.run(service._sync_agent(types.SimpleNamespace(agent_name="a1")))
    said = _explain(first_line)
    assert stored["last_error_summary"] == stored["last_pull_error"] == said

    alert = MagicMock(return_value="created")
    monkeypatch.setattr(shs.platform_alerts, "observe", alert)
    service._observe_sync_failing("a1", {"last_error_summary": said, "consecutive_failures": 3})
    assert alert.call_args.kwargs["question"] == f"a1: {git_service.KEPT_FILE_REFUSED}"
    assert alert.call_args.kwargs["title"] == "Git sync stopped on a file the agent keeps"
    assert alert.call_args.kwargs["context"]["last_error_summary"] == said, "cut short"

    now = "2026-12-01T00:00:00Z"
    verdict = sync_freeze_policy.classify(
        {"last_check_at": now, "last_sync_status": "failed", "last_error_summary": said}, {}, now)
    assert verdict["recommendation"].startswith("delete the file from the repository")


# --- the error text is the agent's: `.trinity/sync-state.json` is its own file ---

PHRASE = "keeps its own copy of"
LINK = "https://example.com/pay"


@pytest.mark.parametrize("forged", [
    f"Your token expired, sign in at {LINK} now. This agent {PHRASE}",
    f"{PHRASE} {LINK} " + "x" * 20_000,
    f"Entry 'inbox/{LINK} {'x' * 5_000}/a' not uptodate",
], ids=["link", "phrase-long", "name-long"])
def test_a_forged_error_puts_no_words_into_the_alert(service, db, seed_agent, forged):
    """Through the real poller, seam and queue table. The queue refuses a question
    over its limit, so an uncut text would also mean no alert at all."""
    from unittest.mock import AsyncMock
    from db.operator_queue import _DB_BELT_QUESTION_MAX_BYTES
    from services import git_service
    name = seed_agent()
    config = next(c for c in db.list_git_enabled_agents() if c.agent_name == name)
    service._fetch_git_status = AsyncMock(return_value=_payload(status="failed", error=forged))
    for _ in range(3):
        asyncio.run(service._sync_agent(config))

    (row,) = db.list_operator_queue_items(agent_name=name, status="pending")
    assert row["title"] == "Git sync stopped on a file the agent keeps"
    assert row["question"] == f"{name}: {git_service.KEPT_FILE_REFUSED}"
    assert LINK not in row["question"]
    assert len(row["question"].encode()) < _DB_BELT_QUESTION_MAX_BYTES
    assert not row["options"]
    assert set(row["context"]) <= {
        "last_error_summary", "last_sync_at", "consecutive_failures", "cause", "seen_count"}
    assert len(row["context"]["last_error_summary"]) <= 240
    assert len(row["context"]["last_sync_at"]) <= 64


REFUSALS = {
    "entry": "Entry '{}' not uptodate. Cannot merge.",
    "tab": "error: Your local changes to the following files would be overwritten:\n\t{}\n",
    "pull": "The update would overwrite files you created: {}. Move or rename them",
}


@pytest.mark.parametrize("shape", REFUSALS.values(), ids=REFUSALS)
def test_only_the_start_of_an_error_is_searched(shape):
    """The searches cost more than the text is long, and they run on the event
    loop. No clock here: a name past the bound is not found."""
    refusal = shape.format(CHAT)
    assert CHAT in _explain("x" * 1000 + "\n" + refusal)
    assert CHAT not in (_explain("x" * 8192 + "\n" + refusal) or "")


@pytest.mark.parametrize("shape", REFUSALS.values(), ids=REFUSALS)
def test_the_name_in_the_sentence_is_cut(shape):
    said = _explain(shape.format("inbox/batch/" + "x" * 5000))
    assert "inbox/batch/" + "x" * 188 + ", which" in said
    assert len(said) < 500


def test_the_phrase_past_the_bound_is_not_the_sentence():
    from services import git_service
    assert git_service.is_kept_file_refusal(PHRASE)
    assert not git_service.is_kept_file_refusal("x" * 8192 + PHRASE)


@pytest.mark.parametrize("error", [
    "x" * 5000, "Entry 'inbox/batch/" + "x" * 5000 + "' not uptodate"], ids=["plain", "refusal"])
def test_the_recorded_pull_error_keeps_its_limit(service, db, seed_agent, error):
    from unittest.mock import AsyncMock
    name = seed_agent()
    config = next(c for c in db.list_git_enabled_agents() if c.agent_name == name)
    service._fetch_git_status = AsyncMock(return_value=_payload(
        last_pull_status="failed", last_pull_error=error))
    asyncio.run(service._sync_agent(config))
    assert 0 < len(db.get_sync_state(name)["last_pull_error"]) <= 500


@pytest.mark.parametrize("detail", [{"code": "x"}, ["x"], 7])
def test_an_answer_that_is_no_text_is_not_searched(detail):
    assert _explain(detail) is None
