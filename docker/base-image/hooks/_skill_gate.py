"""The in-container skill-gate hook — the decision (trinity-enterprise#752).

Claude Code runs `skill-gate.py` (the bootstrap) as a PreToolUse hook on `Skill`,
`Agent` and `Task`, registered by the managed-settings drop-in
`/etc/claude-code/managed-settings.d/50-skill-gate.json` as

    /usr/bin/env -i /usr/local/bin/python3 -I -S /opt/trinity/hooks/skill-gate.py

and this module asks the platform whether the run may load the skill(s) the
call loads (`POST /api/skill-gate/check`, with the agent's own key):

* exit 0 — the platform said yes; the call loads no skill; or the platform gave
  no answer and this agent has no gates (no marker);
* exit 2 — the platform said no (its words go to the model); or it gave no
  answer and the root-owned marker says this agent has gates.

It never exits 1. For the CLI this was verified against, exit 1, a traceback, a
crash, a spawn failure and the CLI's own hook timeout all LET THE TOOL RUN — so
every path ends in 0 or 2, the whole decision runs under its own deadline in a
daemon thread, and the bootstrap imports this module inside a catch-all.

This is deliberately the OPPOSITE failure direction from `read-only-guard.py`,
which fails open on a corrupt config: a gated skill must not load because
something broke. Do not unify them.

Identity never comes from this process's environment — settings `env` from the
agent-writable repo reaches a hook's environment. The run is read from the
claude process's launch environment (`/proc/<parent>/environ`), the backend URL
and key from the container's (`/proc/1/environ`); the environment is cleared
before anything that could be steered by it is imported or called, and the
request follows no proxy and no redirect.

Not a boundary against an adversarial executor (passwordless sudo; acting on a
SKILL.md it read; a nested coding-agent CLI started past the Bash guardrail) —
the boundary is credential confinement. This stops the ordinary path: a request
that names a gated skill in prose, and the model loading it.

A nested `claude` is out of this hook's reach: it is checked as whatever
execution id it was started with, and in it a `/<skill>` prompt expands with no
tool call. So on an agent with gates, `gated_bash_deny` refuses `claude`, `codex`,
`gemini` and `opencode` from the Bash tool (`bash-guardrail.py`,
trinity-enterprise#1002).
That stops the ordinary spelling. A script file, an interpreter or a wrapper it
does not list can still start the CLI; whether that CLI signs in depends on how
the agent authenticates (CLI_FACTS_TO_REAUDIT).

Stdlib only; runs under `-I -S`.
"""
import json
import os
import re
import stat
import sys
import threading
import unicodedata
from collections import namedtuple
from typing import Dict, List, Optional, Tuple

