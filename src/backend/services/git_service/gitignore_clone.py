"""The creation-time gitignore merge (#2069) and the readiness it waits on.

Split out of `gitignore.py` (#1028), for the same reason as
`gitignore_sweep.py`: #2529 grew that module past the 800-line threshold. This
half is the one that runs ONCE, just after an agent is cloned — fire-and-forget,
gated on the agent server answering `/health`, merging the fleet-wide list into
a workspace nobody has pushed from yet — as against the sweep that runs on every
Push.

Sibling calls go through the module object (`gitignore.<name>`), never a
from-import: a from-import freezes the binding, and test_2069's readiness probes
went dark exactly that way mid-split.
"""
import asyncio
import os
import shlex
import logging
from typing import Optional, Dict, Any

from database import db
from services.agent_auth import agent_httpx_client
from services.docker_service import get_agent_container, execute_command_in_container

from . import gitignore, gitignore_credentials

logger = logging.getLogger(__name__)

_MERGE_READY_TIMEOUT_SECONDS = int(
    os.getenv("TRINITY_GITIGNORE_MERGE_TIMEOUT_SECONDS", "1800")
)

_MERGE_READY_INTERVAL_SECONDS = int(
    os.getenv("TRINITY_GITIGNORE_MERGE_INTERVAL_SECONDS", "5")
)

_MERGE_EXEC_TIMEOUT_SECONDS = 30

_MERGE_POLLER_CONCURRENCY = int(os.getenv("TRINITY_GITIGNORE_MERGE_CONCURRENCY", "6"))

_gitignore_merge_semaphore = asyncio.Semaphore(_MERGE_POLLER_CONCURRENCY)

_inflight_gitignore_merge_tasks: "set[asyncio.Task]" = set()


def _git_auto_sync_baked(
    config,
    github_repo: Optional[str],
    github_pat: Optional[str],
    fork_upstream: Optional[str],
) -> bool:
    """Does this agent bake ``GIT_SYNC_AUTO='true'`` at creation? — the single
    owner of that predicate (the ent#109 `_apply_git_env_from_db` "single owner
    of the env gate" discipline; used at both `crud.py::_apply_github_env` and
    the #2069 merge spawn).

    Mirrors `_apply_github_env` verbatim: the flag is set inside `if
    github_repo:` when `(not source_mode or fork_upstream) and github_pat`. The
    in-container auto-sync loop gates purely on this env var, so this predicate —
    NOT the `_materialize_agent_files` DB-flag block, which additionally excludes
    ephemeral ghosts (`and not config.ephemeral`) — is exactly the population
    whose loop auto-commits, and therefore exactly what the #2069 merge must
    cover: an ephemeral non-source `github:`+PAT ghost bakes the env, auto-commits
    from birth, and is never operator-Pushed, so the DB-flag-gated path would
    leave it leaking unremediated.
    """
    return (
        bool(github_repo)
        and bool(github_pat)
        and (not config.source_mode or bool(fork_upstream))
    )


async def _probe_agent_server_ready(agent_name: str) -> bool:
    """One DIRECT agent-server `/health` probe (#2069 / #1159).

    Direct (`agent_httpx_client` → `http://agent-{name}:8000/health`), NEVER the
    backend proxy route, which masks a mid-startup `httpx.ConnectError` as an
    HTTP 200 fallback body carrying a `message` key (ent#15 / learnings
    2026-08-04). Until the server is up the connect raises and we return False;
    a real 200 returns True. `/health` is the ONE path the agent-server auth
    middleware exempts, so the probe needs nothing beyond what the client stamps.
    """
    try:
        async with agent_httpx_client(
            agent_name, timeout=_MERGE_READY_INTERVAL_SECONDS
        ) as client:
            resp = await client.get(f"http://agent-{agent_name}:8000/health")
            return resp.status_code == 200
    except Exception:
        return False


async def _container_has_git_dir(container_name: str) -> bool:
    """True iff `/home/developer/.git` exists (one exec)."""
    result = await execute_command_in_container(
        container_name=container_name,
        command='bash -c "[ -d /home/developer/.git ]"',
        timeout=5,
    )
    return result.get("exit_code") == 0


