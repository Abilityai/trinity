"""Script playbooks (#1512) — resolver.

A playbook whose SKILL.md frontmatter declares ``script: <file>`` is run as
that file, with no model in the loop. This module decides, for a message, whether
it is such a call (``resolve``) and whether it may run (``check_controls``).
The runner, the audit trail and the seams that call this arrive in later
checkpoints; no SQL and no HTTP live here (Invariant #1).

The contract ``resolve`` enforces:

* **Name.** ``^/([A-Za-z0-9][A-Za-z0-9_-]{0,63})(\\s|$)`` after leading
  whitespace. Anything else is not a playbook call and costs no exec.
* **Declaration.** Read live from the container (one exec). No SKILL.md, no
  frontmatter, or no ``script`` key ⇒ ``None`` (the model path, unchanged).
  A present but invalid ``script`` value ⇒ ``script_declaration_invalid``.
* **Containment.** The declared file's realpath must stay inside the realpath
  of the playbook folder — checked in the container (symlinks resolve there)
  and re-checked here on the answer. Outside ⇒ ``script_outside_playbook``;
  absent or not a regular file ⇒ ``script_not_found``; not executable ⇒
  ``script_not_executable``.
* **Arguments.** The text after the name, split with ``shlex`` into argv.
  Never pasted into a shell line. Bad quoting, a NUL, more than
  ``MAX_ARGS`` arguments or more than ``MAX_ARGS_BYTES`` ⇒ ``script_args_invalid``.
* **Stopped agent.** A container that is not running is not asked: the
  call keeps today's answer for its door (ruling 2026-12-08).
* **Determinism.** A read that fails for any reason other than "no such
  playbook" is retried once, then ⇒ ``script_resolve_failed``. A call to a
  script playbook never falls through to a model turn because Docker blinked.

Every exec is an argv list, as the agent's own uid, whose shell text is one of
the module constants in ``_CONSTANT_SCRIPTS``; the folder and the declared path
reach it only as positional parameters.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import posixpath
import queue
import re
import secrets
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional, Tuple

from database import db
from services import docker_service
from services import peer_skill_policy, skill_gate_service, tool_access_profiles, turn_tier_service
from services.skill_packaging import parse_frontmatter
from utils.sign_in_token import split_key_ref

logger = logging.getLogger(__name__)

SKILLS_ROOT = "/home/developer/.claude/skills"

CALL_RE = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,63})(?:\s|$)")
MAX_ARGS = 64
MAX_ARGS_BYTES = 8 * 1024
MAX_DECLARATION_CHARS = 255
SKILL_MD_READ_BYTES = 256 * 1024
EXEC_TIMEOUT_S = 10

# Exit codes of the constant scripts.
_EXIT_NO_FILE = 3
_EXIT_OUTSIDE = 4
_EXIT_NOT_EXECUTABLE = 6
_EXIT_FOLDER_LINK = 7
_EXIT_LINKED_ANCESTOR = 8
_EXIT_HARD_LINK = 9
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

# Read SKILL.md: exit 3 when it does not exist, else at most N bytes of it.
_READ_SCRIPT = (
    'if [ ! -e "$1" ]; then exit 3; fi; '
    'exec head -c "$2" -- "$1"'
)

# Containment: $1 = playbook folder, $2 = declared relative path. The folder
# itself must not be a symlink (exit 7); its real path must equal its literal
# path, so no linked ancestor moves the root (exit 8, review S3); the file
# must have exactly one hard link (exit 9, review S3).
# Prints "<folder realpath>\0<script realpath>\0<script sha256>" on success.
_CHECK_SCRIPT = (
    '[ -L "$1" ] && exit 7; '
    'd=$(realpath -e -- "$1") || exit 5; '
    '[ "$d" = "$1" ] || exit 8; '
    'p=$(realpath -e -- "$1/$2" 2>/dev/null) || exit 3; '
    'case "$p" in "$d"/*) ;; *) exit 4 ;; esac; '
    '[ -f "$p" ] || exit 3; '
    'l=$(stat -c %h -- "$p") || exit 5; [ "$l" = 1 ] || exit 9; '
    '[ -x "$p" ] || exit 6; '
    'h=$(sha256sum -- "$p") || exit 5; '
    "printf '%s\\0%s\\0%s' \"$d\" \"$p\" \"${h%% *}\""
)

_CONSTANT_SCRIPTS = frozenset({_READ_SCRIPT, _CHECK_SCRIPT})
_ARGV0 = "trinity-script-resolve"


class ScriptPlaybookRefusal(Exception):
    """A script playbook call refused before any run, with a named reason."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class ScriptCall:
    """A resolved script playbook call."""

    name: str          # the playbook (folder) name
    script: str        # the declared path, relative to the folder
    path: str          # realpath of the file to run, inside the folder
    argv: Tuple[str, ...]  # (path, *args)
    # Every name the playbook answers to: the folder name, plus the
    # frontmatter `name` when it differs. The gate is asked for all of them.
    names: Tuple[str, ...] = ()
    # sha256 of the file as resolved; re-checked by the exec that starts it.
    sha256: str = ""


def parse_call(message: str) -> Optional[Tuple[str, str]]:
    """``(name, rest)`` for a ``/name ...`` message, else None. No exec."""
    if not isinstance(message, str):
        return None
    text = message.lstrip()
    m = CALL_RE.match(text)
    if not m:
        return None
    return m.group(1), text[m.end(1):]


def split_args(rest: str) -> Tuple[str, ...]:
    """The caller's text after the name as argv; never a shell line."""
    if "\x00" in rest:
        raise ScriptPlaybookRefusal("script_args_invalid", "argument contains NUL")
    if len(rest.encode("utf-8", errors="replace")) > MAX_ARGS_BYTES:
        raise ScriptPlaybookRefusal("script_args_invalid", f"arguments exceed {MAX_ARGS_BYTES} bytes")
    try:
        args = shlex.split(rest)
    except ValueError as e:
        raise ScriptPlaybookRefusal("script_args_invalid", str(e))
    if len(args) > MAX_ARGS:
        raise ScriptPlaybookRefusal("script_args_invalid", f"more than {MAX_ARGS} arguments")
    return tuple(args)


def _validate_declaration(value) -> str:
    if not isinstance(value, str):
        raise ScriptPlaybookRefusal("script_declaration_invalid", "script must be a string")
    decl = value.strip()
    if not decl or len(decl) > MAX_DECLARATION_CHARS:
        raise ScriptPlaybookRefusal("script_declaration_invalid", "script is empty or too long")
    if "\x00" in decl or "\n" in decl or "\r" in decl:
        raise ScriptPlaybookRefusal("script_declaration_invalid", "script contains a control character")
    if decl.startswith("/") or ".." in decl.split("/"):
        raise ScriptPlaybookRefusal(
            "script_declaration_invalid", "script must be relative to the playbook folder, without '..'")
    return decl


_SCRIPT_LINE_RE = re.compile(r"^script\s*:", re.MULTILINE)


def _declaration(skill_md: str) -> Optional[Tuple[str, Optional[str]]]:
    """``(script, frontmatter name)`` of a script playbook, or None for none."""
    data, warning = parse_frontmatter(skill_md)
    if data is None:
        # Unparseable frontmatter: a script declaration we cannot read is a
        # refusal, never a model turn; anything else stays on the model path.
        if warning and _SCRIPT_LINE_RE.search(skill_md.split("\n---", 1)[0]):
            raise ScriptPlaybookRefusal("script_declaration_invalid", "frontmatter does not parse")
        return None
    if "script" not in data:
        return None
    fm_name = data.get("name")
    fm_name = fm_name.strip() if isinstance(fm_name, str) and fm_name.strip() else None
    return _validate_declaration(data["script"]), fm_name


async def _exec(container: str, script: str, *params: str) -> dict:
    return await docker_service.execute_command_in_container(
        container, ["sh", "-c", script, _ARGV0, *params],
        timeout=EXEC_TIMEOUT_S, user="developer",
    )


async def _read_skill_md(container: str, folder: str) -> Optional[str]:
    """SKILL.md text, None when absent; one retry, then ``script_resolve_failed``."""
    path = f"{folder}/SKILL.md"
    last = None
    for _attempt in range(2):
        result = await _exec(container, _READ_SCRIPT, path, str(SKILL_MD_READ_BYTES))
        if not result.get("timed_out"):
            if result.get("exit_code") == 0:
                return result.get("output") or ""
            if result.get("exit_code") == _EXIT_NO_FILE:
                return None
        last = result
    logger.warning("[script-playbook] %s: SKILL.md read failed twice (exit %s, timed_out %s)",
                   container, last.get("exit_code"), last.get("timed_out"))
    raise ScriptPlaybookRefusal("script_resolve_failed", "the playbook definition could not be read")