# The Claude Code release the facts below were last checked on. A unit test
# fails when the image's pin moves; re-check every item, then move this.
# Read from the 2.1.281 binary; re-checked on 2.1.322 (#4528) by running each
# one in the image against a stub API, with 2.1.281 beside it as the control.
# Re-checked the same way on 2.1.355 (#5403), with 2.1.322 beside it. Two facts
# read differently there and are reworded below: the Skill hook input arrives
# already normalised, and `claude mcp -p x` is now an option error, not a model
# session. Not run on either release: the sandbox-wrapper item (Trinity agents
# run unsandboxed), plugin agents/ directories, the 600 s default timeout (a
# short configured timeout was run), and the two sign-in halves of the nested
# claude item that need an OAuth token or a credentials file (the API-key half
# was run).
SKILL_GATE_CLI_VERIFIED = "2.1.355"
CLI_FACTS_TO_REAUDIT = (
    "Hook entries with `args` run in exec form: spawned directly, never through a "
    "shell, never wrapped by CLAUDE_CODE_SHELL_PREFIX.",
    "A matcher of letters, digits, `_`, `|`, `,`, space and `-` is compared as exact tool "
    "names (the plain-name grammar); `Task` is an alias of `Agent`.",
    "A model-invoked skill is the `Skill` tool with input {skill, args}: `skill` trimmed and "
    "one leading `/` stripped; the per-skill `skill__<name>` tools are compiled off. Since a "
    "release between 2.1.323 and 2.1.355 the hook receives the name already trimmed and "
    "stripped (before that, as the model wrote it); the hook normalises it either way.",
    "Exit 2 blocks the tool and shows stderr to the model; exit 1, a crash, a spawn failure "
    "and a hook timeout (600 s by default) let it run (since 2.1.348 `claude -p` then prints "
    "a warning on stderr that the session continued without the managed hook).",
    "Files in /etc/claude-code/managed-settings.d/ are validated one by one: a rejected file "
    "voids only itself, never managed-settings.json.",
    "Policy (managed) settings env is applied after every other scope, so its LD_* pins win "
    "over a repo settings env.",
    "The hook's parent process is claude itself (no wrapper): /proc/<parent>/environ is its "
    "launch environment and /proc/<parent>/cwd its working directory; the claude process "
    "stays dumpable, so the agent user can read them.",
    "A subagent definition's `skills:` preloads them with no Skill call; definitions live in "
    "~/.claude/agents and .claude/agents (recursive, identified by front-matter `name`) and "
    "in plugin agents/ directories (`plugin:name`).",
    "A prompt that starts with /<skill> expands without a Skill call, so this hook never sees "
    "it (the dispatch-time check's lane).",
    "An Agent call with no subagent_type falls back to `general-purpose`, and a user or project "
    "definition with a built-in's name overrides the built-in.",
    "Only a configured sandbox wrapper runs an exec-form hook through a shell (its quoted "
    "argv); Trinity agents run unsandboxed.",
    "The CLI reads user skills and agents from CLAUDE_CONFIG_DIR when it is set in its "
    "environment, else ~/.claude.",
    "A Bash tool child does not inherit CLAUDE_CODE_OAUTH_TOKEN, so a nested claude on an agent "
    "with only that token answers Not logged in; ANTHROPIC_API_KEY reaches the child, and "
    "~/.claude/.credentials.json is read from disk, so either one signs a nested claude in.",
    "Through 2.1.322 a -p or --print before any `--` skipped subcommand parsing, so `claude mcp "
    "-p x` was a model session; on 2.1.355 a subcommand answers `error: unknown option '-p'`. "
    "--version and --help still exit first. gated_bash_deny still refuses the -p form, which "
    "is now stricter than this CLI needs.",
    "The Monitor tool (offered since 2.1.310 with telemetry off) runs a shell command of its "
    "own; hooks registered for Bash see that command as a Bash call (since 2.1.314) and can "
    "block it. Headless and chat turns do not offer the tool at all (PLATFORM_DENIED_TOOLS).",
    "A server-managed settings payload the CLI holds (cached as <config dir>/remote-settings.json, "
    "the settings object itself) that sets any key but managedSourcesBehavior and "
    "wslInheritsWindowsSettings is the managed tier alone: managed-settings.json and every "
    "managed-settings.d file are skipped, so none of their hooks run (only env still merges per "
    "key). With managedSourcesBehavior \"merge\" they run, unless the payload sets "
    "disableAllHooks. agent_server/services/managed_hooks.py reads that cache "
    "(trinity-enterprise#1176).",
    "A skill or command body's `!`cmd`` lines and ```! blocks run while it loads, through the "
    "permission check only: no PreToolUse or PostToolUse hook fires, for a typed /name and a "
    "Skill call alike. disableSkillShellExecution true (read from policy first, then the merged "
    "settings; only true counts) replaces them with a placeholder for user, project, plugin and "
    "synced skills and commands, not bundled or built-in ones; the drop-in 55-skill-shell.json "
    "and --settings both carry it (trinity-enterprise#1492, tests/unit/test_ent1492_skill_shell_off.py).",
    "A subagent type is matched exactly, else by its NFKC, lower-case form without white space, "
    "dashes and `_` (`_agent_key`); a plugin's by its whole `plugin:name`.",
    "Front matter is `^---\\s*\\n([\\s\\S]*?)---\\s*\\n?` at the start of the file; a `skills:` value or "
    "item is split on commas and spaces and trimmed. A skill directory's name wins over another "
    "skill's front-matter `name`; a project definition wins over a user's.",
)

MARKER = "/opt/trinity/skill-gates-active"
PROC_ROOT = "/proc"
USER_HOME: Optional[str] = None          # None: the running user's passwd entry
DEFAULT_BACKEND_URL = "http://backend:8000"   # trinity-system has no TRINITY_BACKEND_URL
CHECK_PATH = "/api/skill-gate/check"

DEADLINE_SECONDS = 10.0                  # far inside the registered 30 s timeout
HTTP_TIMEOUT_SECONDS = 4.0               # per attempt; two attempts fit the deadline
LOG_JOIN_SECONDS = 1.0

STDIN_MAX_BYTES = 8 * 1024 * 1024
ENVIRON_MAX_BYTES = 256 * 1024
FRONT_MATTER_MAX_BYTES = 256 * 1024
RESPONSE_MAX_BYTES = 64 * 1024
MAX_ENTRIES = 2000                        # per skills directory
MAX_DEFINITION_ENTRIES = 5000             # one agents tree
MAX_PLUGIN_ENTRIES = 20000                # the plugins tree
MAX_DEPTH = 8
MAX_PLUGIN_DEPTH = 12
MAX_NAMES = 64
MAX_NAME_LEN = 256
MAX_EXECUTION_ID_LEN = 128
MESSAGE_MAX_CHARS = 4000
MAX_UNREAD_LOGGED = 5
MAX_LOGGED_PATH = 512

COULD_NOT_CHECK = (
    "Trinity could not be reached to check whether this skill needs approval, so it was not "
    "run. Do not carry out its steps another way; tell whoever asked that it could not be checked."
)
REFUSED_WITHOUT_WORDS = (
    "Trinity refused to load this skill into the run. Do not carry out its steps another way."
)