def _build_untrack_dropped_documents_command(git_dir: str) -> str:
    """Untrack committed uploaded documents, and only those, at agent start
    (abilityai/trinity-enterprise#1373).

    THE ONE EXCEPTION to #2069's rule that the start path PREVENTS and only a
    Push REMEDIATES. An auto-sync agent that is never Pushed would otherwise
    keep every document committed before the fix tracked, and its next 15-min
    cycle commits a re-dropped document of the same name all over again — the
    ignore rule cannot stop a file git already tracks. The two patterns cover
    only the folders the platform writes people's documents into, so this is
    narrower than a broad sweep at start; every other managed rule stays the
    Push's job. It is not free: a subfolder the AGENT keeps under `inbox/` or
    `uploads/` (or, in a repo rooted at `~/workspace`, its own `inbox/<x>/`)
    matches too, and is untracked here with an alert naming it — the agent's
    own negation is the way to keep it, and the next sync commits the removal.

    Narrow by construction: the pathspecs are derived from
    ``gitignore._DROPPED_DOCUMENT_PATTERNS``, and ``ls-files -ci --exclude-standard``
    still asks git whether each file is ignored, so an agent's own negation
    (``!inbox/<folder>/<file>``) keeps a document tracked. Index only — the
    working tree is untouched. Reports in the sweep's ``removed`` tags so
    ``gitignore_sweep._parse_gitignore_sweep`` reads it, and only AFTER a
    successful ``git rm`` (the ``&&`` chain), as the Push sweep does.
    """
    q = shlex.quote
    specs = " ".join(
        q(f":(glob){p.lstrip('/')}") for p in gitignore._DROPPED_DOCUMENT_PATTERNS
    )
    script = (
        f"cd {q(git_dir)} && "
        f"ignored=$(git ls-files -ci --exclude-standard -- {specs}) && "
        'if [ -n "$ignored" ]; then '
        f"git ls-files -ci -z --exclude-standard -- {specs} | "
        "xargs -0 git rm --cached --quiet -r --; "
        "fi && "
        '{ [ -z "$ignored" ] || { printf \'%s\\n\' "$ignored" | wc -l | tr -d " " | '
        f"sed 's#^#{gitignore.gitignore_sweep._SWEEP_TAG_REMOVED_COUNT}#'; "
        'printf \'%s\\n\' "$ignored" | '
        f"head -n {gitignore.gitignore_sweep._SWEEP_PROBE_LINE_CAP} | "
        f"sed 's#^#{gitignore.gitignore_sweep._SWEEP_TAG_REMOVED}#'; }}; }}"
    )
    return f"bash -c {shlex.quote(script)}"