async def _contained_path(container: str, folder: str, decl: str) -> Tuple[str, str]:
    result = await _exec(container, _CHECK_SCRIPT, folder, decl)
    code = result.get("exit_code")
    if result.get("timed_out"):
        raise ScriptPlaybookRefusal("script_resolve_failed", "the script check timed out")
    if code == _EXIT_NO_FILE:
        raise ScriptPlaybookRefusal("script_not_found", decl)
    if code == _EXIT_OUTSIDE:
        raise ScriptPlaybookRefusal("script_outside_playbook", decl)
    if code == _EXIT_FOLDER_LINK:
        # Review item 3: a linked folder's realpath would become the
        # containment root, so a link to any directory would pass.
        raise ScriptPlaybookRefusal("script_outside_playbook", "the playbook folder is a symlink")
    if code == _EXIT_LINKED_ANCESTOR:
        raise ScriptPlaybookRefusal(
            "script_outside_playbook", "the playbook folder's real path is not its literal path")
    if code == _EXIT_HARD_LINK:
        raise ScriptPlaybookRefusal(
            "script_outside_playbook", "the script file has more than one hard link")
    if code == _EXIT_NOT_EXECUTABLE:
        raise ScriptPlaybookRefusal("script_not_executable", decl)
    if code != 0:
        raise ScriptPlaybookRefusal("script_resolve_failed", "the script check failed")
    parts = (result.get("output") or "").split("\x00")
    if len(parts) != 3:
        raise ScriptPlaybookRefusal("script_resolve_failed", "unexpected script check answer")
    real_folder, real_path, sha = parts
    # Re-check the container's answer here: absolute, normalised, strictly
    # inside the folder, one line.
    for p in (real_folder, real_path):
        if not p.startswith("/") or posixpath.normpath(p) != p or "\n" in p:
            raise ScriptPlaybookRefusal("script_outside_playbook", decl)
    if not real_path.startswith(real_folder.rstrip("/") + "/"):
        raise ScriptPlaybookRefusal("script_outside_playbook", decl)
    if not _SHA256_RE.fullmatch(sha):
        raise ScriptPlaybookRefusal("script_resolve_failed", "unexpected script check answer")
    return real_path, sha


# Why the last `resolve` in this task answered None without reading a
# declaration: "stopped" (the container was not running or is gone) or
# "absent" (no SKILL.md in the playbook folder). `dispatch` reads it to tell
# "cannot tell the form" from "the model form" when its caller states one.
_UNREAD: contextvars.ContextVar = contextvars.ContextVar("script_playbook_unread", default=None)


async def resolve(agent_name: str, message: str) -> Optional[ScriptCall]:
    """The script playbook ``message`` calls on ``agent_name``, or None.

    None means "not a script call": the caller continues on the model path
    exactly as today. Raises `ScriptPlaybookRefusal` with a named reason when
    the message calls a script playbook that must not run.
    """
    parsed = parse_call(message)
    if parsed is None:
        return None
    name, rest = parsed
    # Ruling 2026-12-08 (1): a container that is not running is not asked —
    # the call keeps today's answer for its door. `None` (Docker could not be
    # asked) is not proof of a stop: the read is tried and its failure named.
    state = await asyncio.to_thread(docker_service.agent_container_state, agent_name)
    if state in ("stopped", "missing"):
        _UNREAD.set("stopped")
        return None
    container = f"agent-{agent_name}"
    folder = f"{SKILLS_ROOT}/{name}"
    skill_md = await _read_skill_md(container, folder)
    if skill_md is None:
        _UNREAD.set("absent")
        return None
    found = _declaration(skill_md)
    if found is None:
        return None
    decl, fm_name = found
    # Review H6 (ruled): a script playbook answers to its folder only. A
    # frontmatter name that differs would let `/<that name>` reach a model.
    if fm_name and fm_name != name:
        raise ScriptPlaybookRefusal(
            "script_declaration_invalid",
            "a script playbook's frontmatter name must equal its folder name")
    args = split_args(rest)
    path, sha = await _contained_path(container, folder, decl)
    names = (name,)  # ruled H6: a differing frontmatter name was refused above
    return ScriptCall(name=name, script=decl, path=path, argv=(path, *args), names=names,
                      sha256=sha)


# ---------------------------------------------------------------------------
# Controls (H3–H5). A script run has no model and so no in-container hook:
# every control the hooks hold for a model-run playbook is asked here, in the
# backend, before any run. Each one fails CLOSED — anything but an explicit
# allow is a named refusal. No SQL here: every read goes through `db`.
# ---------------------------------------------------------------------------

# The tool-access lists a script cannot honour: each is a Claude Code hook or
# flag, and nothing wraps a `docker exec` (plan decision 9 / T6).
DENY_LIST_KEYS = ("disallowed_tools", "extra_bash_deny", "extra_path_deny")


async def check_gate(agent_name: str, call: ScriptCall, *, execution_id: Optional[str],
                     current_user=None) -> None:
    """H3 — the gate and the caller's grant, asked for the RESOLVED names.

    The question the in-container skill-gate hook asks at load
    (`skill_gate_service.check_invocation`), with two differences that make
    it fail closed: the peer rule's read is made here first and an unreadable
    read refuses (the hook's fail-open is not copied), and any verdict but
    ``allowed is True`` refuses.
    """
    names = list(call.names or (call.name,))
    try:
        assigned = peer_skill_policy.library_assigned(agent_name)
        if assigned and execution_id:
            row = await asyncio.to_thread(db.get_execution_requester, execution_id)
            caller = peer_skill_policy.run_requester(agent_name, row)
            if caller is not None:
                refused, unsure = peer_skill_policy.check_load(
                    agent_name, caller, names=names, invoked=call.name, resolved=True,
                    assigned=assigned, triggered_by=row.triggered_by)
                if refused or unsure:
                    raise ScriptPlaybookRefusal(
                        "skill_not_granted", f"{caller} holds no grant for {call.name}")
    except ScriptPlaybookRefusal:
        raise
    except Exception as e:  # noqa: BLE001 — unreadable ⇒ no run
        logger.warning("[script-playbook] %s: grant read failed: %s", agent_name, e)
        raise ScriptPlaybookRefusal("script_gate_unreadable", "the caller's grant could not be read")
    try:
        verdict = await skill_gate_service.check_invocation(
            agent_name, via="skill_tool", invoked=call.name, names=names, resolved=True,
            execution_id=execution_id, current_user=current_user)
    except Exception as e:  # noqa: BLE001 — unreadable ⇒ no run
        logger.warning("[script-playbook] %s: gate read failed: %s", agent_name, e)
        raise ScriptPlaybookRefusal("script_gate_unreadable", "the approval gate could not be read")
    if not (isinstance(verdict, dict) and verdict.get("allowed") is True):
        message = verdict.get("message") if isinstance(verdict, dict) else None
        raise ScriptPlaybookRefusal("script_gate_refused", message or call.name)


def check_shell(agent_name: str, *, execution_id: Optional[str]) -> None:
    """H4 — the turn tier's shell answer: the one the container's turn-tier
    route gives its hooks and the non-Claude runtimes. Unknown, unreadable or
    anything but ``shell is True`` ⇒ no run."""
    try:
        answer = turn_tier_service.turn_tier_answer(db, agent_name, execution_id)
    except Exception as e:  # noqa: BLE001 — unreadable ⇒ no run
        logger.warning("[script-playbook] %s: tier read failed: %s", agent_name, e)
        raise ScriptPlaybookRefusal("script_no_shell", "tier_unreadable")
    if not isinstance(answer, dict):
        raise ScriptPlaybookRefusal("script_no_shell", "tier_unknown")
    if answer.get("shell") is not True:
        raise ScriptPlaybookRefusal("script_no_shell", f"tier {answer.get('tier')}")
    # trinity-enterprise#1636: no hook can hold a script to one path, so a turn
    # held to the owner's list runs none while there is one.
    if answer.get("denied_rev") is not None:
        raise ScriptPlaybookRefusal("script_refused_tool_profile",
                                    "the owner keeps files or tools of this agent for themselves")


def check_tool_access(agent_name: str) -> None:
    """H5 — read-only mode and tool-access profiles are Claude Code hooks and
    flags; a script cannot be held to them, so either one refuses, naming
    which. The stored row is read strictly: a missing row or a stored value
    that does not parse refuses too."""
    try:
        row = db.get_tool_access_row(agent_name)
    except Exception as e:  # noqa: BLE001 — unreadable ⇒ no run
        logger.warning("[script-playbook] %s: tool-access read failed: %s", agent_name, e)
        raise ScriptPlaybookRefusal("script_refused_tool_profile", "tool access could not be read")
    if not isinstance(row, dict):
        raise ScriptPlaybookRefusal("script_refused_tool_profile", "tool access could not be read")
    if row.get("read_only") is not False:
        raise ScriptPlaybookRefusal("script_refused_read_only", "read-only mode is on")
    raw = row.get("guardrails_raw")
    try:
        cfg = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        cfg = None
    if not isinstance(cfg, dict):
        raise ScriptPlaybookRefusal("script_refused_tool_profile", "tool access could not be read")
    profile = tool_access_profiles.resolve(cfg, False)["profile"]
    if profile != tool_access_profiles.FULL:
        raise ScriptPlaybookRefusal("script_refused_tool_profile", f"profile {profile}")
    listed = [k for k in DENY_LIST_KEYS if cfg.get(k)]
    if listed:
        raise ScriptPlaybookRefusal("script_refused_tool_profile", f"deny list {', '.join(listed)}")


