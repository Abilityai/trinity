#!/usr/bin/env python3
"""Commands the owner allows for every turn (trinity-enterprise#1637).

A turn for a person the agent is only shared with gets no shell. The owner may
name commands the agent runs in every turn all the same. This file is the whole
rule: what an entry is, what one command line must look like to count as that
entry, which folders an entry keeps at owner tier, and the list file the
container holds. The backend validates a save with it, the guard hook checks
each `Bash` call with it, the agent server reads the locked folders from it.

VENDORED, BYTE-IDENTICAL (architecture.md Invariant #5):
  src/backend/services/command_allow_list.py
  docker/base-image/hooks/command_allow_list.py
  docker/base-image/agent_server/command_allow_list.py
Edit one, copy it to the others; tests/unit/test_ent1637_allow_list_parity.py
fails when they differ. Pure stdlib, no imports from any tree.

The line check accepts a small subset of bash and refuses the rest, so that an
accepted line makes bash run one program with exactly the words read here:

  * `$`, backtick, backslash and control characters are refused anywhere,
    quoted or not, so no quote-tracking slip can let an expansion through;
  * outside quotes only `UNQUOTED` characters pass (an allow-list: the next
    operator bash grows is refused without an edit here);
  * the first word holds a `/` and no `=`: bash then runs that file, with no
    alias, builtin or PATH lookup and no assignment (`NAME+=value` is one);
  * a program or script matches by its real folder, its name as written and its
    real file. The name is never followed alone: two virtual environments link
    to one interpreter, and started through the other link it loads the other
    environment's packages.

A shell function named with a slash still overrides a path. Its only sources
are the shell startup files and Claude Code's shell snapshot, which are owner
tier (`file_path_policy`), and a test pins that.
"""
import hashlib
import json
import os
import posixpath
import re
import sys
from typing import NamedTuple, Optional

HOME = "/home/developer"
LIST_PATH = "/opt/trinity/command-allow-list.json"
CONFIG_KEY = "allowed_commands"

MAX_ENTRIES = 20
MAX_PATH_LEN = 256
MAX_OPTIONS = 8
MAX_OPTION_LEN = 64
MAX_LINE_LEN = 8192

# What bash leaves alone outside quotes. `=` is in it for `--key=value`; a word
# may not start with it (zsh reads `=name` as a command's path).
UNQUOTED = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+:,./=-")
_PATH_SHAPE = re.compile(r"[A-Za-z0-9._/-]+")
_OPTION_SHAPE = re.compile(r"[A-Za-z0-9_@%+:,./-][A-Za-z0-9_@%+:,./=-]*")

# Never a program or a script: what they name depends on the process that opens them.
_NO_GO = ("/proc", "/dev", "/sys")
_TEMP_ROOTS = ("/tmp", "/var/tmp")
_HOME_TEMP = ".tmp"
_HOME_SHARED = ("shared-in", "shared-out")
# Where the platform puts files people send the agent: a chat upload, a
# Workspace client's inbox. Any conversation can add a file there.
_HOME_UPLOADS = ("uploads", "inbox")
_BIN_NAMES = ("bin", "sbin", "Scripts")