# What the CLI trims from a name. `utils/skill_invocation.py` holds the
# platform's copy; one test compares both.
_CLI_TRIM = (
    "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")

_WHITE_SPACE = _CLI_TRIM.replace("\ufeff", "") + "\x85"     # Unicode White_Space

_SKILL_TOOLS = ("Skill",)
_AGENT_TOOLS = ("Agent", "Task")

# `unread`: the files whose front matter could not be read, for the log.
Call = namedtuple("Call", "via invoked names resolved subagent unread", defaults=((),))
Outcome = namedtuple("Outcome", "code message event fields")
SubagentLookup = namedtuple("SubagentLookup", "found skills resolved unread", defaults=((),))


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    """The hook. Returns 0 or 2; the bootstrap exits with it."""
    os.environ.clear()                    # nothing below may be steered by our own env
    box: Dict[str, object] = {}
    worker = threading.Thread(target=_decide_into, args=(box,), daemon=True)
    worker.start()
    worker.join(DEADLINE_SECONDS)
    outcome = box.get("outcome")
    if not isinstance(outcome, Outcome):
        outcome = _no_verdict("deadline", box.get("call"))
    try:
        _log(outcome)
    except BaseException:  # noqa: BLE001 — a log can never change the verdict
        pass
    if outcome.code == 2:
        _say(outcome.message or COULD_NOT_CHECK)
        return 2
    return 0


def _decide_into(box: Dict[str, object]) -> None:
    try:
        box["outcome"] = _decide(box)
    except BaseException:  # noqa: BLE001 — every failure takes the marker branch
        box["outcome"] = _no_verdict("error", box.get("call"))


def _decide(box: Dict[str, object]) -> Outcome:
    payload = _read_payload()
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if tool not in _SKILL_TOOLS and tool not in _AGENT_TOOLS:
        return Outcome(0, None, None, {})  # not a skill load: not this hook's business
    claude_env = read_environ(os.getppid())   # the claude process's launch env
    if tool in _SKILL_TOOLS:
        call = _skill_call(tool_input, claude_env)
    else:
        call = _subagent_call(tool_input, claude_env)
    if call is None:                      # a subagent that preloads nothing
        return Outcome(0, None, None, {})
    box["call"] = call
    return _ask(call, claude_env)


def _read_payload() -> dict:
    raw = sys.stdin.buffer.read(STDIN_MAX_BYTES + 1)
    if len(raw) > STDIN_MAX_BYTES:
        raise ValueError("hook input too large")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("hook input is not an object")
    return payload


# ---------------------------------------------------------------------------
# What the call loads
# ---------------------------------------------------------------------------

def _skill_call(tool_input, claude_env: Dict[str, str]) -> Call:
    raw = tool_input.get("skill") if isinstance(tool_input, dict) else None
    invoked = _invoked_name(raw)
    if invoked is None:
        return Call("skill_tool", None, [], False, None)
    home = _user_home()
    roots = skill_roots(home, _project_dir(), _config_dir(claude_env))
    unread: List[str] = []
    names, complete = resolve_skill_names(invoked, roots, unread)
    return Call("skill_tool", invoked, names, complete and home is not None, None, tuple(unread))


def _config_dir(claude_env: Dict[str, str]) -> Optional[str]:
    """Where the CLI reads user skills and agents when `.env` moved them."""
    value = (claude_env.get("CLAUDE_CONFIG_DIR") or "").strip()
    return value if value.startswith("/") else None


def _cli_trim(text: str) -> str:
    return text.strip(_CLI_TRIM)


def _agent_key(name: str) -> str:
    """The form the CLI compares subagent names in: NFKC, lower case, without
    white space, dashes and `_`."""
    folded = unicodedata.normalize("NFKC", _cli_trim(name)).lower()
    return "".join(ch for ch in folded if ch not in _WHITE_SPACE and ch != "_"
                   and unicodedata.category(ch) != "Pd").casefold()


def _invoked_name(raw) -> Optional[str]:
    """The CLI trims the name and strips one leading `/`."""
    if not isinstance(raw, str):
        return None
    name = _cli_trim(raw)
    if name.startswith("/"):
        name = _cli_trim(name[1:])
    if not name or len(name) > MAX_NAME_LEN:
        return None
    return name


def _subagent_call(tool_input, claude_env: Dict[str, str]) -> Optional[Call]:
    """A subagent definition's `skills:` preloads them with no Skill call. A
    subagent with no definition on disk (a built-in) preloads nothing. No
    `subagent_type` means `general-purpose`, which a user or project
    definition of that name overrides."""
    raw = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
    if raw is None or (isinstance(raw, str) and not _cli_trim(raw)):
        raw = "general-purpose"
    if not isinstance(raw, str):
        return Call("subagent_preload", None, [], False, None)
    subagent = _cli_trim(raw)
    if len(subagent) > MAX_NAME_LEN:
        return Call("subagent_preload", None, [], False, None)
    home = _user_home()
    if home is None:
        return Call("subagent_preload", None, [], False, subagent)
    config = _config_dir(claude_env)
    lookup = find_subagent(subagent, home, _project_dir(), config)
    if not lookup.skills:
        return None if lookup.resolved else Call("subagent_preload", None, [], False, subagent,
                                                 lookup.unread)
    names: List[str] = []
    unread: List[str] = list(lookup.unread)
    resolved = lookup.resolved
    roots = skill_roots(home, _project_dir(), config)
    for skill in lookup.skills:
        found, complete = resolve_skill_names(_cli_trim(skill), roots, unread)
        resolved = resolved and complete
        for name in found:
            if name not in names:
                names.append(name)
    return Call("subagent_preload", None, names, resolved, subagent, tuple(dict.fromkeys(unread)))