async def check_controls(agent_name: str, call: ScriptCall, *, execution_id: Optional[str],
                         current_user=None) -> None:
    """Every control, in order: gate and grant (H3), shell (H4), tool access
    (H5). Returns only when all of them allow; raises the first refusal."""
    await check_gate(agent_name, call, execution_id=execution_id, current_user=current_user)
    check_shell(agent_name, execution_id=execution_id)
    await asyncio.to_thread(check_tool_access, agent_name)


# ---------------------------------------------------------------------------
# Runner (H1, H6, H7, H7b, H7d) — ruled T13 shape: a BLOCKING exec, bounded in
# the container by a constant `timeout -k` argv prefix, on this module's own
# small thread pool (never the shared Docker pool). Caller text reaches the
# container only as positional argv after the declared file.
# ---------------------------------------------------------------------------

SCRIPT_CAP_S = 120
KILL_GRACE_S = 5
STDOUT_CAP = 256 * 1024
STDERR_CAP = 32 * 1024
# Ruled (#1512 security pass): the runner pool's size is a setting
# (system_settings → env → default 8, read once when the pool is built), and
# one agent holds at most PER_AGENT_RUNS of its permits, so one agent cannot
# stop every other agent's scripts.
POOL_SIZE_SETTING = "script_runner_pool_size"
POOL_SIZE_ENV = "SCRIPT_RUNNER_POOL_SIZE"
DEFAULT_POOL_SIZE = 8
MAX_POOL_SIZE = 64
PER_AGENT_RUNS = 2
# The outer await bound: the in-container bound plus the kill grace plus slack
# for Docker to return. Reached only when the in-container bound failed.
_OUTER_SLACK_S = 15
CUT_MARK = "[output cut at {n} bytes]"
_EXIT_TIMEOUT = 124
_EXIT_KILLED = 137

_run_pool: Optional[ThreadPoolExecutor] = None
# One permit per pool thread (review H2). A run takes a permit before its
# start row and refuses `script_capacity` when none is free, so a submitted
# exec always starts at once and the outer clock never runs on a queued job.
# The permit goes back when the worker thread ends, not when the await does.
_run_workers: Optional[threading.BoundedSemaphore] = None
_pool_lock = threading.Lock()
_agent_runs: dict = {}  # container name -> permits held


def _pool_size() -> int:
    """system_settings → env → DEFAULT_POOL_SIZE, clamped to 1..MAX_POOL_SIZE."""
    import os
    try:
        raw = db.get_setting_value(POOL_SIZE_SETTING)
    except Exception:  # noqa: BLE001 — unreadable setting: the env, then the default
        raw = None
    if raw in (None, ""):
        raw = os.environ.get(POOL_SIZE_ENV)
    try:
        n = int(raw) if raw not in (None, "") else DEFAULT_POOL_SIZE
    except (TypeError, ValueError):
        n = DEFAULT_POOL_SIZE
    return max(1, min(MAX_POOL_SIZE, n))


def _ensure_pool() -> ThreadPoolExecutor:
    """The runner pool and its permits, built on first use."""
    global _run_pool, _run_workers
    with _pool_lock:
        if _run_pool is None:
            n = _pool_size()
            _run_pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="script-run")
            _run_workers = threading.BoundedSemaphore(n)
        return _run_pool


def _take_permit(key: str) -> Optional[str]:
    """Take one runner permit for `key` (the container). None when taken,
    else the refusal detail: the agent's own bound or a full pool. The pool
    is built first (`_ensure_pool`, in a thread): this call reads nothing,
    so it runs on the loop with no await before the caller marks it held."""
    with _pool_lock:
        if _agent_runs.get(key, 0) >= PER_AGENT_RUNS:
            return f"agent_bound: this agent already runs {PER_AGENT_RUNS} scripts"
        if not _run_workers.acquire(blocking=False):
            return "pool_full: no script runner is free"
        _agent_runs[key] = _agent_runs.get(key, 0) + 1
    return None


def _give_permit(key: str) -> None:
    with _pool_lock:
        n = _agent_runs.get(key, 0) - 1
        if n > 0:
            _agent_runs[key] = n
        else:
            _agent_runs.pop(key, None)
    _run_workers.release()
# Execution ids are `token_urlsafe(16)`: `-` and `_` may lead (about one id
# in 32). The id only ever reaches a shell as `$1`, behind a fixed prefix.
_EID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
_SCHEDULE_ENV_KEYS = ("TRINITY_SCHEDULE_ID", "TRINITY_SCHEDULE_NAME", "TRINITY_SCHEDULE_FIRED_AT")

# Cancel: end every process of this run in the container. $1 = execution id.
# A run's processes carry TRINITY_EXECUTION_ID in their environment (set in
# the Exec Create body); the agent's uid can read its own processes' environ.
_SIGNAL_SCRIPT = (
    'n=0; for e in /proc/[0-9]*/environ; do '
    'if tr "\\000" "\\n" < "$e" 2>/dev/null | grep -qxF "TRINITY_EXECUTION_ID=$1"; then '
    'p=${e#/proc/}; p=${p%/environ}; [ "$p" = "$$" ] || { kill -@SIG@ "$p" 2>/dev/null && n=$((n+1)); }; '
    'fi; done; echo "$n"'
)
_CANCEL_SCRIPT = _SIGNAL_SCRIPT.replace("@SIG@", "TERM")
# The same sweep with KILL: after the cancel grace, and for a run whose
# stream a left-behind child held open (review H3, F2).
_KILL_SCRIPT = _SIGNAL_SCRIPT.replace("@SIG@", "KILL")
# The run (review item 2): the exec that starts the script first re-reads its
# sha256 and compares it with the one taken at resolve — in the same call, so
# no separate read leaves a window between check and start. On a mismatch it
# prints the run's nonce on stderr and exits 87 without running anything;
# the nonce is shifted off before `exec`, so the script cannot see or forge
# it. $1 nonce, $2 sha256, $3 kill grace, $4 cap, then the file and the
# caller's arguments as positional argv.
_EXIT_CHANGED = 87
_RUN_SCRIPT = (
    'n=$1; h=$2; g=$3; c=$4; shift 4; '
    's=$(sha256sum -- "$1" 2>/dev/null) || s=; '
    'if [ -z "$h" ] || [ "${s%% *}" != "$h" ]; then printf "%s" "$n" >&2; exit 87; fi; '
    'exec timeout -k "$g" "$c" "$@"'
)
_ARGV0_RUN = "trinity-script-run"
_CONSTANT_SCRIPTS = frozenset({_READ_SCRIPT, _CHECK_SCRIPT, _CANCEL_SCRIPT, _KILL_SCRIPT,
                               _RUN_SCRIPT})

# Execution ids whose run a cancel reached in this worker.
_cancelled: set = set()
# Review S5: one event per execution id, set by `cancel`, read by the worker
# thread immediately before it creates the exec.
_cancel_events: dict = {}
_cancel_events_lock = threading.Lock()


def _cancel_event(execution_id: str) -> threading.Event:
    with _cancel_events_lock:
        ev = _cancel_events.get(execution_id)
        if ev is None:
            ev = _cancel_events[execution_id] = threading.Event()
        return ev


def effective_cap(timeout_seconds: Optional[int]) -> int:
    """min(SCRIPT_CAP_S, the execution's timeout); a missing or bad timeout
    reads as the cap."""
    try:
        t = int(timeout_seconds) if timeout_seconds is not None else SCRIPT_CAP_S
    except (TypeError, ValueError):
        t = SCRIPT_CAP_S
    return max(1, min(SCRIPT_CAP_S, t if t > 0 else SCRIPT_CAP_S))


def run_argv(call: ScriptCall, cap: int, nonce: str) -> list:
    """The exec argv: the constant guard (`_RUN_SCRIPT`), then the resolved
    file and the caller's arguments as positional argv. The caller's text is
    never part of a shell line."""
    return ["sh", "-c", _RUN_SCRIPT, _ARGV0_RUN, nonce, call.sha256 or "",
            str(KILL_GRACE_S), str(int(cap)), *call.argv]


def run_env(call: ScriptCall, *, execution_id: str, triggered_by: Optional[str],
            schedule_env: Optional[dict] = None) -> dict:
    env = {
        "TRINITY_EXECUTION_ID": execution_id,
        "TRINITY_PLAYBOOK": call.name,
        "TRINITY_TRIGGERED_BY": str(triggered_by or ""),
        "TRINITY_ARGS_JSON": json.dumps(list(call.argv[1:])),
        # The exec's env wins over the container's. An image built before
        # #5257 carries `PYTHONPATH=/app:`, whose empty entry imports from
        # the start folder ahead of the standard library, and a container
        # recreated from it keeps that for every `docker exec` process.
        "PYTHONPATH": "/app",
    }
    for key in _SCHEDULE_ENV_KEYS:
        value = (schedule_env or {}).get(key)
        if value is not None:
            env[key] = str(value)
    return env


# Review R2: the least an overrun buffer's scrubbed tail is cut back by.
_TAIL_DROP_MIN = 512