# A known shell or interpreter runs any code it is handed, so it needs its
# script; a launcher starts other programs (or drops to a shell) whatever its
# first argument is. Matched on the name as typed and on the file it leads to,
# with a trailing version removed (`python3.13`, `lua5.4`). Not complete: the
# owner's review is the rule, this catches the slips.
SHELLS = ("sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "fish", "csh", "tcsh")
INTERPRETERS = ("python", "pypy", "node", "nodejs", "ruby", "perl", "php", "lua", "luajit", "tclsh",
                "pwsh", "osascript")
# Programs that read files before the script's first line from a place no lock
# covers: Bun, Deno, tsx and ts-node a settings file of their own (`bunfig.toml`,
# `deno.json`, `tsconfig.json`) from the folder the command starts in or a
# folder above the script; R and Rscript `.Rprofile` and `.Renviron` from the
# start folder and the packages R loads at start from the user library under
# `~/R`; Java, for a source file, classes from its class path, which is the
# start folder by default; vite-node, jiti and esno (with esmo, its second
# command), the other TypeScript runners, settings of their own as the four do.
# Refused in every spelling until a lock covers those, also as the script Node
# runs from `node_modules`. Leaving them out of every list would not do: an
# unknown name is a plain program, which needs no script.
READS_CONFIG_FIRST = ("bun", "deno", "tsx", "ts-node", "ts-node-cwd", "ts-node-esm", "ts-node-script",
                      "ts-node-transpile-only", "ts-script", "vite-node", "jiti", "esno", "esmo", "R",
                      "Rscript", "java")
LAUNCHERS = ("env", "sudo", "su", "doas", "xargs", "nohup", "setsid", "timeout", "nice", "ionice",
             "chrt", "stdbuf", "time", "watch", "strace", "ltrace", "gdb", "script", "expect",
             "unbuffer", "flock", "parallel", "find", "awk", "gawk", "mawk", "nawk", "sed",
             "busybox", "ssh", "git", "make", "npm", "npx", "pnpm", "pnpx", "yarn", "yarnpkg", "corepack", "bunx", "uv", "uvx",
             "pip", "pipx", "poetry", "conda", "mamba", "docker", "podman", "kubectl", "tmux",
             "screen", "vi", "vim", "nvim", "nano", "emacs", "ed", "less", "more", "man", "tar",
             "chroot", "unshare", "nsenter", "systemd-run", "at", "crontab")

# Why a line is not the allowed command (the hook holds the words for each).
CHAIN = "chain"
REDIRECT = "redirect"
DOLLAR = "dollar"
BACKTICK = "backtick"
BACKSLASH = "backslash"
CONTROL = "control"
QUOTE = "quote"
UNQUOTED_CHAR = "unquoted"
TOO_LONG = "too_long"
EMPTY = "empty"
ASSIGNMENT = "assignment"
BARE_NAME = "bare_name"
WRONG_PATH = "wrong_path"
INTERPRETER_OPTION = "interpreter_option"
NOT_THE_SCRIPT = "not_the_script"
FIXED_OPTIONS = "fixed_options"
ENTRY_UNUSABLE = "entry_unusable"
BACKGROUND = "background"
TOOL_OPTION = "tool_option"

# Why the guard will not use an entry (`entry_state`).
OK = "ok"
MISSING = "missing"
NEEDS_SCRIPT = "needs_script"
LAUNCHER = "launcher"
IN_HOME = "in_home"
SHARED_FOLDER = "shared_folder"
TEMP_FOLDER = "temp_folder"
UPLOAD_FOLDER = "upload_folder"
WRITABLE_OUTSIDE_HOME = "writable_outside_home"
CONFIG_FIRST = "config_first"   # also the name class of `READS_CONFIG_FIRST`

# The `Bash` tool input a plain call carries.
PLAIN_KEYS = frozenset({"command", "description", "timeout"})

_MESSAGES = {
    "allowed_commands_too_many": f"At most {MAX_ENTRIES} commands can be allowed.",
    "allowed_command_invalid": "Each command needs a program path.",
    "allowed_command_path_invalid": "Write the path with letters, digits and . _ - / only, without spaces.",
    "allowed_command_bare_name": "Write the full path to the program, for example /usr/bin/python3 or venv/bin/python.",
    "allowed_command_needs_script": "{name} runs any code it is given. Add the script it should run.",
    "allowed_command_launcher": "{name} starts other programs, so it cannot be allowed. Allow the script itself.",
    "allowed_command_config_first": ("{name} cannot be an allowed command yet: before your script starts, it "
                                     "reads files from a folder that is not locked."),
    "allowed_command_in_home": "A script directly in the agent's home would lock the whole home. Put it in its own folder.",
    "allowed_command_home_bin": "A program in the home's own bin folder would lock the whole home. Put it in its own folder.",
    "allowed_command_shared_folder": "A shared folder can be changed from another agent, so a command there cannot be allowed.",
    "allowed_command_temp_folder": "A temp folder can be changed in any conversation, so a command there cannot be allowed.",
    "allowed_command_upload_folder": "Files people send the agent land in this folder, so a command there cannot be allowed.",
    "allowed_command_option_invalid": (f"A fixed option holds letters, digits and _ @ % + : , . / = - only, cannot start "
                                       f"with =, and there can be at most {MAX_OPTIONS}."),
    "allowed_command_duplicate": "This command is already on the list.",
}


class Problem(NamedTuple):
    """Why a save is refused: a code, words for the person, the entry's index."""
    code: str
    message: str
    index: Optional[int] = None


class Refusal(NamedTuple):
    code: str
    char: str = ""


class Place(NamedTuple):
    """Where a path names a regular file."""
    folder: str   # real
    name: str     # as written
    file: str     # real


class Verdict(NamedTuple):
    allowed: bool
    code: Optional[str] = None     # why not
    entry: Optional[dict] = None   # the entry the line is about; None: it names no allowed command
    detail: str = ""               # the character, the entry's state or its full path


# --- names -------------------------------------------------------------------

def name_class(name: str) -> Optional[str]:
    """`config_first`, `launcher`, `interpreter` (shells included), or None for
    any other name."""
    bare = re.sub(r"[0-9.]+$", "", name or "")
    for candidate in (name, bare):
        if candidate in READS_CONFIG_FIRST:
            return CONFIG_FIRST
        if candidate in LAUNCHERS:
            return "launcher"
        if candidate in SHELLS or candidate in INTERPRETERS:
            return "interpreter"
    return None


_CLASS_RANK = {None: 0, "interpreter": 1, "launcher": 2, CONFIG_FIRST: 3}


def _names(path: Optional[str], script: bool = False):
    """What a file is called: its own name, and inside `node_modules` the
    package it belongs to (`node_modules/tsx/dist/cli.mjs` is tsx). A script
    outside `node_modules` is the owner's own file and goes by no name: it is
    judged by where it leads (`jobs/watch` is not the program watch)."""
    if not path:
        return []
    parts = path.split("/")
    for at in range(len(parts) - 2, -1, -1):
        if parts[at] == "node_modules":
            return [parts[-1]] + parts[at + 1:-1][:1]
    return [] if script else [parts[-1]]


def _judged(programs, scripts=()):
    """(class, name): the strictest class among the names of a program and its
    script, each as written and as the file it leads to, and the name that
    carries it."""
    names = ([name for path in programs for name in _names(path)]
             + [name for path in scripts for name in _names(path, script=True)])
    said = max(names, key=lambda name: _CLASS_RANK[name_class(name)])
    return name_class(said), said


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _env_root(folder: str) -> str:
    """A program's environment: the folder above `bin`, else its own folder."""
    return posixpath.dirname(folder) if posixpath.basename(folder) in _BIN_NAMES else folder


def _entry_abs(path: str, home: str) -> str:
    return path if path.startswith("/") else home.rstrip("/") + "/" + path


# --- what an entry is (the save) ---------------------------------------------

def _problem(code: str, index: Optional[int], name: str = "") -> Problem:
    return Problem(code, _MESSAGES[code].format(name=name), index)


def _clean_path(value, home: str):
    """(stored form, absolute form) of a path the owner typed, or None."""
    if not isinstance(value, str):
        return None
    if value.startswith("~/"):
        value = value[2:]
    if not value or len(value) > MAX_PATH_LEN or not _PATH_SHAPE.fullmatch(value):
        return None
    parts = value.split("/")
    body = parts[1:] if value.startswith("/") else parts
    if any(part in ("", ".", "..") for part in body):
        return None
    full = _entry_abs(value, home)
    if any(_under(full, root) for root in _NO_GO):
        return None
    return (full[len(home) + 1:] if full.startswith(home + "/") else full), full


def _folder_problem(folder: str, home: str) -> Optional[str]:
    """Why no command may live in `folder` (a lexical or a real path)."""
    if _under(folder, home):
        rel = folder[len(home):].strip("/")
        top = rel.split("/", 1)[0]
        if not rel:
            return IN_HOME
        if top in _HOME_SHARED:
            return SHARED_FOLDER
        if top == _HOME_TEMP:
            return TEMP_FOLDER
        if top in _HOME_UPLOADS:
            return UPLOAD_FOLDER
        return None
    if any(_under(folder, root) for root in _TEMP_ROOTS):
        return TEMP_FOLDER
    return None


def clean_entry(raw, home: str = HOME):
    """(entry, None) for one valid entry, else (None, (code, name))."""
    if not isinstance(raw, dict):
        return None, ("allowed_command_invalid", "")
    typed = raw.get("program")
    program = _clean_path(typed, home)
    if program is None:
        return None, ("allowed_command_path_invalid", "")
    kind, name = _judged([program[1]])
    if kind == CONFIG_FIRST:  # before the path's form: no form of it is allowed
        return None, ("allowed_command_" + CONFIG_FIRST, name)
    if "/" not in (typed[2:] if typed.startswith("~/") else typed):
        return None, ("allowed_command_bare_name", "")
    script = None
    if raw.get("script") not in (None, ""):
        script = _clean_path(raw["script"], home)
        if script is None:
            return None, ("allowed_command_path_invalid", "")
    # A script inside `node_modules` is judged as the program is: `node node_modules/.bin/tsx` is tsx.
    kind, name = _judged([program[1]], [script[1]] if script else [])
    if kind == CONFIG_FIRST:
        return None, ("allowed_command_" + CONFIG_FIRST, name)
    if kind == "launcher":
        return None, ("allowed_command_launcher", name)
    if kind == "interpreter" and script is None:
        return None, ("allowed_command_needs_script", name)
    folders = [_env_root(posixpath.dirname(program[1]))]
    if folders[0] == posixpath.normpath(home) != posixpath.dirname(program[1]):
        # `~/bin/tool`: the folder above `bin` is the home itself.
        return None, ("allowed_command_home_bin", "")
    if script is not None:
        folders.append(posixpath.dirname(script[1]))
    for folder in folders:
        state = _folder_problem(folder, home)
        if state:
            return None, ("allowed_command_" + state, "")
    options = raw.get("options")
    options = [] if options is None else options
    if (not isinstance(options, list) or len(options) > MAX_OPTIONS
            or any(not isinstance(o, str) or len(o) > MAX_OPTION_LEN or not _OPTION_SHAPE.fullmatch(o)
                   for o in options)):
        return None, ("allowed_command_option_invalid", "")
    return {"program": program[0], "script": script[0] if script else None, "options": list(options)}, None


def clean_entries(raw, home: str = HOME):
    """(entries, None) for a list the owner may save, else (None, Problem)."""
    if not isinstance(raw, list):
        return None, _problem("allowed_command_invalid", None)
    if len(raw) > MAX_ENTRIES:
        return None, _problem("allowed_commands_too_many", None)
    entries = []
    for index, item in enumerate(raw):
        entry, fault = clean_entry(item, home)
        if fault:
            return None, _problem(fault[0], index, fault[1])
        if entry in entries:
            return None, _problem("allowed_command_duplicate", index)
        entries.append(entry)
    return entries, None


def revision(entries) -> str:
    """A short name for exactly these entries, in this order."""
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()[:16]


# --- reading one command line ------------------------------------------------

def _is_control(ch: str) -> bool:
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F


def read_line(line):
    """(words, None) for a line of plain and quoted words, else (None, Refusal).

    Words are split on the ASCII space only. The first character bash would
    not take as plain text decides the refusal."""
    if not isinstance(line, str) or not line.strip(" "):
        return None, Refusal(EMPTY)
    if len(line) > MAX_LINE_LEN:
        return None, Refusal(TOO_LONG)
    words, word, quote = [], None, ""
    for ch in line:
        if ch == "$":
            return None, Refusal(DOLLAR, ch)
        if ch == "`":
            return None, Refusal(BACKTICK, ch)
        if ch == "\\":
            return None, Refusal(BACKSLASH, ch)
        if _is_control(ch):
            return None, Refusal(CONTROL, ch)
        if quote:
            if ch == quote:
                quote = ""
            else:
                word.append(ch)
        elif ch in "'\"":
            quote = ch
            word = [] if word is None else word
        elif ch == " ":
            if word is not None:
                words.append("".join(word))
                word = None
        elif ch in ";&|()":
            return None, Refusal(CHAIN, ch)
        elif ch in "<>":
            return None, Refusal(REDIRECT, ch)
        elif ch not in UNQUOTED or (ch == "=" and word is None):
            return None, Refusal(UNQUOTED_CHAR, ch)
        else:
            word = [] if word is None else word
            word.append(ch)
    if quote:
        return None, Refusal(QUOTE, quote)
    if word is not None:
        words.append("".join(word))
    return words, None


def call_refusal(tool_input) -> Optional[Refusal]:
    """Why this `Bash` call is more than a plain call, or None."""
    for key, value in (tool_input or {}).items():
        if key == "run_in_background":
            if value:
                return Refusal(BACKGROUND)
        elif key not in PLAIN_KEYS:
            return Refusal(TOOL_OPTION, str(key)[:40])
    return None


# --- matching a word to a file -----------------------------------------------

def locate(text, base) -> Optional[Place]:
    """Where `text` names a regular file, read in `base` when relative.

    The folder part is resolved (links followed, `..` taken as the system takes
    it); the last name is kept as written and resolved on its own. None when
    there is no such file, no absolute base, or the path is process-relative."""
    if not isinstance(text, str) or not text or "\0" in text:
        return None
    if not text.startswith("/"):
        if not isinstance(base, str) or not base.startswith("/"):
            return None
        text = base.rstrip("/") + "/" + text
    head, name = posixpath.split(text)
    if name in ("", ".", ".."):
        return None
    if any(_under(posixpath.normpath(text), root) for root in _NO_GO):
        return None
    try:
        folder = os.path.realpath(head or "/", strict=True)
        real = os.path.realpath(os.path.join(folder, name), strict=True)
    except (OSError, ValueError):
        return None
    if any(_under(path, root) for path in (folder, real) for root in _NO_GO):
        return None
    if not os.path.isfile(real):
        return None
    return Place(folder, name, real)


def _agent_could_change(path: str) -> bool:
    """Not root's alone: the agent's own user, its group or anyone may write it."""
    try:
        st = os.stat(path)
    except OSError:
        return True
    return st.st_uid != 0 or bool(st.st_mode & 0o022)


def entry_state(entry: dict, home: str = HOME) -> str:
    """`ok`, or why the guard will not run this entry, judged on the files as
    they are in the container."""
    real_home = os.path.realpath(home)
    program = locate(_entry_abs(entry.get("program") or "", home), None)
    script = locate(_entry_abs(entry["script"], home), None) if entry.get("script") else None
    if program is None or (entry.get("script") and script is None):
        return MISSING
    kind, _ = _judged([_entry_abs(entry["program"], home), program.file],
                      [_entry_abs(entry["script"], home), script.file] if script else [])
    if kind == CONFIG_FIRST:
        return CONFIG_FIRST
    if kind == "launcher":
        return LAUNCHER
    if kind == "interpreter" and script is None:
        return NEEDS_SCRIPT
    spots = [(_env_root(program.folder), None), (_env_root(posixpath.dirname(program.file)), program.file)]
    if script is not None:
        spots.append((script.folder, script.file))
    for folder, file in spots:
        if not _under(folder, real_home):
            if _agent_could_change(folder) or (file and _agent_could_change(file)):
                return WRITABLE_OUTSIDE_HOME
        state = _folder_problem(folder, real_home)
        if state:
            return state
    return OK


def _same(a: Optional[Place], b: Optional[Place]) -> bool:
    return a is not None and b is not None and a == b


def _about(line, entries) -> Optional[dict]:
    """The entry a refused line most likely means. It only chooses the words of
    a refusal: the script's name for an interpreter entry, else the program's."""
    if not isinstance(line, str):
        return None
    # Whole words only: `false` is not about `/bin/ls`.
    names = {posixpath.basename(word.strip("'\"")) for word in re.split(r"[\s;&|<>()]+", line) if word}
    for entry in entries:
        name = posixpath.basename(entry.get("script") or entry.get("program") or "")
        if name and name in names:
            return entry
    return None


_RANK = {INTERPRETER_OPTION: 1, NOT_THE_SCRIPT: 2, FIXED_OPTIONS: 3, ENTRY_UNUSABLE: 4}


def check(line, entries, *, cwd, home: str = HOME) -> Verdict:
    """Is `line` one allowed command and nothing else?

    `cwd` is the folder bash will run the line in (the hook input's `cwd`):
    relative words are read there, and with none only an absolute path matches.
    A refusal with no `entry` names no allowed command at all."""
    about = _about(line, entries)
    words, refusal = read_line(line)
    if refusal:
        return Verdict(False, refusal.code, about, refusal.char)
    first = words[0]
    about_path = _entry_abs(about["program"], home) if about else ""
    if "=" in first:
        return Verdict(False, ASSIGNMENT, about)
    if "/" not in first:
        return Verdict(False, BARE_NAME, about, about_path)
    place = locate(first, cwd)
    best = None
    for entry in entries:
        if not _same(place, locate(_entry_abs(entry.get("program") or "", home), None)):
            continue
        rest = words[1:]
        if entry.get("script"):
            if not rest or rest[0].startswith("-"):
                found = Verdict(False, INTERPRETER_OPTION, entry)
            elif not _same(locate(rest[0], cwd), locate(_entry_abs(entry["script"], home), None)):
                found = Verdict(False, NOT_THE_SCRIPT, entry)
            else:
                found = None
                rest = rest[1:]
        else:
            found = None
        if found is None:
            options = entry.get("options") or []
            if rest[:len(options)] != options:
                found = Verdict(False, FIXED_OPTIONS, entry)
            else:
                state = entry_state(entry, home)
                if state == OK:
                    return Verdict(True, None, entry)
                found = Verdict(False, ENTRY_UNUSABLE, entry, state)
        if best is None or _RANK[found.code] > _RANK[best.code]:
            best = found
    if best is not None:
        return best
    if about is None:
        return Verdict(False, None, None)
    state = entry_state(about, home)
    if state != OK:
        return Verdict(False, ENTRY_UNUSABLE, about, state)
    return Verdict(False, WRONG_PATH, about, about_path)


# --- the folders an entry keeps at owner tier ---------------------------------

def _links_on(path: str, limit: int = 40) -> list:
    """Every symbolic link met while following `path`, each as where the link
    itself lies (its folder resolved, its own name kept)."""
    found, current = [], "/"
    queue = [part for part in path.split("/") if part]
    while queue and len(found) <= limit:
        part = queue.pop(0)
        if part == ".":
            continue
        if part == "..":
            current = posixpath.dirname(current)
            continue
        candidate = posixpath.join(current, part)
        try:
            target = os.readlink(candidate)
        except OSError:
            current = candidate
            continue
        found.append(candidate)
        queue = [p for p in target.split("/") if p] + queue
        if target.startswith("/"):
            current = "/"
    return found


def lock_dirs(entries, home: str = HOME, *, resolve: bool = False) -> tuple:
    """The folders inside the home that only the owner changes while these
    entries stand: each script's folder, each program's environment, then
    `node_modules` and `package.json` in every folder above one of those (Node
    looks for packages there, and reads the nearest `package.json` for how to
    load the script and where its imports lead) and the home's `bin` (the stock
    shell profile puts it on PATH when it exists).

    As named by default (the backend, which sees paths as people type them);
    with `resolve`, as the container's files really lie, plus the folder a
    linked interpreter leads to and every link on the way there (a link in the
    middle of a chain lies in a folder of its own, and whoever replaces it
    chooses the file that runs). A missing file still locks its folder, so
    nobody prepares a script the owner has already allowed."""
    root = os.path.realpath(home) if resolve else posixpath.normpath(home)
    found, links = set(), set()
    for entry in entries or ():
        for key in ("program", "script"):
            path = entry.get(key) if isinstance(entry, dict) else None
            if not path:
                continue
            full = _entry_abs(path, home)
            folders = [posixpath.dirname(posixpath.normpath(full))]
            if resolve:
                folders = [os.path.realpath(folders[0])]
                place = locate(full, None)
                if place is not None:
                    folders = [place.folder, posixpath.dirname(place.file)]
                links.update(link for link in _links_on(full) if link != root and _under(link, root))
            for folder in folders:
                folder = _env_root(folder) if key == "program" else folder
                if folder != root and _under(folder, root):
                    found.add(folder)
    if not entries:
        return ()
    for folder in list(found):
        above = posixpath.dirname(folder)
        while _under(above, root):
            found.add(above.rstrip("/") + "/node_modules")
            found.add(above.rstrip("/") + "/package.json")
            if above == root:
                break
            above = posixpath.dirname(above)
    found.add(root.rstrip("/") + "/bin")
    return tuple(sorted(found | links))


# --- the list file the container holds ----------------------------------------

def load(path: str = LIST_PATH, home: str = HOME) -> dict:
    """The list the container holds: `{seq, rev, entries, skipped, error}`.

    A missing or unreadable file holds no commands and no revision. An entry a
    save would refuse is dropped, never run."""
    empty = {"seq": 0, "rev": None, "entries": [], "skipped": 0, "error": None}
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return dict(empty, error="missing")
    except (OSError, ValueError):
        return dict(empty, error="unreadable")
    if (not isinstance(data, dict) or not isinstance(data.get("entries"), list)
            or not isinstance(data.get("seq"), int) or isinstance(data.get("seq"), bool)):
        return dict(empty, error="unreadable")
    entries = []
    for item in data["entries"][:MAX_ENTRIES]:
        entry, fault = clean_entry(item, home)
        if fault is None and entry not in entries:
            entries.append(entry)
    return {"seq": data["seq"], "rev": revision(data["entries"]), "entries": entries,
            "skipped": len(data["entries"]) - len(entries), "error": None}


def write(payload, path: str = LIST_PATH) -> dict:
    """Put `{seq, entries}` in the file, read-only, unless it already holds a
    list with a higher `seq` (a save that arrives late). Run as root."""
    if (not isinstance(payload, dict) or not isinstance(payload.get("entries"), list)
            or not isinstance(payload.get("seq"), int) or isinstance(payload.get("seq"), bool)):
        return {"written": False, "reason": "invalid"}
    held = load(path)
    if held["error"] is None and held["seq"] > payload["seq"]:
        return {"written": False, "reason": "newer"}
    body = json.dumps({"seq": payload["seq"], "entries": payload["entries"]}, sort_keys=True)
    temp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(temp, "w") as f:
            f.write(body)
        os.chmod(temp, 0o444)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return {"written": True}


def command(argv, path: str = LIST_PATH, home: str = HOME) -> dict:
    """What the backend runs in the container: `write <json>` puts the list in
    place, `report` only reads. Both answer the list's revision, each entry's
    state and the locked folders as the container sees them."""
    answer = {"supported": True}
    if argv[:1] == ["write"] and len(argv) == 2:
        try:
            payload = json.loads(argv[1])
        except ValueError:
            payload = None
        answer.update(write(payload, path))
    elif argv != ["report"]:
        return {"supported": True, "error": "usage"}
    held = load(path, home)
    answer.update(seq=held["seq"], rev=held["rev"], error=held["error"],
                  states=[entry_state(entry, home) for entry in held["entries"]],
                  locks=list(lock_dirs(held["entries"], home, resolve=True)))
    return answer


if __name__ == "__main__":
    print(json.dumps(command(sys.argv[1:])))