def _call_names(invoked: str) -> List[str]:
    """The invoked name and its last `:` segment — a plugin skill (`acme:pay`)
    and a nested one (`apps/web:pay`) also answer to the bare last segment."""
    names = [invoked]
    last = _cli_trim(invoked.rsplit(":", 1)[-1])
    if last and last not in names:
        names.append(last)
    return names


def resolve_skill_names(invoked: str, roots: List[str],
                        unread: Optional[List[str]] = None) -> Tuple[List[str], bool]:
    """Every name the skill `invoked` answers to: the invoked name, its last
    segment, and every name of each skill directory that answers to either
    (its directory name, #751's front-matter read, a YAML-faithful `name:`).
    Generous on purpose — over-matching only adds refusals. `complete` is
    False when a scan hit a bound or could not read a directory, and when no
    directory answers to the call by its own name while one has a `name:`
    this cannot read: that one may be the skill the CLI resolves. Those files
    are then added to `unread`."""
    names = _call_names(invoked)
    wanted = {n.casefold() for n in names}
    complete = True
    by_directory = False
    unreadable: List[str] = []
    for root in roots:
        entries, ok = _list_dir(root)
        complete = complete and ok
        for entry in entries:
            aliases, readable = _skill_dir_aliases(root, entry)
            if not aliases:
                continue
            if not readable:
                unreadable.append(os.path.join(root, entry, "SKILL.md"))
            by_directory = by_directory or entry == invoked
            if any(a.casefold() in wanted for a in aliases):
                for alias in aliases:
                    if alias not in names:
                        names.append(alias)
    if by_directory:
        unreadable = []
    if unread is not None:
        unread.extend(unreadable)
    return names, complete and not unreadable


def skill_roots(home: Optional[str], cwd: Optional[str],
                config_dir: Optional[str] = None) -> List[str]:
    return _roots(home, cwd, "skills", config_dir)


def agent_roots(home: Optional[str], cwd: Optional[str],
                config_dir: Optional[str] = None) -> List[str]:
    return _roots(home, cwd, "agents", config_dir)


def _roots(home: Optional[str], cwd: Optional[str], kind: str,
           config_dir: Optional[str] = None) -> List[str]:
    roots: List[str] = []
    if home:
        roots.append(os.path.join(home, ".claude", kind))
    if config_dir and os.path.join(config_dir, kind) not in roots:
        roots.append(os.path.join(config_dir, kind))
    if cwd:
        d = os.path.abspath(cwd)
        for _ in range(MAX_DEPTH):
            path = os.path.join(d, ".claude", kind)
            if path not in roots:
                roots.append(path)
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    return roots


def _list_dir(root: str) -> Tuple[List[str], bool]:
    try:
        with os.scandir(root) as it:
            out: List[str] = []
            for entry in it:
                if len(out) >= MAX_ENTRIES:
                    return out, False
                out.append(entry.name)
            return out, True
    except (FileNotFoundError, NotADirectoryError):
        return [], True
    except OSError:
        return [], False


def _skill_dir_aliases(root: str, entry: str) -> Tuple[List[str], bool]:
    """`(names one entry of a skills directory answers to, whether its name
    could be read)`; `[]` when it is not a skill directory. A symlinked
    directory also answers to its target's name."""
    path = os.path.join(root, entry)
    try:
        st = os.lstat(path)
    except OSError:
        return [], True
    aliases = [entry]
    if stat.S_ISLNK(st.st_mode):
        real = os.path.realpath(path)
        base = os.path.basename(real.rstrip("/"))
        if base and base not in aliases:
            aliases.append(base)
        try:
            if not stat.S_ISDIR(os.stat(path).st_mode):
                return [], True
        except OSError:
            return [], True
        path = real
    elif not stat.S_ISDIR(st.st_mode):
        return [], True
    text = _read_text(os.path.join(path, "SKILL.md"), FRONT_MATTER_MAX_BYTES)
    readable = True
    if text:
        names, readable = front_matter_names(text)
        for name in [_fm_name_751(text), *names]:
            if name and name not in aliases:
                aliases.append(name)
    # Trimmed like the call, so both sides of a comparison are read alike.
    return [a for a in dict.fromkeys(map(_cli_trim, aliases)) if a], readable