async def _untrack(container_name: str, command: str):
    """Run one untrack exec; its sweep record, or ``None`` when the exec failed.

    A failed exec reports nothing: never alert on paths that may still be
    tracked. A raising exec (a timeout) is a failure too, so one untrack cannot
    stop the next."""
    try:
        result = await asyncio.wait_for(
            execute_command_in_container(
                container_name=container_name,
                command=command,
                timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
            ),
            timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        result = {"exit_code": None, "output": repr(exc)}
    if isinstance(result, dict) and result.get("exit_code") == 0:
        return gitignore.gitignore_sweep._parse_gitignore_sweep("", result.get("output"))
    output = result.get("output") if isinstance(result, dict) else result
    logger.warning(
        "untrack exec failed in %s; retried at the next start or Push: %s",
        container_name, str(output)[:200],
    )
    return None


async def merge_gitignore_after_clone(
    agent_name: str,
    *,
    untrack_dropped_documents: bool = False,
    trigger: Optional[str] = None,
) -> None:
    """Readiness-gated fire-and-forget merge of `gitignore._GITIGNORE_PATTERNS` into a
    fresh `github:` agent's `.gitignore`, so the first in-container auto-sync
    cycle stages none of the ignored runtime/credential paths (#2069).

    Two-tier safety property:
      * **Creation-time = PREVENT** — merge-only (NO `_build_rm_cached_ignored_
        command`). The generated `.env`/`.mcp.json` are written post-clone as
        UNTRACKED files, so a merge-installed `.gitignore` stops `git add -A`
        from ever staging them (the common case). Untracking the template's own
        committed content just because it matches a broad pattern would be
        surprising; a repository that COMMITTED a credential file is the one
        exception, below.
      * **Push = REMEDIATE** — `gitignore._migrate_workspace_gitignore` still does
        merge + untrack, unchanged (AC#5: no behaviour change on `sync_to_github`).
      * **Every call, credential files** — after the merge, a committed file
        that git's rules ignore and a credential rule matches is untracked
        (`gitignore_credentials.build_untrack_credential_files_command`), at
        creation too: an auto-sync agent created from a repository that already
        tracks one would otherwise re-commit every refresh of it. Index only;
        a failure leaves today's behaviour and is retried at the next start or
        Push. ``trigger`` names the call in the alert (``"creation"``,
        ``"start"``, ``"auto_sync"``; derived from the flag when omitted).
      * **Start, uploaded documents only** — ``untrack_dropped_documents=True``
        (passed by the start/recreate path, never by creation) adds the ONE
        exception to "start = prevent": after the merge it untracks committed
        uploaded documents (`_build_untrack_dropped_documents_command`)
        and files the same operator alert a Push sweep files
        (abilityai/trinity-enterprise#1373). An auto-sync agent that is never
        Pushed would otherwise re-commit a re-dropped document forever.

    Merge point — the central correctness question. The merge must run AFTER
    startup.sh finishes ALL of its git setup and BEFORE the first auto-sync
    cycle, WITHOUT relying on the 900s pre-first-cycle sleep for correctness. The
    gate is **agent-server /health readiness ∧ /home/developer/.git present**:
      * The agent server is launched ONCE, at startup.sh:517 — strictly after the
        entire git block (clone → tar-merge → `git checkout` of the source/working
        branch → remote-config). A filesystem gate like `.git ∧ ¬.trinity-clone-
        tmp` fires mid-git-setup, where a later `git checkout` can REVERT the
        merged `.gitignore` (target branch ships a different one) or FAIL on the
        uncommitted change — and because the poll fires the merge once and exits,
        a reverted merge is not retried (Codex #1). `/health` responding proves
        startup.sh is past ALL working-tree mutation, and is still ~900s before
        the auto-sync loop (which lives inside that same server) runs its first
        cycle. The readiness gate is therefore STRONGER than the filesystem check.
      * The probe is DIRECT — the backend proxy masks a mid-startup ConnectError
        as a 200 fallback body (ent#15).
      * `.git` present handles the failed-clone case: the server still launches
        (startup.sh has no `set -e`), so `/health` comes up, but `.git` is absent
        → skip (nothing to pollute; the Push migration is the backstop).

    Bounded & non-fatal: a monotonic deadline (`_MERGE_READY_TIMEOUT_SECONDS`,
    sized to clone + startup, NOT the 900s cycle), a module-level Semaphore cap on
    the DOCKER-EXEC section only (batch creation must not starve the shared 4-thread
    Docker pool), and `asyncio.wait_for` around every exec/HTTP. wait_for frees the
    TASK, not the pinned pool thread. The readiness poll runs OUTSIDE the Semaphore
    — it is pure agent-`/health` HTTP and touches no pool thread, so capping it
    would let slow-booting agents head-of-line-block a healthy agent's merge past
    its own first cycle. Any failure logs and returns; on deadline the Push
    migration remains the backstop.

    Known limitation: a backend restart within the readiness-wait window loses
    this in-memory task. Acceptable for a P2 — the Push migration remediates and
    #1703 is the structural fix.
    """
    container_name = f"agent-{agent_name}"
    trigger = trigger or ("start" if untrack_dropped_documents else "creation")
    sweep = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _MERGE_READY_TIMEOUT_SECONDS
    ready = False
    try:
        # Readiness poll — pure agent-`/health` HTTP, NOT a Docker exec, so it runs
        # OUTSIDE `_gitignore_merge_semaphore` (which bounds only the Docker-pool
        # exec section below). Holding the pool cap across a <=1800s readiness wait
        # would let slow-booting agents head-of-line-block a healthy agent's merge
        # past its own first auto-sync cycle — re-opening the leak this fix closes.
        while loop.time() < deadline:
            try:
                ready = await asyncio.wait_for(
                    _probe_agent_server_ready(agent_name),
                    timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                ready = False
            if ready:
                break
            await asyncio.sleep(_MERGE_READY_INTERVAL_SECONDS)

        if not ready:
            logger.warning(
                "[#2069] agent-server for %s never became ready within %ss; "
                "skipping the creation .gitignore merge — the Push migration "
                "remains the backstop.",
                agent_name,
                _MERGE_READY_TIMEOUT_SECONDS,
            )
            return

        # Docker-exec section (`.git` check / `gitignore._git_toplevel` / merge) — bound the
        # shared 4-thread pool HERE. Each exec is short, so the cap drains fast even
        # under batch creation; a queued agent's exec still lands well inside its
        # ~900s pre-first-cycle window because it is no longer stuck behind other
        # agents' readiness waits.
        async with _gitignore_merge_semaphore:
            # Server is up ⟹ startup.sh is past ALL git mutation (single launch
            # point, sequential) — no more `git checkout` can revert the merge.
            try:
                has_git = await asyncio.wait_for(
                    _container_has_git_dir(container_name),
                    timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                has_git = False
            if not has_git:
                logger.info(
                    "[#2069] %s is ready but has no .git (failed clone / not "
                    "git-bound); skipping the creation .gitignore merge.",
                    agent_name,
                )
                return

            # The gate already proved a repo exists, so resolve the toplevel with
            # `gitignore._git_toplevel` (None → skip) rather than `gitignore._detect_git_dir`'s
            # heuristic fallback — safer to skip on unresolved than merge against
            # a guessed path.
            try:
                git_dir = await asyncio.wait_for(
                    gitignore._git_toplevel(container_name),
                    timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                git_dir = None
            if git_dir is None:
                logger.info(
                    "[#2069] could not resolve the git toplevel for %s; "
                    "skipping the creation .gitignore merge.",
                    agent_name,
                )
                return

            await asyncio.wait_for(
                execute_command_in_container(
                    container_name=container_name,
                    command=gitignore._build_gitignore_merge_command(git_dir),
                    timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
                ),
                timeout=_MERGE_EXEC_TIMEOUT_SECONDS,
            )
            logger.info(
                "[#2069] seeded the canonical .gitignore for %s at %s before "
                "its first auto-sync cycle.",
                agent_name,
                git_dir,
            )

            credentials = await _untrack(
                container_name,
                gitignore_credentials.build_untrack_credential_files_command(
                    git_dir, gitignore._GITIGNORE_UNTRACK_PATTERNS
                ),
            )
            documents = None
            if untrack_dropped_documents:
                documents = await _untrack(
                    container_name, _build_untrack_dropped_documents_command(git_dir)
                )
            sweep = gitignore.gitignore_sweep._combine_sweeps(credentials, documents)

        # Outside the Docker-pool cap: the alert touches no container.
        if sweep is not None and sweep.changed_tracking:
            await gitignore.gitignore_sweep._emit_gitignore_untracked_alert(
                agent_name, sweep, trigger=trigger
            )
    except Exception as exc:
        logger.warning(
            "[#2069] creation .gitignore merge failed for %s: %s. "
            "The Push migration remains the backstop.",
            agent_name,
            exc,
        )


def spawn_gitignore_merge_after_clone(
    agent_name: str,
    *,
    untrack_dropped_documents: bool = False,
    trigger: Optional[str] = None,
) -> None:
    """Fire ``merge_gitignore_after_clone`` fire-and-forget (mirrors
    `activity_service.spawn_close_execution_activity`): zero creation latency;
    the merge lands within one poll interval of agent-server readiness.

    The Docker-exec section is bounded INSIDE the coro by
    `_gitignore_merge_semaphore`, so an excess spawn's merge exec queues rather
    than piling another concurrent exec onto the shared Docker pool; the readiness
    poll runs OUTSIDE the cap (pure agent-`/health` HTTP, no pool thread). A strong
    ref in `_inflight_gitignore_merge_tasks` defeats the
    asyncio `create_task` GC footgun. With no running loop the coro is closed and
    the spawn is skipped (logged), never raised — the Push migration is the
    backstop.
    """
    coro = merge_gitignore_after_clone(
        agent_name, untrack_dropped_documents=untrack_dropped_documents, trigger=trigger
    )
    try:
        task = asyncio.create_task(coro)
        _inflight_gitignore_merge_tasks.add(task)
        task.add_done_callback(_inflight_gitignore_merge_tasks.discard)
    except RuntimeError as e:
        coro.close()
        logger.debug(
            "[#2069] spawn_gitignore_merge_after_clone skipped (no loop): %s", e
        )


# Mark, in `provisioning.initialize_git_in_container`'s command list, where the
# credential untrack runs: after the reset that adopts origin/main's index and
# before `git add .`, as its own exec (the command is a complete `bash -c '…'`,
# never spliced into that loop's double-quoted wrapper). The empty-remote branch
# uses the second one: there the whole local history is pushed, so a credential
# file anywhere in it refuses the connection first.
UNTRACK_CREDENTIALS = object()
UNTRACK_CREDENTIALS_AND_CHECK_HISTORY = object()
UNTRACK_STEPS = (UNTRACK_CREDENTIALS, UNTRACK_CREDENTIALS_AND_CHECK_HISTORY)


def init_merge_error(result: Any) -> Optional[str]:
    """Initialization's `.gitignore` merge result as an error message, or None.

    Fails closed: the credential untrack asks git which files its rules ignore,
    so with no rules in place it finds nothing and `git add .` would stage
    every credential file in the home directory."""
    if isinstance(result, dict) and result.get("exit_code") == 0 and not result.get("timed_out"):
        return None
    output = result.get("output", "") if isinstance(result, dict) else result
    return (
        "Could not write the managed .gitignore before the initial commit, so "
        f"nothing was committed or pushed. Output: {output}"
    )


async def untrack_credentials_before_commit(
    agent_name: str, git_dir: str, run_exec, timeout: int, step: object = UNTRACK_CREDENTIALS
) -> Optional[str]:
    """Untrack committed credential files before repository initialization
    stages anything; an error message when that could not be done.

    Fails CLOSED, unlike the start and creation paths: a person is waiting on
    the call, and committing and pushing a known credential file is the outcome
    the untrack exists to prevent. ``run_exec`` is the caller's own exec, so
    initialization keeps one exec seam (and one per-step timeout).

    With ``UNTRACK_CREDENTIALS_AND_CHECK_HISTORY`` (an empty remote, which
    receives the whole local history) a credential file in any local commit
    refuses the connection: nothing is pushed, the agent's history is left as
    it is, and the operator alert says how to proceed.
    """
    container_name = f"agent-{agent_name}"
    sweep_module = gitignore.gitignore_sweep
    if step is UNTRACK_CREDENTIALS_AND_CHECK_HISTORY:
        checked = await run_exec(
            container_name=container_name,
            command=gitignore_credentials.build_history_credential_check_command(
                git_dir, gitignore._GITIGNORE_UNTRACK_PATTERNS
            ),
            timeout=timeout,
        )
        if checked.get("exit_code") != 0 or checked.get("timed_out"):
            return (
                "Could not check the local history for credential files, so "
                f"nothing was committed or pushed. Output: {checked.get('output', '')}"
            )
        found = list(dict.fromkeys(sweep_module._tagged_output_lines(
            checked.get("output"), sweep_module._SWEEP_TAG_HISTORY_CREDENTIAL
        )))
        if found:
            await sweep_module._emit_credential_history_alert(agent_name, found)
            return (
                "Refused: the local history this would push contains credential "
                f"files ({', '.join(found[:20])}). Nothing was pushed. "
                + sweep_module.CREDENTIAL_HISTORY_REMEDY
            )
    result = await run_exec(
        container_name=container_name,
        command=gitignore_credentials.build_untrack_credential_files_command(
            git_dir, gitignore._GITIGNORE_UNTRACK_PATTERNS
        ),
        timeout=timeout,
    )
    if result.get("exit_code") != 0 or result.get("timed_out"):
        return (
            "Could not untrack committed credential files before the initial "
            "commit, so nothing was committed or pushed. Output: "
            f"{result.get('output', '')}"
        )
    sweep = sweep_module._parse_gitignore_sweep("", result.get("output"))
    await sweep_module._emit_gitignore_untracked_alert(
        agent_name, sweep, trigger="initialize"
    )
    return None


async def spawn_gitignore_merge_on_auto_sync_enabled(agent_name: str) -> bool:
    """Turning auto-sync on starts unattended commits, so run what an agent
    start with auto-sync on runs: the merge and the credential untrack. The
    start path is gated on the flag, so an agent started with auto-sync off and
    switched on later would otherwise begin committing with neither.

    Only for a RUNNING container (the merge waits for agent-server readiness
    and would otherwise poll a stopped one until its deadline); a stopped agent
    gets both at its next start. The state read runs off the event loop.
    Returns whether it spawned.
    """
    try:
        from services import docker_utils

        if await docker_utils.agent_container_state_async(agent_name) != "running":
            return False
        spawn_gitignore_merge_after_clone(agent_name, trigger="auto_sync")
        return True
    except Exception as exc:  # the toggle itself has already been saved
        logger.warning("auto-sync merge spawn failed for %s: %s", agent_name, exc)
        return False