class _Capped:
    """Keeps the first `cap` bytes of a stream and counts the rest; the
    stream is drained in full so the script never blocks on a full pipe."""

    def __init__(self, cap: int):
        self.cap = cap
        self.buf = bytearray()
        self.total = 0

    # Review H5: a little past the cap is kept so redaction runs on whole
    # values BEFORE the cut — a key the cut would split is still matched.
    LOOKAHEAD = 4096

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = self.cap + self.LOOKAHEAD - len(self.buf)
        if room > 0:
            self.buf += chunk[:room]

    @property
    def cut(self) -> bool:
        return self.total > self.cap

    def text(self, scrub=None) -> str:
        s = bytes(self.buf).decode("utf-8", errors="replace")
        if scrub is not None:
            s = scrub(s)  # redact first, then cut
            # Review S2: a value the buffer's own end split is not matched,
            # and the redactions before it shorten the text, so its head
            # could slide under the cap. When the stream overran the buffer,
            # drop the scrubbed tail by the longest rendition of any value.
            # Review R2: a token known only by its shape is not in `longest`,
            # so the tail is also cut back to the last newline, or by at
            # least `_TAIL_DROP_MIN` characters — whichever removes more. (A
            # text with no newline is cut by the fixed amount, not emptied.)
            # Review N1: the newline cut-back is bounded by the look-ahead, so
            # one long last line cannot take the head of a healthy output.
            if self.total > len(self.buf):
                nl = s.rfind("\n")
                to_newline = len(s) - (nl + 1) if nl >= 0 else 0
                drop = max(int(getattr(scrub, "longest", 0) or 0),
                           min(max(_TAIL_DROP_MIN, to_newline), self.LOOKAHEAD))
                s = s[:max(0, len(s) - drop)]
        if self.cut:
            s = s.encode("utf-8")[:self.cap].decode("utf-8", errors="ignore")
            # Review R3: the mark names the output bytes actually returned,
            # which the tail drop above can make fewer than the cap.
            kept = len(s.encode("utf-8"))
            s = (s if s.endswith("\n") or not s else s + "\n") + CUT_MARK.format(n=kept)
        return s


@dataclass(frozen=True)
class RunOutput:
    exit_code: Optional[int]
    stdout: str
    stderr: str
    stdout_cut: bool
    stderr_cut: bool
    timed_out: bool
    # The stream was still open when the read stopped (review H3): a child
    # the script left behind holds it; the runner kills the run's processes.
    held_open: bool = False
    # A cancel reached the worker before it created the exec (review S5):
    # nothing was run.
    not_started: bool = False
    # The exec was created, then its stream broke (#5252 review, smaller
    # item 1): the script may have run and acted; the runner kills it.
    lost: bool = False


class _ExecLost(Exception):
    """The exec was created and Docker's stream then failed."""


# Review H3: the stream is read on its own daemon thread; the runner thread
# waits on it with a deadline, and once the exec has ended it waits only
# `_DRAIN_S` more for buffered output. So a child that keeps the pipe open
# after the script exits can never pin a runner thread.
_READ_POLL_S = 0.5
_DRAIN_S = 1.0
# Review R1: at most this many chunks wait between the reader and the runner.
_READ_QUEUE_MAX = 64
_READ_SLACK_S = 2
_EOF = object()


_SECRET_NAME_RE = re.compile(
    r"(^|_)(API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|PAT|CREDENTIALS?|AUTH)(_|$)", re.I)
_MIN_SECRET_LEN = 8
_ENV_FILE = "/home/developer/.env"
# Review S4: the env read is bounded — at most 1 MB of the file, and at most
# this many values (the file is writable by the agent's uid).
ENV_READ_BYTES = 1024 * 1024
MAX_ENV_VALUES = 512


def _agent_secret_values(api, container) -> list:
    """The agent's own credential values (review H5), as the agent server's
    sanitizer holds them for a model run: every value in the agent's `.env`
    (the credential file) and each container env value under a
    credential-shaped name, at least 8 characters. Best effort: an unreadable
    source adds nothing (the shape pass still runs)."""
    values = set()
    try:
        for item in (container.attrs.get("Config") or {}).get("Env") or []:
            name, _, value = str(item).partition("=")
            if len(value) >= _MIN_SECRET_LEN and _SECRET_NAME_RE.search(name):
                values.add(value)
    except Exception:  # noqa: BLE001
        pass
    try:
        eid = api.exec_create(container.id, ["head", "-c", str(ENV_READ_BYTES), "--", _ENV_FILE],
                              stdout=True, stderr=False,
                              stdin=False, tty=False, user="developer")["Id"]
        raw = api.exec_start(eid, stream=False, demux=False) or b""
        if isinstance(raw, tuple):
            raw = raw[0] or b""
        raw = raw[:ENV_READ_BYTES]
        for line in raw.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            value = line.partition("=")[2].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if len(value) >= _MIN_SECRET_LEN:
                values.add(value)
                if len(values) >= MAX_ENV_VALUES:
                    break
    except Exception:  # noqa: BLE001
        pass
    return sorted(values)


def _rendition_len(value: str) -> int:
    import base64
    return max(len(value), len(json.dumps(value)) - 2,
               len(base64.b64encode(value.encode("utf-8"))))


def _scrubber(values: list):
    """By value (raw, JSON-escaped, base64 renditions; plus values staged
    platform-wide), then by shape."""
    from services.runtime_secret_scrub import get_staged_values, scrub_text
    from utils.credential_sanitizer import sanitize_text
    try:
        staged = list(get_staged_values())
    except Exception:  # noqa: BLE001
        staged = []
    every = list(values) + staged

    def scrub(text: str) -> str:
        return sanitize_text(scrub_text(every, text)) if text else text
    # The longest text a value can occupy in the output, over the renditions
    # `scrub_text` matches (raw, JSON-escaped, base64): `_Capped` drops this
    # much of a buffer-split tail (review S2).
    scrub.longest = max((_rendition_len(str(v)) for v in every if v), default=0)
    return scrub


def _exec_ended(api, exec_id) -> bool:
    try:
        return api.exec_inspect(exec_id).get("Running") is False
    except Exception:  # noqa: BLE001 — unknown reads as still running
        return False


def _secret_values_for(container_name: str, client=None) -> list:
    """`_agent_secret_values` for a container by name; never raises (an
    unreachable container adds nothing — the exec then fails on its own).
    #4406: the run passes the one client it also execs with, so a reconnect
    between the two cannot run the script unredacted."""
    try:
        if client is None:
            client = docker_service.get_docker_client()
        if client is None:
            return []
        return _agent_secret_values(client.api, client.containers.get(container_name))
    except Exception:  # noqa: BLE001
        return []


def _exec_blocking(container_name: str, argv: list, env: dict, cap: int,
                   secret_values=(), cancel_event: Optional[threading.Event] = None,
                   client=None) -> RunOutput:
    """Run on `_run_pool`: one exec, its streams read demuxed and capped."""
    if client is None:
        client = docker_service.get_docker_client()
    if client is None:
        raise RuntimeError("Docker client not available")
    container = client.containers.get(container_name)
    api = client.api
    scrub = _scrubber(list(secret_values))
    # Review S5: the last look at the cancel, immediately before the exec.
    if cancel_event is not None and cancel_event.is_set():
        return RunOutput(None, "", "", False, False, False, not_started=True)
    started = time.monotonic()
    exec_id = api.exec_create(container.id, argv, stdout=True, stderr=True, stdin=False,
                              tty=False, user="developer", environment=env,
                              workdir="/home/developer")["Id"]
    out, err = _Capped(STDOUT_CAP), _Capped(STDERR_CAP)
    try:
        stream = api.exec_start(exec_id, stream=True, demux=True)
    except Exception as e:  # noqa: BLE001 — created: it may be running
        raise _ExecLost(type(e).__name__) from e
    # Review R1: the reader never outlives the runner. The queue is bounded,
    # every put is timed and checks `stop`, and once the runner leaves the
    # read loop (for any reason) the pump discards output and returns at its
    # next item; the runner also closes the stream where it can.
    chunks: queue.Queue = queue.Queue(maxsize=_READ_QUEUE_MAX)
    stop = threading.Event()

    def put(item) -> bool:
        while not stop.is_set():
            try:
                chunks.put(item, timeout=_READ_POLL_S)
                return True
            except queue.Full:
                continue
        return False

    def pump():
        try:
            for item in stream:
                if stop.is_set() or not put(item):
                    return
        except Exception as e:  # noqa: BLE001 — surfaced on the runner thread
            put(e)
        finally:
            put(_EOF)
    threading.Thread(target=pump, daemon=True, name="script-read").start()
    try:
        return _read_loop(api, exec_id, chunks, out, err, scrub, started, cap)
    except Exception as e:  # noqa: BLE001 — the stream broke mid-run
        raise _ExecLost(type(e).__name__) from e
    finally:
        stop.set()
        _close_stream(stream)


def _close_stream(stream) -> None:
    """Close the exec's stream where it can be closed from this thread; a
    generator another thread is running refuses (`ValueError`), and the stop
    flag ends that reader at its next item. Never raises."""
    for target in (stream, getattr(stream, "_response", None)):
        close = getattr(target, "close", None)
        if close is None:
            continue
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