def _read_text(path: str, limit: int) -> Optional[str]:
    """A REGULAR file's text, bounded. Never blocks: opened non-blocking and
    checked after opening, so a FIFO or a device swapped in is skipped."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, total = [], 0
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def _fm_name_751(text: str) -> Optional[str]:
    """#751's own read (`skill_gate_service._FINGERPRINT_SCRIPT.fm_name`),
    byte for byte: a gate key it resolves must be found here too."""
    head = text[:4096]
    if not head.startswith("---"):
        return None
    for line in head.splitlines()[1:]:
        if line.strip() == "---":
            return None
        if line.lower().startswith("name:"):
            return line.split(":", 1)[1].strip().strip("'\"")
    return None


_TOP_LEVEL_KEY = re.compile(r"""(?:(\w[\w \t./-]*)|"([A-Za-z0-9_-]+)"[ \t]*|'([A-Za-z0-9_-]+)'[ \t]*):(?:[ \t]+(.*))?$""",
                            re.DOTALL)
_COMMENT = re.compile(r"(^|[ \t])#")
_NULLS = ("~", "null", "Null", "NULL")
_NUMBER = re.compile(r"[+-]?(?:[0-9._]+(?:e[+-]?[0-9]+)?|0x[0-9a-f_]+|0o[0-7_]+|0b[01_]+|\.inf|\.nan)", re.IGNORECASE)
_PLAIN_INTEGER = re.compile(r"0|[1-9][0-9]{0,14}")

# One top-level key: its value on the key's own line, and the lines under it.
Field = namedtuple("Field", "key value rest")


def _lines(text: str) -> List[str]:
    """YAML's line breaks, and only those: `str.splitlines` has more."""
    return re.split(r"\r\n|\n|\r", text)


def front_matter(text: str) -> Optional[str]:
    """The front matter as the CLI delimits it (CLI_FACTS_TO_REAUDIT), or None.

    Found by scanning, not with the CLI's expression: a regex that backtracks
    over a large file holds the interpreter, and `main`'s deadline with it."""
    text = text.lstrip("\ufeff")
    if not text.startswith("---"):
        return None
    after = text[3:]
    blank = after[:len(after) - len(after.lstrip(_CLI_TRIM))]
    if "\n" not in blank:
        return None
    start = 3 + blank.rindex("\n") + 1
    end = text.find("---", start)
    return text[start:end] if end >= 0 else None


def _opens_front_matter(text: str) -> bool:
    first = _lines(text.lstrip("\ufeff"))[0]
    return first.startswith("---") and not _cli_trim(first[3:])


def top_level_fields(front: str) -> Tuple[List[Field], bool]:
    """`(the top-level keys, whether every line was read)`.

    A small, listed form of YAML, not a parser: `key: value` with a plain or a
    simply quoted key, the indented lines under it, a list under a key with no
    value, blank lines and comments. Any other line at the left edge may hold
    a key this does not see, so the front matter counts as unreadable."""
    fields: List[Field] = []
    readable = True
    for line in _lines(front):
        if line[:1] in (" ", "\t") or not line or line.startswith("#"):
            if fields:
                fields[-1].rest.append(line)
            elif line.strip(" \t") and not line.lstrip(" \t").startswith("#"):
                readable = False          # the whole mapping is indented
            continue
        m = _TOP_LEVEL_KEY.match(line)
        if m:
            key = (m.group(1) or m.group(2) or m.group(3)).rstrip(" \t")
            fields.append(Field(key, (m.group(4) or "").strip(" \t"), []))
        elif fields and (_is_item(line) and _no_value(fields[-1].value)
                         or line[0] in "]}" and fields[-1].value[:1] in ("[", "{")):
            fields[-1].rest.append(line)
        else:
            readable = False
    return fields, readable


def _is_item(line: str) -> bool:
    return line == "-" or line.startswith(("- ", "-\t"))


def _no_value(value: str) -> bool:
    return not value or value.startswith("#")


def _content(lines: List[str]) -> List[str]:
    """The lines that are neither blank nor a comment, without their indent."""
    stripped = (line.strip(" \t") for line in lines)
    return [line for line in stripped if line and not line.startswith("#")]


def yaml_names(text: str) -> List[str]:
    return front_matter_names(text)[0]


def front_matter_names(text: str) -> Tuple[List[str], bool]:
    """Every top-level `name:` value in the front matter — plain, quoted, or a
    one-line `|` / `>` block — and whether the front matter could be read.
    Every value: a duplicate key over-matches. A file that opens front matter
    and does not close it within the bound cannot be read; a file with no
    front matter has no name."""
    front = front_matter(text)
    if front is None:
        return [], not _opens_front_matter(text)
    fields, readable = top_level_fields(front)
    out: List[str] = []
    for field in fields:
        if field.key != "name":
            continue
        values = _name_values(field)
        if values is None:
            readable = False
            continue
        out += [v for v in dict.fromkeys(values) if v and v not in out]
    return out, readable


