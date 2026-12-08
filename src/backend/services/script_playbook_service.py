"""Script playbooks (#1512) — resolver.

A playbook whose SKILL.md frontmatter declares ``script: <file>`` is run as
that file, with no model in the loop. This module decides, for a message, whether
it is such a call (``resolve``). The controls, the runner, the audit trail and
the seams that call this arrive in later checkpoints; no SQL and no HTTP live
here (Invariant #1).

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
import logging
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Optional, Tuple

from services import docker_service
from services.skill_packaging import parse_frontmatter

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

# Read SKILL.md: exit 3 when it does not exist, else at most N bytes of it.
_READ_SCRIPT = (
    'if [ ! -e "$1" ]; then exit 3; fi; '
    'exec head -c "$2" -- "$1"'
)

# Containment: $1 = playbook folder, $2 = declared relative path.
# Prints "<folder realpath>\0<script realpath>" on success.
_CHECK_SCRIPT = (
    'd=$(realpath -e -- "$1") || exit 5; '
    'p=$(realpath -e -- "$1/$2" 2>/dev/null) || exit 3; '
    'case "$p" in "$d"/*) ;; *) exit 4 ;; esac; '
    '[ -f "$p" ] || exit 3; '
    '[ -x "$p" ] || exit 6; '
    "printf '%s\\0%s' \"$d\" \"$p\""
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


def _declared_script(skill_md: str) -> Optional[str]:
    """The validated ``script`` declaration of a SKILL.md, or None for none."""
    data, warning = parse_frontmatter(skill_md)
    if data is None:
        # Unparseable frontmatter: a script declaration we cannot read is a
        # refusal, never a model turn; anything else stays on the model path.
        if warning and _SCRIPT_LINE_RE.search(skill_md.split("\n---", 1)[0]):
            raise ScriptPlaybookRefusal("script_declaration_invalid", "frontmatter does not parse")
        return None
    if "script" not in data:
        return None
    return _validate_declaration(data["script"])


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


async def _contained_path(container: str, folder: str, decl: str) -> str:
    result = await _exec(container, _CHECK_SCRIPT, folder, decl)
    code = result.get("exit_code")
    if result.get("timed_out"):
        raise ScriptPlaybookRefusal("script_resolve_failed", "the script check timed out")
    if code == _EXIT_NO_FILE:
        raise ScriptPlaybookRefusal("script_not_found", decl)
    if code == _EXIT_OUTSIDE:
        raise ScriptPlaybookRefusal("script_outside_playbook", decl)
    if code == _EXIT_NOT_EXECUTABLE:
        raise ScriptPlaybookRefusal("script_not_executable", decl)
    if code != 0:
        raise ScriptPlaybookRefusal("script_resolve_failed", "the script check failed")
    parts = (result.get("output") or "").split("\x00")
    if len(parts) != 2:
        raise ScriptPlaybookRefusal("script_resolve_failed", "unexpected script check answer")
    real_folder, real_path = parts
    # Re-check the container's answer here: absolute, normalised, strictly
    # inside the folder, one line.
    for p in (real_folder, real_path):
        if not p.startswith("/") or posixpath.normpath(p) != p or "\n" in p:
            raise ScriptPlaybookRefusal("script_outside_playbook", decl)
    if not real_path.startswith(real_folder.rstrip("/") + "/"):
        raise ScriptPlaybookRefusal("script_outside_playbook", decl)
    return real_path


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
        return None
    container = f"agent-{agent_name}"
    folder = f"{SKILLS_ROOT}/{name}"
    skill_md = await _read_skill_md(container, folder)
    if skill_md is None:
        return None
    decl = _declared_script(skill_md)
    if decl is None:
        return None
    args = split_args(rest)
    path = await _contained_path(container, folder, decl)
    return ScriptCall(name=name, script=decl, path=path, argv=(path, *args))