def _read_loop(api, exec_id, chunks, out, err, scrub, started, cap) -> RunOutput:

    deadline = started + cap + KILL_GRACE_S + _READ_SLACK_S
    ended_at = None
    held_open = False
    last_look = 0.0
    while True:
        try:
            item = chunks.get(timeout=_READ_POLL_S)
        except queue.Empty:
            item = None
        # Review S1: the clock and the "exec ended" test run on EVERY pass,
        # not only when the queue runs empty — a left-behind child that
        # writes more often than the poll would otherwise hold this thread.
        now = time.monotonic()
        if now >= deadline:
            held_open = True
            break
        if ended_at is None and now - last_look >= _READ_POLL_S:
            last_look = now
            if _exec_ended(api, exec_id):
                ended_at = now
        if ended_at is not None and now - ended_at >= _DRAIN_S:
            held_open = True
            break
        if item is None:
            continue
        if item is _EOF:
            break
        if isinstance(item, Exception):
            raise item
        o, e = item
        if o:
            out.add(o)
        if e:
            err.add(e)
    # Held open: the exec may well still be running — one read, no wait.
    code = _settled_exit_code(api, exec_id, 0 if held_open else _EXIT_SETTLE_S)
    elapsed = time.monotonic() - started
    timed_out = (code in (_EXIT_TIMEOUT, _EXIT_KILLED) and elapsed >= cap) or (
        held_open and code is None)
    return RunOutput(code, out.text(scrub), err.text(scrub), out.cut, err.cut, timed_out,
                     held_open)


# A daemon can answer an inspect with `Running: true, ExitCode: null` for a
# moment after the exec's stream closed: the code is read again for a short,
# bounded while before it is taken as unknown (`None` — never a success).
_EXIT_SETTLE_S = 2.0
_EXIT_SETTLE_POLL_S = 0.05


def _settled_exit_code(api, exec_id, wait_s: float) -> Optional[int]:
    deadline = time.monotonic() + wait_s
    while True:
        info = api.exec_inspect(exec_id)
        if not info.get("Running") and info.get("ExitCode") is not None:
            return info.get("ExitCode")
        if time.monotonic() >= deadline:
            return None
        time.sleep(_EXIT_SETTLE_POLL_S)


def _exec_owned(container_name: str, argv: list, env: dict, cap: int,
                secret_values=(), cancel_event: Optional[threading.Event] = None,
                client=None) -> RunOutput:
    """`_exec_blocking` holding a `_run_workers` permit the caller took;
    the permit is returned when this thread ends."""
    try:
        return _exec_blocking(container_name, argv, env, cap, secret_values, cancel_event, client)
    finally:
        _give_permit(container_name)


async def _record_commit(container: str, call: ScriptCall) -> dict:
    """`commit` and `dirty` of the agent's repo for the playbook folder, or
    `commit: None, commit_reason` — best effort, never a refusal."""
    # The whole playbook folder (SKILL.md included), not the script's own dir.
    folder = f"{SKILLS_ROOT}/{call.name}"
    result = await docker_service.execute_command_in_container(
        container, ["git", "-C", "/home/developer", "rev-parse", "HEAD"],
        timeout=EXEC_TIMEOUT_S, user="developer")
    commit = (result.get("output") or "").strip()
    if result.get("exit_code") != 0 or not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        return {"commit": None, "commit_reason": "no_repo"}
    status = await docker_service.execute_command_in_container(
        # trinity-enterprise#1770: a status can write the index; the
        # platform's own git runs no hook.
        container, ["git", "-c", "core.hooksPath=/dev/null", "-C", "/home/developer",
                    "status", "--porcelain", "--", folder],
        timeout=EXEC_TIMEOUT_S, user="developer")
    dirty = None if status.get("exit_code") != 0 else bool((status.get("output") or "").strip())
    return {"commit": commit, "dirty": dirty}


def _terminal_text(o: RunOutput, cap: int) -> tuple:
    """`(status, response, error, error_code)` for a finished exec."""
    from services.execution_envelope import TaskExecutionErrorCode
    from models import TaskExecutionStatus
    if o.exit_code == 0 and not o.timed_out:
        return TaskExecutionStatus.SUCCESS, o.stdout, None, None
    # A FAILED terminal persists `error` only (apply_result's failure branch),
    # so a failed run's output rides in it: stderr, then stdout.
    if o.lost:
        head = ("the connection to the script was lost while it ran; its processes were "
                "stopped, and it may have acted before that")
        code = TaskExecutionErrorCode.AGENT_ERROR
    elif o.timed_out:
        head = f"script timed out after {cap}s"
        code = TaskExecutionErrorCode.TIMEOUT
    elif o.exit_code is None:
        head = "script ended with no exit code"
        code = TaskExecutionErrorCode.AGENT_ERROR
    else:
        head = f"script exited {o.exit_code}"
        code = TaskExecutionErrorCode.AGENT_ERROR
    parts = [head]
    if o.stderr:
        parts.append("stderr:\n" + o.stderr)
    if o.stdout:
        parts.append("stdout:\n" + o.stdout)
    return TaskExecutionStatus.FAILED, None, "\n\n".join(parts), code


def _result_format(stdout: str, cut: bool) -> str:
    if cut or not stdout.strip():
        return "text"
    try:
        json.loads(stdout)
    except ValueError:
        return "text"
    return "json"