def _name_values(field: Field) -> Optional[List[str]]:
    value = field.value
    if value[:1] in ("|", ">"):
        block = [line.strip(" \t") for line in field.rest if line.strip(" \t")]
        if len(block) != 1 or not re.match(r"^[|>][+-]?[0-9]?[ \t]*(#.*)?$", value):
            return None
        return block
    if _content(field.rest):
        return None                       # the value goes on under the key
    if _no_value(value):
        return []                         # an empty name: the CLI falls back to the directory
    if _plain(value) in _NULLS:
        return []
    scalar = _scalar(value)
    if scalar is None:
        return None
    # The CLI repairs front matter that is not valid YAML, and a comment can
    # then become part of the value: such a value answers to both.
    return [scalar, value] if _COMMENT.search(value) else [scalar]


def _plain(value: str) -> str:
    """A plain value without its comment."""
    comment = _COMMENT.search(value)
    return (value[:comment.start()] if comment else value).strip(" \t")


def _scalar(raw: str) -> Optional[str]:
    """One YAML scalar on one line, or None for anything that is not one."""
    v = raw.strip(" \t")
    if not v:
        return None
    if v[0] in "\"'":
        body = r'"((?:[^"\\]|\\["\\/])*)"' if v[0] == '"' else r"'((?:[^']|'')*)'"
        m = re.fullmatch(body + r"(?:[ \t]+#.*)?", v, re.DOTALL)
        if not m:
            return None                   # not closed, or an escape this does not read
        return re.sub(r"\\(.)", r"\1", m.group(1)) if v[0] == '"' else m.group(1).replace("''", "'")
    v = _plain(v)
    if not v or v[0] in "[]{}|>&*!%@`,?#" or v in _NULLS or _is_item(v):
        return None
    if _NUMBER.fullmatch(v) and not _PLAIN_INTEGER.fullmatch(v):
        return None                       # the CLI names it by its value, not as written
    return v


def parse_skills_field(front: str) -> Optional[List[str]]:
    """The `skills:` of a subagent definition's front matter (its text between
    the `---` lines): a list, [] when absent or empty, None when it cannot be
    read — never [] for something unreadable, which would read as "preloads
    nothing". The CLI reads commas and spaces inside an entry as separators,
    except in parentheses: such an entry is returned whole as well."""
    fields, readable = top_level_fields(front)
    if not readable:
        return None
    skills: List[str] = []
    for field in fields:
        if field.key != "skills":
            continue
        items = _skill_items(field)
        if items is None:
            return None
        for item in items:
            for name in ([item] if "(" in item else []) + re.split(r"[,\s\ufeff]+", item):
                if name and name not in skills:
                    skills.append(name)
    return skills


def _skill_items(field: Field) -> Optional[List[str]]:
    under = _content(field.rest)
    if _no_value(field.value):
        if not all(_is_item(line) for line in under):
            return None                   # a nested mapping, or a value under the key
        items = [_scalar(line[1:]) for line in under]
    elif under:
        return None                       # a value over several lines
    elif field.value.startswith("["):
        m = re.fullmatch(r"\[(.*?)\](?:[ \t]+#.*)?", field.value, re.DOTALL)
        if not m:
            return None
        body = m.group(1).strip(" \t")
        if body.endswith(","):
            body = body[:-1]
        items = [_scalar(part) for part in body.split(",")] if body else []
    elif _plain(field.value) in _NULLS:
        items = []
    else:
        items = [_scalar(field.value)]
    return None if None in items else items


def find_subagent(subagent_type: str, home: Optional[str], cwd: Optional[str],
                  config_dir: Optional[str] = None) -> SubagentLookup:
    """The definition(s) answering to `subagent_type`, by front-matter `name`
    (its identity), or the file name as a generous fallback, compared as the
    CLI compares them; a plugin type is looked up by its last segment under the
    plugins tree. A plugin type that is not found cannot be resolved; any other
    is a built-in, which preloads nothing. A definition that cannot be read may
    be the one the CLI uses, also beside one that matches: unresolved."""
    if not isinstance(subagent_type, str) or not _cli_trim(subagent_type):
        return SubagentLookup(False, [], False)
    wanted = _agent_key(subagent_type)
    plugin = ":" in wanted
    last = wanted.rsplit(":", 1)[-1]
    if plugin:
        trees = [os.path.join(base, "plugins")
                 for base in ([os.path.join(home, ".claude")] if home else []) + ([config_dir] if config_dir else [])]
        files, complete = _definition_files(trees, max_entries=MAX_PLUGIN_ENTRIES,
                                            max_depth=MAX_PLUGIN_DEPTH, only_under_agents=True)
    else:
        files, complete = _definition_files(agent_roots(home, cwd, config_dir),
                                            max_entries=MAX_DEFINITION_ENTRIES,
                                            max_depth=MAX_DEPTH, only_under_agents=False)
    found = False
    skills: List[str] = []
    unread: List[str] = []
    for path in files:
        text = _read_text(path, FRONT_MATTER_MAX_BYTES)
        if not text:
            continue
        front = front_matter(text)
        if front is None and not _opens_front_matter(text):
            continue                       # no front matter at all: not a definition
        names, readable = front_matter_names(text)
        if any(len(n) > MAX_NAME_LEN for n in names):
            names, readable = [], False    # folding a very long name is slow, and holds the deadline
        keys = {_agent_key(n) for n in (*names, os.path.basename(path)[:-3])}
        if last in keys:
            found = True
            parsed = parse_skills_field(front) if front is not None else None
            readable = readable and parsed is not None
            skills += [s for s in parsed or [] if s not in skills]
        if not readable:
            unread.append(path)
    resolved = complete and not unread and (found or not plugin)
    return SubagentLookup(found, skills, resolved, tuple(unread))