async def run(agent_name: str, call: ScriptCall, *, execution_id: str,
              timeout_seconds: Optional[int] = None, triggered_by: Optional[str] = None,
              activity_id: Optional[str] = None, max_parallel: int = 1,
              schedule_env: Optional[dict] = None, message_preview: str = "",
              slot_held: bool = False):
    """Run a resolved, controlled script call to its terminal.

    ``slot_held=True``: the caller already holds this execution's slot (the
    ``/chat`` admission, ``execute_task(slot_already_held=True)``) and its own
    ``finally`` releases it; the runner then neither acquires nor releases —
    re-acquiring a held id at the cap is refused by the slot service.

    Takes a parallel slot BEFORE the exec (`overflow_policy="reject"`, no
    overflow payload — a script call is never queued for a pull worker) and
    releases it exactly once, in this function's `finally`. The terminal goes
    through `TaskExecutionService.apply_result(..., release_slot=False)` only:
    the status CAS, the activity close and the redaction are its own. While
    the exec runs the execution is registered in-flight, so the watchdog sees
    a live dispatcher; once it ends, the in-container bound guarantees the
    script ended too, and no row outlives it.
    """
    from models import TaskExecutionStatus
    from services.agent_call_limiter import track_inflight_dispatch
    from services.capacity_manager import get_capacity_manager
    from services.execution_envelope import TerminalEnvelope
    from utils.credential_sanitizer import sanitize_text

    if not execution_id or not _EID_RE.match(execution_id):
        raise ValueError("a script run needs its execution row")
    cap = effective_cap(timeout_seconds)
    container = f"agent-{agent_name}"
    capacity = get_capacity_manager()
    nonce = secrets.token_hex(16)
    argv = run_argv(call, cap, nonce)
    env = run_env(call, execution_id=execution_id, triggered_by=triggered_by,
                  schedule_env=schedule_env)

    # Slot first: nothing is exec'd without one.
    try:
        if not slot_held:
            await capacity.acquire(agent_name=agent_name, execution_id=execution_id,
                                   max_concurrent=max_parallel, message_preview=message_preview,
                                   timeout_seconds=cap + KILL_GRACE_S, overflow_policy="reject",
                                   overflow_payload=None)
    except Exception as e:  # noqa: BLE001 — CapacityFull / CircuitOpen / budget
        return await fail_refused(agent_name, call.name, ScriptPlaybookRefusal(
            "script_capacity", type(e).__name__), execution_id=execution_id,
            activity_id=activity_id, capacity_refusal=True)
    permit = False
    try:
        # A free runner worker, before the start row (review H2).
        # Only the settings read that builds the pool leaves the loop; the
        # take itself is a plain call with no await before `permit = True`,
        # so a cancelled request cannot take a permit it never returns (V1).
        await asyncio.to_thread(_ensure_pool)
        refused = _take_permit(container)
        if refused:
            return await fail_refused(agent_name, call.name, ScriptPlaybookRefusal(
                "script_capacity", refused), execution_id=execution_id,
                activity_id=activity_id, capacity_refusal=True)
        permit = True
        _cancel_event(execution_id)  # registered before the last look (review S5)
        record = {"playbook": call.name, "script": call.script, "sha256": call.sha256 or None}
        try:
            record.update(await _record_commit(container, call))
            # Never over a record a cancel already claimed (review H1).
            if not await asyncio.to_thread(
                    db.set_execution_script_run, execution_id, record, unclaimed_only=True):
                return await asyncio.to_thread(_standing_result, execution_id, None)
            await asyncio.to_thread(db.mark_execution_dispatched, execution_id)
            # H8: no exec without its start row (raises script_audit_unavailable).
            await audit_started(agent_name, call, execution_id=execution_id, record=record)
            # Review S5: the secret values are read BEFORE the last look at
            # the cancel, so a cancel during that read is seen below.
            # #4406: one client read per run. The secret lookup and the exec
            # both use it, so a reconnect between them cannot hand the exec a
            # client the lookup never asked (an unredacted run).
            client = docker_service.get_docker_client()
            if client is None:
                raise RuntimeError("Docker client not available")
            secret_values = await asyncio.to_thread(_secret_values_for, container, client)
            # Review H1: a cancel that landed during the awaits above stops
            # the run here — no exec. In this worker the flag says so; from
            # another worker the claimed record does.
            if await asyncio.to_thread(_cancel_landed, execution_id):
                envelope = TerminalEnvelope(
                    execution_id=execution_id, status=TaskExecutionStatus.CANCELLED,
                    error="Execution cancelled by user", metadata={})
                result, _won = await _settle(agent_name, envelope, dict(record, cancelled=True),
                                             activity_id=activity_id, call=call,
                                             reason="cancelled_before_exec")
                return result
        except ScriptPlaybookRefusal as refusal:
            return await fail_refused(agent_name, call.name, refusal, execution_id=execution_id,
                                      activity_id=activity_id)
        except Exception as e:  # noqa: BLE001 — the run never started
            logger.warning("[script-playbook] %s: run setup failed: %s", container, e)
            return await fail_refused(agent_name, call.name, ScriptPlaybookRefusal(
                "script_run_unavailable", type(e).__name__), execution_id=execution_id,
                activity_id=activity_id)
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with track_inflight_dispatch(execution_id, agent_name,
                                           http_timeout=cap + KILL_GRACE_S + _OUTER_SLACK_S) as entry:
            # Running, never parked: an entry reads `parked` until a grant
            # flips it, and the terminate route's parked arm would then write
            # CANCELLED without ending the script. `calling` sends a terminate
            # on to the script arm, which kills before it settles.
            if entry is not None:
                entry.phase = "calling"
            try:
                future = loop.run_in_executor(_ensure_pool(), _exec_owned, container, argv, env, cap,
                                              secret_values, _cancel_event(execution_id), client)
                permit = False  # the worker thread returns it
                output = await asyncio.wait_for(
                    future,
                    timeout=cap + KILL_GRACE_S + _OUTER_SLACK_S)
            except asyncio.TimeoutError:
                # The in-container bound failed and the runner thread is
                # still reading: KILL the run's processes (review S1).
                # No exit code was read: null, never a made-up 124 (review S6c).
                output = RunOutput(None, "", "", False, False, True, held_open=True)
            except _ExecLost as e:
                # Started, then the stream broke: KILL it (held_open) and
                # never say "could not be started" of a run that may have acted.
                logger.warning("[script-playbook] %s: exec stream lost: %s", container, e)
                output = RunOutput(None, "", "", False, False, False, held_open=True, lost=True)
            except Exception as e:  # noqa: BLE001 — exec could not run
                logger.warning("[script-playbook] %s: exec failed: %s", container, e)
                output = RunOutput(None, "", f"the script could not be started: {type(e).__name__}",
                                   False, False, False)
        if output.held_open:
            await _signal(container, _KILL_SCRIPT, execution_id)
        if output.not_started:
            envelope = TerminalEnvelope(
                execution_id=execution_id, status=TaskExecutionStatus.CANCELLED,
                error="Execution cancelled by user", metadata={})
            result, _won = await _settle(agent_name, envelope, dict(record, cancelled=True),
                                         activity_id=activity_id, call=call,
                                         reason="cancelled_before_exec")
            return result
        if output.exit_code == _EXIT_CHANGED and nonce in (output.stderr or ""):
            # The file is not the one resolved: nothing was run. Review S6a:
            # the run has a coherent trail — started, refused AND finished —
            # and the record keeps the start's sha256 and commit.
            record.update({"exit_code": _EXIT_CHANGED, "timed_out": False, "truncated": False})
            return await fail_refused(agent_name, call.name, ScriptPlaybookRefusal(
                "script_changed", call.script), execution_id=execution_id,
                activity_id=activity_id, record=record, call=call)
        status, response, error, error_code = _terminal_text(output, cap)
        if execution_id in _cancelled:
            status, response, error, error_code = (
                TaskExecutionStatus.CANCELLED, None, "Execution cancelled by user", None)
        # Redact before anything leaves this function; apply_result redacts
        # again on its own path (sanitize_response / staged-secret scrub).
        response = sanitize_text(response) if response else response
        error = sanitize_text(error) if error else error
        record.update({
            "exit_code": output.exit_code,
            "timed_out": output.timed_out,
            "truncated": bool(output.stdout_cut or output.stderr_cut),
            "result_format": _result_format(output.stdout, output.stdout_cut),
        })
        envelope = TerminalEnvelope(
            execution_id=execution_id, status=status, response=response, error=error,
            error_code=error_code, metadata={},
            execution_time_ms=int((loop.time() - started) * 1000))
        result, _won = await _settle(agent_name, envelope, record, activity_id=activity_id,
                                     call=call)
        return result
    finally:
        if permit:
            _give_permit(container)
        _cancelled.discard(execution_id)
        with _cancel_events_lock:
            _cancel_events.pop(execution_id, None)
        # The one release of the slot this function acquired (H7).
        if not slot_held:
            await capacity.release(agent_name, execution_id)


def _cancel_landed(execution_id: str) -> bool:
    """A cancel reached this run before its exec: the flag in this worker,
    or a record another writer already claimed a terminal on."""
    if execution_id in _cancelled:
        return True
    try:
        record = db.get_execution_script_run(execution_id) or {}
    except Exception:  # noqa: BLE001 — unreadable: the claim at settle decides
        return False
    return bool(record.get("terminal"))


def _status_value(status) -> str:
    return str(getattr(status, "value", status))


async def _claim(eid: str, record: dict, status) -> Optional[dict]:
    """The one-terminal claim alone: the record with its ``terminal``, written
    only while the row is non-terminal and unclaimed. Returns the claimed
    record, or None when another writer holds the terminal (or the claim
    could not be written — an unwritable claim settles nothing)."""
    claimed = dict(record, terminal=_status_value(status))
    try:
        won = bool(await asyncio.to_thread(
            db.set_execution_script_run, eid, claimed, claim_terminal=True))
    except Exception as e:  # noqa: BLE001
        logger.warning("[script-playbook] terminal claim for %s failed: %s", eid, e)
        won = False
    return claimed if won else None


async def _settle(agent_name: str, envelope, record: dict, *, activity_id: Optional[str],
                  call: Optional["ScriptCall"] = None, reason: Optional[str] = None,
                  claimed: Optional[dict] = None):
    """The one way a script run's terminal is written (ruling 2026-12-08:
    exactly one terminal status stands for a run).

    First the claim — the record with its ``terminal``, written only while
    the row is non-terminal and unclaimed (`set_execution_script_run(...,
    claim_terminal=True)`, one atomic UPDATE). The claim's winner writes the
    terminal through `apply_result` (the existing result writer: CAS,
    redaction, activity close). A loser — a cancel after a natural exit, or
    the exit after a cancel — writes nothing and returns the row as it
    stands. Returns ``(result, won)``.

    With ``call`` the winner also writes the run's one ``script_run_finished``
    row (review H4/M3): it names the status that stood after the write (the
    row re-read), and it is written even when `apply_result` raises.

    ``claimed``: the record `_claim` already won for this envelope (a stop
    claims before it signals, so no exit the signal causes can claim first);
    the claim is then not made again."""
    from services.execution_envelope import TaskExecutionResult
    from services.task_execution_service import get_task_execution_service

    eid = envelope.execution_id
    if claimed is None:
        claimed = await _claim(eid, record, envelope.status)
        if claimed is None:
            return await asyncio.to_thread(_standing_result, eid, envelope), False
    record.update(claimed)
    try:
        result = await get_task_execution_service().apply_result(
            agent_name, envelope, activity_id=activity_id, release_slot=False)
        if isinstance(result, TaskExecutionResult):
            result.script_run = True  # `failure_words` reads it
    except Exception as e:
        logger.error("[script-playbook] terminal write for %s raised: %s", eid, e)
        if call is not None:
            written = await audit_finished(
                agent_name, call, execution_id=eid, record=record,
                status=await asyncio.to_thread(_stood_status, eid, envelope.status),
                reason="terminal_write_failed")
            # Review R4: the record says its finish row is written, so
            # restart recovery (which wins the status write on this row
            # later) does not write a second one. Best effort. Review N2:
            # only when the row was written — else recovery writes it.
            if written:
                record["finished"] = "terminal_write_failed"
                try:
                    await asyncio.to_thread(db.set_execution_script_run, eid, record)
                except Exception as e2:  # noqa: BLE001
                    logger.warning("[script-playbook] finish mark for %s failed: %s", eid, e2)
        raise
    if call is not None:
        await audit_finished(agent_name, call, execution_id=eid, record=record,
                             status=await asyncio.to_thread(_stood_status, eid, envelope.status),
                             reason=reason)
    return result, True


def _stood_status(eid: str, fallback) -> str:
    """The status the row holds now, or this writer's when it cannot be read."""
    try:
        row = db.get_execution(eid)
        status = getattr(row, "status", None) if row is not None else None
    except Exception:  # noqa: BLE001
        status = None
    return _status_value(status if status else fallback)