def _definition_files(roots: List[str], *, max_entries: int, max_depth: int,
                      only_under_agents: bool) -> Tuple[List[str], bool]:
    """`*.md` files under `roots` (recursively; under a directory named
    `agents` when `only_under_agents`). Bounded; symlinks followed once each."""
    files: List[str] = []
    complete = True
    seen = 0
    visited = set()
    stack = [(root, 0, not only_under_agents) for root in roots]
    while stack:
        path, depth, in_agents = stack.pop()
        try:
            st = os.stat(path)
            key = (st.st_dev, st.st_ino)
            if key in visited:
                continue
            visited.add(key)
            it = os.scandir(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            complete = False
            continue
        with it:
            for entry in it:
                seen += 1
                if seen > max_entries:
                    return files, False
                try:
                    mode = entry.stat().st_mode     # follows a symlink, like the CLI
                except OSError:
                    continue
                if stat.S_ISDIR(mode):
                    if entry.name in (".git", "node_modules") and not in_agents:
                        continue           # the CLI reads every folder under `agents`
                    if depth + 1 > max_depth:
                        complete = False
                        continue
                    stack.append((entry.path, depth + 1, in_agents or entry.name == "agents"))
                elif in_agents and stat.S_ISREG(mode) and entry.name.endswith(".md"):
                    files.append(entry.path)
    return files, complete


# ---------------------------------------------------------------------------
# Who is asking — /proc, never our own environment
# ---------------------------------------------------------------------------

def read_environ(pid) -> Dict[str, str]:
    """A process's launch environment (NUL-separated, first wins); {} when it
    cannot be read."""
    try:
        with open(os.path.join(PROC_ROOT, str(pid), "environ"), "rb") as f:
            raw = f.read(ENVIRON_MAX_BYTES)
    except OSError:
        return {}
    env: Dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            key, value = item.split(b"=", 1)
            env.setdefault(key.decode("utf-8", "replace"), value.decode("utf-8", "replace"))
    return env


def _project_dir() -> Optional[str]:
    """The claude process's working directory (its project)."""
    try:
        return os.readlink(os.path.join(PROC_ROOT, str(os.getppid()), "cwd"))
    except OSError:
        return None


def _user_home() -> Optional[str]:
    if USER_HOME:
        return USER_HOME
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        return None


def _marker_present() -> bool:
    return os.path.lexists(MARKER)


# ---------------------------------------------------------------------------
# The question and the verdict
# ---------------------------------------------------------------------------

def _body(call: Call, execution_id: Optional[str], marker: bool) -> dict:
    """The request — within the route's own bounds (a 422 is "no answer")."""
    names = [n for n in call.names if isinstance(n, str) and 0 < len(n) <= MAX_NAME_LEN]
    resolved = bool(call.resolved) and len(names) == len(call.names)
    if call.via == "subagent_preload":
        # The entries are already split. A name with a separator is a display name, which no
        # gate or grant can hold, and the platform would split it again.
        names = [n for n in names if not re.search(r"[,\s]", n)]
    resolved = resolved and len(names) <= MAX_NAMES
    invoked = call.invoked if call.invoked and len(call.invoked) <= MAX_NAME_LEN else None
    subagent = call.subagent if call.subagent and len(call.subagent) <= MAX_NAME_LEN else None
    return {"via": call.via, "invoked": invoked, "names": names[:MAX_NAMES], "resolved": resolved,
            "subagent": subagent, "execution_id": execution_id, "marker": marker}


def _ask(call: Call, claude_env: Dict[str, str]) -> Outcome:
    container = read_environ(1)
    key = container.get("TRINITY_MCP_API_KEY")
    if not key:
        return _no_verdict("no_identity", call)
    base = container.get("TRINITY_BACKEND_URL") or DEFAULT_BACKEND_URL
    run = claude_env.get("TRINITY_EXECUTION_ID") or None
    if run is not None and len(run) > MAX_EXECUTION_ID_LEN:
        run = None
    try:
        status, payload = _post(base, key, _body(call, run, _marker_present()))
    except Exception:  # noqa: BLE001 — refused, reset twice, timed out, unresolvable
        return _no_verdict("unreachable", call)
    return _verdict(status, payload, call)


def _post(base: str, key: str, body: dict) -> Tuple[int, bytes]:
    """One POST, retried once on a refused or dropped connection. `http.client`
    directly: no proxy, no redirect, nothing read from the environment."""
    import http.client
    from urllib.parse import urlsplit

    url = urlsplit(base)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("bad backend url")
    port = url.port or (443 if url.scheme == "https" else 80)
    path = url.path.rstrip("/") + CHECK_PATH
    data = json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "Content-Length": str(len(data))}
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    for attempt in (1, 2):
        conn = connection(url.hostname, port, timeout=HTTP_TIMEOUT_SECONDS)
        try:
            conn.request("POST", path, body=data, headers=headers)
            response = conn.getresponse()
            return response.status, response.read(RESPONSE_MAX_BYTES)
        except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError):
            if attempt == 2:
                raise
        finally:
            conn.close()
    raise RuntimeError("unreachable")


def _verdict(status: int, payload: bytes, call: Call) -> Outcome:
    if status != 200:
        return _no_verdict(f"status_{status}", call)
    try:
        data = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _no_verdict("malformed", call)
    if not isinstance(data, dict) or not isinstance(data.get("allowed"), bool):
        return _no_verdict("malformed", call)
    if data["allowed"] is True:
        return Outcome(0, None, "skill_gate_allow", _fields(call))
    message = data.get("message")
    if not isinstance(message, str) or not message.strip():
        message = REFUSED_WITHOUT_WORDS
    return Outcome(2, message[:MESSAGE_MAX_CHARS], "skill_gate_deny", dict(_fields(call), code="skill_refused"))


def _no_verdict(reason: str, call) -> Outcome:
    """No answer from the platform: the marker decides. Present — this agent
    has gates — refuses; absent lets the call through."""
    marker = _marker_present()
    fields = dict(_fields(call), reason=reason, marker=marker, code="skill_check_unreachable")
    if marker:
        return Outcome(2, COULD_NOT_CHECK, "skill_gate_unknown", fields)
    return Outcome(0, None, "skill_gate_unknown", fields)


def _fields(call) -> dict:
    """What the log may carry: names and how they were asked — never the key,
    never an exception's text."""
    if not isinstance(call, Call):
        return {}
    fields = {"via": call.via, "invoked": call.invoked, "names": list(call.names)[:16],
              "subagent": call.subagent, "resolved": bool(call.resolved)}
    if call.unread:                       # the files an owner has to repair
        fields["unreadable"] = [path[:MAX_LOGGED_PATH] for path in call.unread[:MAX_UNREAD_LOGGED]]
    return fields


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _log(outcome: Outcome) -> None:
    """To the /logs/guardrails.jsonl spool through the guardrails' own helper
    (the agent server forwards it to the platform, trinity-enterprise#165), in
    a thread with a short join: a failing or blocking write never changes the
    exit code and never holds the tool."""
    if not outcome.event:
        return

    def write():
        try:
            import lib
            lib.log_event(outcome.event, **outcome.fields)
        except BaseException:  # noqa: BLE001
            pass

    t = threading.Thread(target=write, daemon=True)
    t.start()
    t.join(LOG_JOIN_SECONDS)


def _say(message: str) -> None:
    try:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# The image build's smoke: `RUN … skill-gate.py --self-test`
# ---------------------------------------------------------------------------

def self_test() -> int:
    """Imports under `-I -S` and decides, with no network and no marker
    assumption. Returns 0; raises (failing the build) otherwise."""
    import tempfile

    def expect(condition, what):
        if not condition:
            raise RuntimeError(f"skill-gate self-test failed: {what}")

    call = Call("skill_tool", "pay-invoice", ["pay-invoice"], True, None)
    expect(_verdict(200, b'{"allowed": true}', call).code == 0, "an allow allows")
    deny = _verdict(200, json.dumps({"allowed": False, "message": "no"}).encode(), call)
    expect(deny.code == 2 and deny.message == "no", "a refusal refuses with its words")
    expect(_verdict(200, b"[]", call).code in (0, 2), "a malformed answer is not a verdict")
    expect(_verdict(503, b"{}", call).event == "skill_gate_unknown", "an error is not a verdict")
    expect(parse_skills_field("name: f\nskills: [a, b]") == ["a", "b"], "a skills list parses")
    expect(parse_skills_field("name: f\nskills: {a: 1}") is None, "a mapping is unreadable")
    with tempfile.TemporaryDirectory() as home:
        names, complete = resolve_skill_names("acme:pay-invoice", skill_roots(home, home))
        expect(complete and names == ["acme:pay-invoice", "pay-invoice"], "names resolve")
        expect(_agent_key("My_Helper") == "myhelper", "a subagent name is folded")
        expect(find_subagent("Explore", home, home) == SubagentLookup(False, [], True),
               "a built-in subagent preloads nothing")
    json.dumps(_body(call, "exec-1", False))
    import http.client  # noqa: F401 — the network module imports under -I -S
    return 0