async def audit_external_terminal(agent_name: str, execution_id: str, *, status,
                                  reason: str, record=None, after_restart: bool = False) -> None:
    """The finish row for a terminal written outside the runner — backend
    restart recovery, the watchdog (review H4). Only for a script row, and
    only when the runner did not claim the terminal itself (it then writes
    its own row). ``after_restart``: no runner can be alive, so a claim left
    by a backend that died before its terminal write does not suppress the
    row (review S6b); the watchdog keeps the test. Never raises."""
    try:
        # The caller passes the enum member: reading ``.value`` here, inside
        # the guard, keeps a non-script run's recovery path from ever failing
        # on this call's own argument.
        status = str(getattr(status, "value", status))
        if isinstance(record, str):
            record = json.loads(record)
        if record is None:
            record = await asyncio.to_thread(db.get_execution_script_run, execution_id)
        if not isinstance(record, dict) or not record:
            return
        if record.get("terminal") and not after_restart:
            return
        # Review R4: the runner already wrote this run's finish row.
        if record.get("finished"):
            return
        await audit_finished(agent_name, ScriptCall(
            name=str(record.get("playbook") or ""), script=str(record.get("script") or ""),
            path="", argv=()), execution_id=execution_id, record=record, status=status,
            reason=reason)
    except Exception as e:  # noqa: BLE001
        logger.error("[script-playbook] finish audit for %s (%s) failed: %s",
                     execution_id, reason, e)


def _standing_result(eid: str, envelope):
    """The result of a run whose terminal another writer settled: the row as
    it stands, never this writer's outcome."""
    from services.task_execution_service import TaskExecutionResult
    try:
        row = db.get_execution(eid)
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        if envelope is None:
            from models import TaskExecutionStatus
            return TaskExecutionResult(execution_id=eid, status=TaskExecutionStatus.CANCELLED,
                                       response="", error="Execution cancelled by user",
                                       script_run=True)
        return TaskExecutionResult(execution_id=eid, status=envelope.status, response="",
                                   error=envelope.error, error_code=envelope.error_code,
                                   script_run=True)
    status = _status_value(row.status)
    if status not in ("success", "failed", "cancelled", "skipped"):
        # Claimed, not yet written: a stop claims before it signals and
        # writes after the kill grace, and the run it ended lands here in
        # between. Its caller is answered with the claimed terminal.
        try:
            record = db.get_execution_script_run(eid) or {}
        except Exception:  # noqa: BLE001
            record = {}
        if record.get("terminal") == "cancelled":
            from models import TaskExecutionStatus
            return TaskExecutionResult(execution_id=eid, status=TaskExecutionStatus.CANCELLED,
                                       response="", error="Execution cancelled by user",
                                       script_run=True)
    return TaskExecutionResult(execution_id=eid, status=row.status,
                               response=getattr(row, "response", None) or "",
                               error=getattr(row, "error", None), script_run=True)


async def fail_refused(agent_name: str, playbook: str, refusal: "ScriptPlaybookRefusal", *,
                       execution_id: Optional[str], activity_id: Optional[str] = None,
                       capacity_refusal: bool = False, record: Optional[dict] = None,
                       call: Optional["ScriptCall"] = None):
    """Write a named refusal as the row's FAILED terminal, through
    `apply_result` (no other terminal writer), and audit it. Nothing was run.
    The reason is the first word of `error` and is kept on `script_run`."""
    from models import TaskExecutionStatus
    from services.execution_envelope import TaskExecutionErrorCode, TerminalEnvelope
    from services.task_execution_service import get_task_execution_service

    code = (TaskExecutionErrorCode.CAPACITY if capacity_refusal
            else TaskExecutionErrorCode.TURN_REFUSED)
    envelope = TerminalEnvelope(execution_id=execution_id, status=TaskExecutionStatus.FAILED,
                                error=str(refusal), error_code=code, metadata={})
    if not execution_id:
        result = await get_task_execution_service().apply_result(
            agent_name, envelope, activity_id=activity_id, release_slot=False)
    else:
        # With `call` (a run that had started): the finish row too, and the
        # start record's fields kept (review S6a).
        result, won = await _settle(agent_name, envelope,
                                    dict(record or {}, playbook=playbook, refused=refusal.reason),
                                    activity_id=activity_id, call=call,
                                    reason=refusal.reason if call is not None else None)
        if not won:
            return result
    await audit_refused(agent_name, playbook, refusal, execution_id=execution_id)
    return result


async def _signal(container: str, script: str, execution_id: str) -> int:
    """Signal every process of this run (a constant sweep script); never raises."""
    try:
        result = await _exec(container, script, execution_id)
        return int((result.get("output") or "0").strip().splitlines()[-1] or 0)
    except Exception:  # noqa: BLE001
        return 0


async def cancel(agent_name: str, execution_id: str, *, grace: bool = True) -> int:
    """End a running script run's processes in the container. Called by
    `terminate`, which has already claimed the CANCELLED terminal, so the
    run's own coroutine — here or in another worker — loses the claim. The
    flag in this worker also stops a run before its exec. Returns the number
    of processes signalled; never raises."""
    if not isinstance(execution_id, str) or not _EID_RE.match(execution_id):
        return 0
    _cancelled.add(execution_id)
    with _cancel_events_lock:
        ev = _cancel_events.get(execution_id)  # only a run in this worker registers one
    if ev is not None:
        ev.set()
    container = f"agent-{agent_name}"
    n = await _signal(container, _CANCEL_SCRIPT, execution_id)
    # F2: a script that traps TERM gets KILL after the grace. Review S5: the
    # KILL sweep runs even when the first found nothing — an exec created in
    # the meantime is ended too.
    if grace:
        await asyncio.sleep(KILL_GRACE_S)
    await _signal(container, _KILL_SCRIPT, execution_id)
    return n


async def terminate(agent_name: str, execution_id: str) -> bool:
    """The terminate route's arm for a row with `script_run` set: claim the
    run's one terminal as CANCELLED, then end its processes (`cancel`), then
    write the terminal through the existing result writer. The run's own
    coroutine — in this worker or another — loses the claim and writes
    nothing; a natural exit that claimed first makes this a no-op. Returns
    whether this cancel's CANCELLED is the terminal that stands."""
    from models import TaskExecutionStatus
    from services.execution_envelope import TerminalEnvelope

    if not isinstance(execution_id, str) or not _EID_RE.match(execution_id):
        return False
    try:
        record = dict(await asyncio.to_thread(db.get_execution_script_run, execution_id) or {})
    except Exception:  # noqa: BLE001
        record = {}
    record["cancelled"] = True
    # Review item 2 (trinity#5252): the claim comes BEFORE the signals. The
    # TERM ends the script, and the run's own coroutine then settles at once;
    # claimed after the kill grace, the stop always lost to that exit — the
    # route answered `already_finished`, and a run in another worker (no
    # local flag) stood as `failed`, `script exited 143`.
    claimed = await _claim(execution_id, record, TaskExecutionStatus.CANCELLED)
    if claimed is None:
        # Already ended (review R4: no TERM grace to wait). The KILL sweep
        # still runs for anything a finished run left behind.
        await cancel(agent_name, execution_id, grace=False)
        return False
    await cancel(agent_name, execution_id)
    envelope = TerminalEnvelope(execution_id=execution_id, status=TaskExecutionStatus.CANCELLED,
                                error="Execution cancelled by user", metadata={})
    _result, won = await _settle(agent_name, envelope, record, activity_id=None, call=ScriptCall(
        name=str(record.get("playbook") or ""), script=str(record.get("script") or ""),
        path="", argv=()), claimed=claimed)
    return won


def schedule_env_from(schedule_context: Optional[dict]) -> Optional[dict]:
    """The `TRINITY_SCHEDULE_*` names a schedule-fired run exports, from the
    `schedule_context` `execute_task` carries (only the name rides it)."""
    if not isinstance(schedule_context, dict) or not schedule_context.get("name"):
        return None
    return {"TRINITY_SCHEDULE_NAME": str(schedule_context["name"])}


async def pilot_door_form(agent_name: str, message, *, triggered_by: Optional[str],
                          expected_form: Optional[str] = None) -> Optional[str]:
    """The form a pull pilot's admission must freeze for this call, or None.

    trinity#5252 review, item 3. On a pull pilot an admission door that
    pre-acquires capacity (`/task`, an approved gated run) queues the row for
    the agent's worker, so `execute_task`'s script step never runs and the
    worker hands the call to the model — with any frozen ``expected_form``
    unchecked. Such a door asks here first. Non-None means `dispatch` must
    answer the call (run it, or refuse it by name): the door takes a push slot
    as the runner itself does (``reject``, no queue) and passes the returned
    value on as ``expected_form``, so a file that changes between this read
    and the run is refused rather than sent to a model.

    None: not a pilot's dispatch (no read, no exec — a push agent pays
    nothing), or a call for the model, which the worker runs as before. The
    decision mirrors `dispatch`'s own, branch for branch."""
    from services.pull_pilot import pull_owns_dispatch
    if not pull_owns_dispatch(agent_name, triggered_by):
        return None
    if expected_form is not None and expected_form != "model":
        return expected_form   # "script" — or an invalid value `dispatch` refuses
    parsed = parse_call(message) if isinstance(message, str) else None
    if parsed is None:
        return None
    _UNREAD.set(None)
    try:
        call = await resolve(agent_name, message)
    except ScriptPlaybookRefusal:
        return expected_form or "script"   # `dispatch` names the refusal
    if call is not None:
        return expected_form or "script"   # frozen "model": `dispatch` refuses the mismatch
    if expected_form == "model" and _UNREAD.get() == "stopped":
        return expected_form               # `dispatch` refuses: the form cannot be read
    return None


async def dispatch(agent_name: str, message, *, execution_id: Optional[str],
                   current_user=None, start_activity=None, expected_form: Optional[str] = None,
                   **run_kwargs):
    """The seams' one call (#1512, checkpoint F): None when ``message`` is not
    a script call — the caller continues on its model path, untouched — else
    the run's terminal result. A resolver refusal ends the row through
    `fail_refused`; a resolved call goes to `execute()` (controls, then run).
    A message that does not start with ``/name`` costs no exec.

    ``start_activity``: an awaitable factory the seam passes so the dispatch
    activity opens only for a resolved script call (its id is closed by the
    terminal writer); without it ``run_kwargs["activity_id"]`` is used.
    ``max_parallel`` may likewise be a zero-argument callable, read (off the
    loop) only once the call resolved: a message that is not a script call
    reaches admission with no extra read and no thread hop.

    ``expected_form``: the form the caller built ``message`` for, ``"script"``
    or ``"model"``. None (every caller that does not say) is today's
    behaviour. When given and the call resolves to the other form, the row
    ends ``script_form_mismatch`` through `fail_refused` before the script or
    the model turn starts. When given and the form cannot be read (the
    container is stopped or gone; for ``"script"``, the playbook's SKILL.md is
    gone too), the row ends ``script_form_unreadable`` and nothing runs: that
    is "cannot tell", never the other form. Any other value is refused
    ``script_form_mismatch`` before anything is read or run."""
    def mismatch(name: str, refusal: Optional[ScriptPlaybookRefusal] = None):
        return fail_refused(agent_name, name, refusal or ScriptPlaybookRefusal(
            "script_form_mismatch", f"expected {expected_form}"), execution_id=execution_id,
            activity_id=run_kwargs.get("activity_id"))
    if expected_form not in (None, "script", "model"):
        return await fail_refused(agent_name, "", ScriptPlaybookRefusal(
            "script_form_mismatch", "expected_form must be script or model"), execution_id=execution_id,
            activity_id=run_kwargs.get("activity_id"))
    if not isinstance(message, str):
        return await mismatch("") if expected_form == "script" else None
    parsed = parse_call(message)
    if parsed is None:
        return await mismatch("") if expected_form == "script" else None
    _UNREAD.set(None)
    try:
        call = await resolve(agent_name, message)
    except ScriptPlaybookRefusal as refusal:
        return await fail_refused(agent_name, parsed[0], refusal, execution_id=execution_id,
                                  activity_id=run_kwargs.get("activity_id"))
    if call is None and expected_form is not None:
        unread = _UNREAD.get()
        if unread == "stopped" or (unread == "absent" and expected_form == "script"):
            return await mismatch(parsed[0], ScriptPlaybookRefusal(
                "script_form_unreadable", f"expected {expected_form}, the form could not be read"))
    if call is None:
        return await mismatch(parsed[0]) if expected_form == "script" else None
    if expected_form == "model":
        return await mismatch(call.name)
    if not execution_id:
        return await fail_refused(agent_name, call.name, ScriptPlaybookRefusal(
            "script_run_unavailable", "no execution row"), execution_id=None,
            activity_id=run_kwargs.get("activity_id"))
    if callable(run_kwargs.get("max_parallel")):
        run_kwargs["max_parallel"] = await asyncio.to_thread(run_kwargs["max_parallel"])
    if start_activity is not None:
        run_kwargs["activity_id"] = await start_activity()
    return await execute(agent_name, call, execution_id=execution_id,
                         current_user=current_user, **run_kwargs)


# ---------------------------------------------------------------------------
# Audit (H8). Three actions beside the execution record:
#   script_run_started  (EXECUTION)     — written BEFORE the exec; strict: a
#                                         run whose start row cannot be written
#                                         does not start (script_audit_unavailable).
#   script_run_finished (EXECUTION)     — after the terminal; best effort.
#   script_run_refused  (AUTHORIZATION) — every named refusal; best effort.
# Ids, names and outcomes only — never the caller's argument text.
# ---------------------------------------------------------------------------

# Every named refusal this module can raise (B resolver, C controls, D runner,
# E audit). A test holds this equal to the reasons the source names.
REFUSAL_REASONS = frozenset({
    "script_declaration_invalid", "script_outside_playbook", "script_not_found",
    "script_not_executable", "script_args_invalid", "script_resolve_failed",
    "skill_not_granted", "script_gate_unreadable", "script_gate_refused",
    "script_no_shell", "script_refused_read_only", "script_refused_tool_profile",
    "script_capacity", "script_run_unavailable", "script_audit_unavailable",
    "script_changed", "script_form_mismatch", "script_form_unreadable",
})

_AUDIT_SOURCE = "script_playbook"


async def _audit(event_type, action: str, agent_name: str, details: dict) -> Optional[str]:
    from services.platform_audit_service import platform_audit_service
    return await platform_audit_service.log(
        event_type=event_type, event_action=action, source=_AUDIT_SOURCE,
        actor_agent_name=agent_name, target_type="agent", target_id=agent_name,
        details=details)


def _requester(execution_id: str) -> Optional[dict]:
    """Who asked, as the execution row has it (review S6c): the start row
    keeps it, since retention can prune the execution row first. Ids only.
    A run an app started for a signed-in person names the sign-in beside an
    empty key; any other row keeps the four fields it had."""
    try:
        row = db.get_execution(execution_id)
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        return None
    key_id, grant = split_key_ref(getattr(row, "source_mcp_key_id", None))
    asked = {"triggered_by": getattr(row, "triggered_by", None),
             "user_id": getattr(row, "source_user_id", None),
             "agent_name": getattr(row, "source_agent_name", None),
             "mcp_key_id": key_id}
    return {**asked, "sign_in_grant": grant} if grant else asked


async def audit_started(agent_name: str, call: ScriptCall, *, execution_id: str, record: dict) -> None:
    """The start row. Raises `script_audit_unavailable` when it was not
    written, so the caller runs nothing."""
    from services.platform_audit_service import AuditEventType
    try:
        event_id = await _audit(AuditEventType.EXECUTION, "script_run_started", agent_name, {
            "execution_id": execution_id, "playbook": call.name, "script": call.script,
            "sha256": record.get("sha256"), "commit": record.get("commit"), "dirty": record.get("dirty"),
            "argc": max(0, len(call.argv) - 1),
            "requester": await asyncio.to_thread(_requester, execution_id)})
    except Exception as e:  # noqa: BLE001 — unwritten ⇒ no run
        logger.warning("[script-playbook] start audit for %s raised: %s", execution_id, e)
        event_id = None
    if not event_id:
        raise ScriptPlaybookRefusal("script_audit_unavailable", "the start audit row was not written")


async def audit_finished(agent_name: str, call: ScriptCall, *, execution_id: str, record: dict,
                         status: str, reason: Optional[str] = None) -> bool:
    """Writes the run's ``script_run_finished`` row. Never raises; answers
    whether the row was written (review N2)."""
    from services.platform_audit_service import AuditEventType
    try:
        details = {
            "execution_id": execution_id, "playbook": call.name, "status": status,
            **{k: record.get(k) for k in ("exit_code", "timed_out", "truncated", "result_format")}}
        if reason:
            details["reason"] = reason
        event_id = await _audit(AuditEventType.EXECUTION, "script_run_finished", agent_name, details)
    except Exception:  # noqa: BLE001
        event_id = None
    if not event_id:
        logger.error("[script-playbook] finish audit for %s was not written", execution_id)
        return False
    return True


async def audit_refused(agent_name: str, playbook: str, refusal: "ScriptPlaybookRefusal", *,
                        execution_id: Optional[str]) -> None:
    from services.platform_audit_service import AuditEventType
    try:
        event_id = await _audit(AuditEventType.AUTHORIZATION, "script_run_refused", agent_name, {
            "execution_id": execution_id, "playbook": playbook, "reason": refusal.reason,
            "detail": (refusal.detail or "")[:200]})
    except Exception:  # noqa: BLE001
        event_id = None
    if not event_id:
        logger.error("[script-playbook] refusal audit for %s (%s) was not written",
                     execution_id, refusal.reason)


async def execute(agent_name: str, call: ScriptCall, *, execution_id: str,
                  current_user=None, **run_kwargs):
    """Controls, then the run — the one entry a seam calls for a resolved
    call. A refusal from any control ends the row through `fail_refused`
    (terminal + `script_run_refused`); nothing is exec'd."""
    try:
        await check_controls(agent_name, call, execution_id=execution_id,
                             current_user=current_user)
    except ScriptPlaybookRefusal as refusal:
        return await fail_refused(agent_name, call.name, refusal, execution_id=execution_id,
                                  activity_id=run_kwargs.get("activity_id"))
    return await run(agent_name, call, execution_id=execution_id, **run_kwargs)
