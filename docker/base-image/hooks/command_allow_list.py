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
import stat as stat_mod
import sys
import time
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


# --- the folders an agent runs scripts from ------------------------------------
#
# trinity-enterprise#1579: a share covers an agent's files except the ones it
# runs. Which those are is read here, from files only the owner changes: the
# scripts the agent's own skills, commands and instructions name, the files
# those instructions import, the paths its program configuration names, and
# the paths its `template.yaml` declares under `runs:`. `run_hold` hands the
# folders to `file_path_policy` (`run_dirs=`). Nothing is stored.
#
# The reading leans one way. Text is not a program, so a word that may name a
# script counts as naming one, and where a script may run in more than one
# folder every one of them is held. A script in a folder the text does not fix
# (`$DIR/tools/run.py`, or `python3 run.py` after `cd "$DIR"`) is held by what
# the text does fix: every folder whose path ends the same way (`tools`), or,
# with no folder fixed, its name wherever it lies, together with the folder of
# every file of that name (`run_dirs_at`). When the folders cannot be worked
# out at all (the text is over the limit or unreadable, the declaration is not
# a plain list, a script's name and folder are both left to run time, one of
# these files is a link to a place other people change) every file in the home
# is held, `RUN_HOME_OPEN` included, so no lock is lost by not knowing.

RUN_KEY = "runs"
RUN_TEMPLATE = "template.yaml"
RUN_TEMPLATE_MAX_BYTES = 1024 * 1024
RUN_SCAN_MAX_FILES = 2000
RUN_SCAN_MAX_BYTES = 8 * 1024 * 1024
RUN_DIRS_MAX = 500
RUN_ENTRIES_MAX = 2000   # scripts and files one agent's text may name
RUN_MOVES_MAX = 32       # folders one text may `cd` to
RUN_LINES_MAX = 10000    # lines that may run something, read in one scan
RUN_WORDS_MAX = 200000   # words of such lines, read in one scan
# However fast or slow the container, one scan stops here and holds every
# file: the file-tool guard has a timeout of its own, far above this.
RUN_SECONDS_MAX = 5.0
RUN_JOIN_MAX = 64 * 1024  # a quoted program text read across lines, at most
RUN_NEST_MAX = 4         # code inside code (`bash -c "eval ..."`) read this deep
# The work of one scan is bounded by what it reads, not by how fast the
# container is: no line, file or listing is taken in whole before a check.
# One line is read as one piece (lines that go on with a trailing `\`, and a
# quoted program text read across lines, are one line); a longer one is not
# read, and every file is held.
RUN_LINE_MAX = 64 * 1024
# Characters the line reader takes in during one scan, every re-reading
# counted (the two readings of a line with quotes, code another command runs,
# each value a variable is given). Past this, every file is held.
RUN_READ_MAX = 4 * 1024 * 1024
RUN_CONFIG_MAX_BYTES = 1024 * 1024   # one program-configuration file
RUN_FRONT_MAX_CHARS = 256 * 1024     # one file's frontmatter
RUN_FRONT_LINES_MAX = 2000           # lines of one file's frontmatter
RUN_FRONT_COMMANDS_MAX = 16          # commands one file's frontmatter names
RUN_LIST_MAX = 20000     # entries of one folder a scan lists
# The folders above each path a scan holds are listed one by one (with the
# `node_modules` and `package.json` in each), which costs about the path's
# length times the folders in it. Summed over every path, past this every
# file is held, before any folder above one of them is listed.
RUN_ABOVE_MAX = 8 * 1024 * 1024
RUN_TEXT_LINES_MAX = 50000   # lines of one file of the agent's text
# A shell line longer than this is read whole rather than first searched for
# a path standing as a command's name (`_RUN_COMMAND_PATH`): that search can
# cost the square of the line's length, the reading only its length. For the
# same reason a shell line counts by the square of its length, divided by
# `_RUN_FILTER_WEIGHT`, toward the next look at the clock.
RUN_FILTER_MAX = 2048
_RUN_FILTER_WEIGHT = 64
# Every so many characters taken in, the scan looks at its clock and its
# other limits again (`_RunText.over`).
RUN_CHECK_EVERY = 64 * 1024
# What `str.splitlines` ends a line at: counted before a text is split, so a
# text of too many lines is never held as a list of them.
_RUN_LINE_ENDS = ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
RUN_IMPORT_DEPTH = 5     # Claude Code follows `@path` imports this deep
# Where an agent's own text lives. All of it is owner tier to change.
RUN_TEXT_DIRS = (".claude/skills", ".claude/commands", ".claude/agents", ".claude/rules")
RUN_INSTRUCTION_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", "GEMINI.md")
RUN_TEXT_FILES = RUN_INSTRUCTION_NAMES + (".gemini/GEMINI.md", ".claude/CLAUDE.md")
# The agent's program configuration: what each runtime starts beside the turn
# (MCP servers, hooks, a status line). Nobody below the owner changes these.
RUN_CONFIG_FILES = (".mcp.json", ".claude/settings.json", ".claude/settings.local.json", ".gemini/settings.json",
                    ".codex/config.toml", ".tmp/codex/config.toml", "opencode.json", "opencode.jsonc",
                    ".opencode/opencode.json", ".opencode/opencode.jsonc")
# Package folders inside them hold other people's documentation, not the agent's text.
RUN_TEXT_SKIP = ("node_modules", ".git", "__pycache__", ".venv", "venv", "site-packages")
RUN_SCRIPT_SUFFIXES = (".py", ".sh", ".bash", ".zsh", ".ksh", ".fish", ".js", ".mjs", ".cjs", ".ts", ".mts",
                       ".cts", ".rb", ".pl", ".php", ".lua", ".ps1", ".r", ".jar")
RUN_IMPORT_SUFFIXES = (".md", ".markdown", ".mdc", ".txt", ".json", ".yaml", ".yml", ".toml")
# What stays open below the owner when the home itself is a run folder: where
# files people send the agent land, and the temp folder. `file_path_policy`
# names the same two (`RUN_HOME_EXEMPT`); a test holds them together.
RUN_HOME_OPEN = ("uploads", ".tmp")

# Why the home is held (`run_hold`'s second answer). The first two say the home
# is a run folder: `RUN_HOME_OPEN` stays open.
RUN_HOME_SCRIPT = "home_script"
RUN_HOME_DECLARED = "home_declared"
# The rest say the folders could not be worked out: everything is held.
RUN_OVER_LIMIT = "over_limit"
RUN_UNREADABLE = "unreadable"
RUN_DECLARATION = "declaration"
RUN_LINKED = "linked"
RUN_UNKNOWN_FOLDER = "unknown_folder"
RUN_GIT_CONFIG = "git_config"
RUN_NOT_KNOWN = (RUN_OVER_LIMIT, RUN_UNREADABLE, RUN_DECLARATION, RUN_LINKED, RUN_UNKNOWN_FOLDER, RUN_GIT_CONFIG)
RUN_CAUSES = (RUN_HOME_SCRIPT, RUN_HOME_DECLARED) + RUN_NOT_KNOWN
_RUN_CAUSE_TEXT = {
    RUN_HOME_SCRIPT: "This agent runs a script that lies directly in its home folder, so every file there counts "
                     "as one it runs; uploads/ and the temp folder stay open.",
    RUN_HOME_DECLARED: "This agent's template.yaml lists its home folder, or a script directly in it, under "
                       "`runs:`, so every file there counts as one it runs; uploads/ and the temp folder stay open.",
    RUN_OVER_LIMIT: "This agent's skills, commands and instructions name more than Trinity reads to work out which "
                    "files it runs, so every file is held until its owner makes them smaller.",
    RUN_UNREADABLE: "Trinity could not read this agent's skills, commands, instructions or configuration to work "
                    "out which files it runs, so every file is held until its owner fixes that.",
    RUN_DECLARATION: "The `runs:` list in this agent's template.yaml is not a plain list of paths inside its home, "
                     "so Trinity cannot tell which files it runs and every file is held until its owner fixes the list.",
    RUN_LINKED: "One of this agent's instruction, skill or configuration files, or a path it runs, is a link "
                "Trinity does not follow, so it cannot tell which files the agent runs and every file is held "
                "until its owner replaces the link.",
    RUN_UNKNOWN_FOLDER: "This agent's skills, commands or instructions run a script from a folder they do not "
                        "name, so Trinity cannot tell which files it runs and every file is held until its owner "
                        "writes the folder out.",
    RUN_GIT_CONFIG: "Trinity cannot read this agent's git configuration (the repository's config, ~/.gitconfig, "
                    "~/.config/git/config, a file they include, or the hooks folder) the way git reads it, or a "
                    "program it names for git to run comes from a folder it does not write out, so every file is "
                    "held until its owner fixes that.",
}


# Where a `git_config` cause came from (`run_scan`'s `git_where`): the file,
# as a path inside the home ("" for one outside it), and the setting, with any
# subsection written as `<name>`. Never a value. abilityai/trinity-enterprise#1770.
RUN_WHERE_FILE_MAX = 160
_RUN_WHERE_SETTING = re.compile(r"[A-Za-z][A-Za-z0-9-]*(?:\.<name>)?\.[A-Za-z][A-Za-z0-9-]*")


def _run_where_text(where) -> str:
    """The sentence that names the file and the setting a `git_config` cause
    stopped at, or "" for a `where` that is not one `run_scan` writes."""
    if not isinstance(where, dict):
        return ""
    path, setting = where.get("file"), where.get("setting")
    if not isinstance(path, str) or not (setting is None or isinstance(setting, str)):
        return ""
    if len(path) > RUN_WHERE_FILE_MAX or not path.isprintable() or "`" in path or path.startswith("/"):
        return ""
    if setting is not None and not _RUN_WHERE_SETTING.fullmatch(setting):
        setting = None   # a section name git takes and the sentence does not
    place = f"`{path}`" if path else "a file outside the agent's home"
    if setting:
        return f" The setting to fix is `{setting}` in {place}."
    return f" The file to fix is {place}."


def run_cause_text(cause, where=None) -> str:
    """One sentence for the person refused: why the home is held. "" for no
    cause; a cause this copy does not know reads as "could not read". For
    `git_config`, `where` (`run_scan`'s `git_where`) adds the file and the
    setting to fix, never the setting's value."""
    if not cause:
        return ""
    text = _RUN_CAUSE_TEXT.get(cause, _RUN_CAUSE_TEXT[RUN_UNREADABLE])
    return text + _run_where_text(where) if cause == RUN_GIT_CONFIG else text


def run_every_file(root: str) -> tuple:
    """The run folders that hold every file of the home at `root`: the answer
    whenever the real ones could not be worked out."""
    root = root.rstrip("/")
    return (root,) + tuple(root + "/" + name for name in RUN_HOME_OPEN)


# abilityai/trinity-enterprise#1967: what only the disk shows about a build or
# test file, for a write below the owner. One walk of the home, shared by the
# agent server and the turn guard. `held` is `file_path_policy.is_code_loader`
# (passed in: this module does not import the path policy).
TOOL_LOADED_SECONDS = 3.0
TOOL_EXECUTABLE = "executable"
TOOL_LINK_TARGET = "link_target"
TOOL_NOT_CHECKED = "not_checked"


def held_link_targets(home: str, held, seconds: Optional[float] = None) -> Optional[tuple]:
    """Where every link in the home whose name is held (`held(name)`) really
    leads, as absolute paths; `.git` is not walked, nor any link followed, nor
    a folder whose name is held (a write in it is refused by that name).
    None when the walk ran out of time or met a folder it could not read: then
    nothing below the owner is written (never open on a guess)."""
    limit = TOOL_LOADED_SECONDS if seconds is None else seconds
    deadline = time.monotonic() + limit
    failed = []
    found = []
    for folder, dirs, files in os.walk(home, onerror=failed.append, followlinks=False):
        if failed or time.monotonic() >= deadline:
            return None
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in dirs + files:
            if held(name):
                path = os.path.join(folder, name)
                if os.path.islink(path):
                    found.append(os.path.realpath(path))
        dirs[:] = [d for d in dirs if not held(d)]
    if failed or time.monotonic() > deadline:
        return None
    return tuple(found)


def tool_loaded_rule(path: str, targets: Optional[tuple]) -> Optional[str]:
    """Why a write below the owner to `path` is held for what the disk shows,
    or None: an existing regular file with an execute bit (an overwrite keeps
    its mode), a file a held-name link leads to or lies under
    (`held_link_targets`), or the walk could not be done (`targets` None)."""
    try:
        found = os.lstat(path)
    except OSError:
        found = None
    if found is not None and stat_mod.S_ISREG(found.st_mode) and found.st_mode & 0o111:
        return TOOL_EXECUTABLE
    if targets is None:
        return TOOL_NOT_CHECKED
    real = os.path.realpath(path)
    for target in targets:
        if real == target or real.startswith(target.rstrip("/") + "/"):
            return TOOL_LINK_TARGET
    return None


_RUN_SPLIT = re.compile(r"[\s`'\"();|&]+")
_RUN_HOME_LEADS = ("~/", "$HOME/", "${HOME}/", "$CLAUDE_PROJECT_DIR/", "${CLAUDE_PROJECT_DIR}/")
# A skill's or a plugin's own folder: under `.claude`, owner tier already.
_RUN_OWN_LEADS = ("$CLAUDE_SKILL_DIR/", "${CLAUDE_SKILL_DIR}/", "$CLAUDE_PLUGIN_ROOT/", "${CLAUDE_PLUGIN_ROOT}/")
# The names that run the script that follows them. `source` and `.` do too,
# but only where a command's name stands (`_run_names`): as words of prose
# they are followed by paths that nothing runs.
_RUN_NAMES = SHELLS + INTERPRETERS + READS_CONFIG_FIRST
# Names that start the program that follows them, a few words on.
_RUN_STARTERS = ("uv", "uvx", "npx", "bunx", "pipx", "poetry", "pdm", "hatch", "rye", "pipenv", "nohup", "exec",
                 "timeout", "nice", "env", "sudo", "xargs", "setsid", "stdbuf")
# After one of these, the next word that is not an option (or a duration, or
# one of `_RUN_SUBCOMMANDS`) is where a command's name stands.
_RUN_COMMAND_STARTERS = _RUN_STARTERS + ("time", "command", "builtin", "doas", "ionice", "chrt", "flock", "watch")
_RUN_SUBCOMMANDS = ("run", "x", "exec", "tool")
# Words before a command's name that leave the name still to come.
_RUN_RESERVED = ("if", "then", "else", "elif", "while", "until", "do", "!", "{", "}", "time")
RUN_TOP_MAX = 20000   # entries at the top of the home one scan lists
# Words that close a block where a command's name may stand.
_RUN_RESERVED_ENDS = ("fi", "done", "esac", "}", "]]", "]")
# Builtins whose words are a test, not a command (`[ -f "$X" ] && ...`).
_RUN_TESTS = ("[", "[[", "test")
# What a shell code block in Markdown is labelled with. An unlabelled block
# often holds a template or a program's output, and is read as prose is.
_RUN_SHELL_FENCES = ("bash", "sh", "shell", "zsh", "ksh", "console", "terminal", "shellsession",
                     "shell-session", "fish")
# A prompt written before a command in a code block (`$ python3 x.py`).
_RUN_PROMPTS = ("$", "%", ">", "\u276f")
# A code line where a path stands as a command's name (`tools/deploy`, `~/x`,
# `"bin/run"`): at the start of the line (past a prompt and assignments), or
# after `;`, `&`, `|`, a parenthesis, a brace, `!`, a backquote, a keyword
# that leaves the command still to come, or a program that starts another and
# its options. Such a line is read even when nothing else in it hints at a run.
_RUN_COMMAND_PATH = re.compile(
    r"(?:^|[;&|(){}!`]|(?<![A-Za-z0-9_.-])(?:then|do|else|elif|if|while|until|time|command|builtin|exec|watch"
    r"|doas|ionice|chrt|flock)(?![A-Za-z0-9_.-]))"
    r"[ \t]*(?:[$%>\u276f][ \t]+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S*[ \t]+)*(?:-\S*[ \t]+(?:[^-\s]\S*[ \t]+)?)*"
    r"[\"']?(?:~|[A-Za-z0-9_.@+-]*/)")
# A command a skill runs before its prompt is sent (`` !`git status` ``), at
# the start of a line or after a space.
_RUN_BANG = re.compile(r"(?:^|(?<=[ \t]))!`([^`]+)`")
# Variables that name the folders a program loads code from.
_RUN_PATH_VARIABLES = ("PYTHONPATH", "NODE_PATH", "PERL5LIB", "RUBYLIB")
# Options whose next word is their value, never the script, by interpreter.
_RUN_VALUE_OPTIONS_BY = {
    "python": ("-X", "-W", "-Q"), "pypy": ("-X", "-W"),
    "node": ("-r", "--require", "--import", "--loader", "--experimental-loader", "--env-file", "-C",
             "--conditions", "--title", "--input-type"),
    "perl": ("-I", "-M", "-m"), "ruby": ("-I", "-r", "-E"),
    "deno": ("--config", "-c", "--import-map", "--env-file", "--cwd"), "bun": ("--cwd", "--config", "-r", "--preload"),
}
_RUN_SHELL_VALUE_OPTIONS = ("-o", "-O", "+o", "+O")
_RUN_VALUE_OPTIONS = ("--with", "--python", "--directory", "--project", "--from", "--config", "--cwd", "--prefix")
# Options of a program that starts another whose next word is their value.
_RUN_LAUNCHER_VALUE_OPTIONS = ("-I", "-n", "-P", "-d", "-L", "-s", "-u", "-g", "-C", "-k", "-c", "-S", "-a")
# Programs whose output is what a file of the home holds: their output run as
# code is that file's.
_RUN_READERS = ("cat", "tac", "head", "tail", "less", "more", "sed", "awk", "gawk", "mawk", "grep", "cut",
                "sort", "uniq", "tr", "jq", "yq", "envsubst", "base64", "xxd", "find", "ls", "xargs", "tee",
                "dd", "strings", "column", "paste", "join", "nl", "fold", "rev")
_RUN_AFTER = 6   # how many words after such a name its script may be
# A line worth reading word by word: a name that runs a script as a whole word,
# a `cd`, a path with a script suffix, a path anchored at the home or at `./`,
# a variable, or an import.
_RUN_HINT = re.compile(
    r"\./|~/|\$|@|(?<![A-Za-z0-9_.-])(?:cd|pushd|source|eval|"
    + "|".join(re.escape(name) for name in _RUN_NAMES + _RUN_STARTERS)
    + r")[0-9.]*(?![A-Za-z0-9_-])|(?i:"
    + "|".join(re.escape(suffix) for suffix in RUN_SCRIPT_SUFFIXES) + r")(?![A-Za-z0-9_])")
# What stands for text the scan cannot see: a variable, a placeholder, a glob.
_RUN_PLACEHOLDER = re.compile(r"[$<>{}\[\]*?\\]")
# Parentheses with what they hold, two levels deep; unclosed, to the end.
_RUN_PAREN = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)?"
# What the shell or a placeholder fills in (`_run_mask`): a variable with what
# its braces hold, a command's output (`$(...)`, `<(...)`, a backquoted
# command), a filled-in name (`<x>`, `{x}`, `[x]`), an escape, and every other
# character the shell reads specially. What is left is plain file-name text;
# `*` and `?` are globs, kept in a name and never a fixed folder.
_RUN_FILLED = re.compile(
    r"\$\{(?:[^{}]|\{[^{}]*\})*\}?|[$<>]" + _RUN_PAREN
    + r"|\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])?|`[^`]*`?|<[^<>]*>|\{[^{}]*\}|\[[^\[\]]*\]|\\.?"
    + r"|[(){}\[\]<>|&;!\"'`]")
# A command a word runs to fill itself in: `$(...)`, `<(...)`, `>(...)`, and
# in code a backquoted command.
_RUN_INNER = re.compile(r"[$<>]" + _RUN_PAREN + r"|`[^`]*`?")
# `${NAME:-value}`, `${NAME-value}`, `${NAME:=value}`, `${NAME=value}`: the
# value the text gives when nothing else does.
_RUN_DEFAULT = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*|[0-9]+):?([-=])([^{}$`]+)\}")
# One word of a line as bash reads it (`_run_shell_words`). Quotes join what
# they hold; a variable and a command's output stay in the word they are in.
# A filled-in name may hold a `|` of choices (`<a|b>`, `[a|b]`); an array's
# value (`NAME=(...)`) is part of the assignment.
_RUN_WORD_TEXT = (r"""(?:\\.|[^\s`();|&"'$<>\\]+|"(?:[^"\\]|\\.)*"|'[^']*'|\$\{(?:[^{}]|\{[^{}]*\})*\}?|[$<>]"""
                  + _RUN_PAREN + r"""|(?<==)""" + _RUN_PAREN + r"""|<[A-Za-z][^<>()\n]*>|<[^<>\s()]*>|\[[A-Za-z-][^\[\]()\n]*\]|\[[^\[\]\s()]*\]|[$<>\\]|["']""")
_RUN_TOKENS = re.compile("(?P<w>" + _RUN_WORD_TEXT + r")+)|(?P<s>[;|&]+|[()])|(?P<t>`)|\s+")
_RUN_CODE_TOKENS = re.compile("(?P<w>" + _RUN_WORD_TEXT + r"|`[^`]*`?)+)|(?P<s>[;|&]+|[()])|\s+")
# A redirection (`2>&1`, `> out.txt`, `{fd}<`): its target is no command.
_RUN_REDIRECT = re.compile(r"(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[0-9]*)(?:&>>?|<<<|<<-?|>>|<>|[<>]&?)(?:[0-9]+-?|-)?(.*)",
                           re.DOTALL)
# A heredoc: the lines up to its closing word are the command's input.
_RUN_HEREDOC = re.compile(r"""<<-?[ \t]*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1""")
# Stand-ins in a list of words: a command ends (`;`, `|`, `&`, and in code
# `(` and `)`), and, outside code, a backquote (Markdown's inline code).
_RUN_SEP = "\n;"
_RUN_CLOSE = "\n)"   # a command ends at `)` (a case pattern before it is no command)
_RUN_OPEN = "\n("    # a command ends at `(` too, and a subshell starts
_RUN_TICK = "\n`"
_RUN_DURATION = re.compile(r"[0-9.]+[smhd]?")
_RUN_FILLED_NAME = re.compile(r"<[A-Za-z][^<>]*>")   # `<name>`: filled in, not a redirection
# How a run folder the text does not fix is passed on (`run_hold`): every path
# under the home's root that is, or lies under, one that ends in the parts
# after `RUN_ANYWHERE` (`<root>/**/tools/*`: a folder named `tools`, anywhere;
# `<root>/**/run.py`: a file of that name, anywhere), or that starts with the
# parts after `RUN_AT_TOP` (`<root>/./*.py`). Each part may hold `*` and `?`.
# Neither marker is in a path `posixpath.normpath` or `os.path.realpath` gives.
RUN_ANYWHERE = "/**/"
_RUN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RUN_VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
_RUN_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)
RUN_AT_TOP = "/./"
_RUN_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_RUN_JOINED = re.compile(r"[,=:]")
_RUN_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_RUN_KEY_LINE = re.compile(r"""(?:{0}|"{0}"|'{0}')[ \t]*:""".format(RUN_KEY))
_RUN_KEY_NESTED = re.compile(r"""[ \t]+["']?{0}["']?[ \t]*:""".format(RUN_KEY))
_RUN_KEY_TOKEN = re.compile(r"""(?<![A-Za-z0-9_-])["']?{0}["']?[ \t]*:""".format(RUN_KEY))
_RUN_KEY_WORD = re.compile(r"(?<![A-Za-z0-9_-]){0}(?![A-Za-z0-9_-])".format(RUN_KEY))
_RUN_NOT_FIXED = (None, False, False)


def _run_word(word: str) -> str:
    """A word of the text without the emphasis and punctuation around it.
    Leading stars are emphasis only when the word closes them too, or when
    what follows them is a plain word; before a `/`, a `.` or a script's
    name they are a glob. A bracket the word does not open (or close) is
    the sentence's."""
    stars = len(word) - len(word.lstrip("*"))
    if stars:
        rest = word[stars:]
        core = rest.rstrip(",:;!?.")
        if (word.rstrip(",:;!?.").endswith("*") or not rest
                or (rest[0].isalnum() and "/" not in rest and not core.lower().endswith(RUN_SCRIPT_SUFFIXES))):
            word = rest
    word = word if not word.strip(".") else word.rstrip(",:;!?.*")
    for opener, closer in ("()", "[]", "{}") if any(ch.isalnum() for ch in word) else ():
        while word.endswith(closer) and word.count(closer) > word.count(opener):
            word = word[:-1].rstrip(",:;!?.")
        while word.startswith(opener) and word.count(opener) > word.count(closer):
            word = word[1:]
    return word


def _run_unquote(word: str) -> str:
    """A word without its quotes, as a path is read."""
    return word.replace('"', "").replace("'", "")


def _run_outer(word: str) -> str:
    """A quoted word as the code it holds: one layer of quotes off."""
    if len(word) > 1 and word[0] in "'\"" and word.count(word[0]) > 1:
        return word[1:word.rindex(word[0])]
    return word


def _run_quoted_spans(word: str) -> str:
    """`word` with what single quotes hold (outside double quotes) replaced
    by `_`, same length: the shell fills nothing in there."""
    out, quote, i = list(word), "", 0
    while i < len(word):
        ch = word[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                out[i] = "_"
        elif ch == "\\":
            out[i:i + 2] = "_" * len(out[i:i + 2])   # an escaped character is text
            i += 1
        elif ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote == '"' else '"'
        i += 1
    return "".join(out)


def _run_open_quote(line: str, quote: str = "") -> str:
    """The quote opened in this command line (or carried into it, `quote`)
    that stays open at its end ("" for none): a program text that runs on
    over several lines. A comment is not read."""
    return _run_quote_scan(line, quote)[0]


def _run_comment_at(line: str) -> int:
    """Where this command line's comment starts, or -1."""
    return _run_quote_scan(line)[1]


_RUN_QUOTE_PARTS = re.compile(r"""'[^']*'?|"(?:[^"\\]|\\.)*"?|\\.?|(?:(?<=[ \t])|^)#|[^'"\\#]+|#""", re.DOTALL)
_RUN_DOUBLE_REST = re.compile(r'(?:[^"\\]|\\.)*"', re.DOTALL)


def _run_quote_scan(line: str, quote: str = ""):
    """(the quote open at the end or "", where a comment starts or -1) for
    one command line, which may start inside `quote`."""
    at = 0
    if quote == "'":
        close = line.find("'")
        if close < 0:
            return "'", -1
        at = close + 1
    elif quote == '"':
        rest = _RUN_DOUBLE_REST.match(line)
        if not rest:
            return '"', -1
        at = rest.end()
    for m in _RUN_QUOTE_PARTS.finditer(line, at):
        part = m.group()
        if part == "#" and (m.start() == 0 or line[m.start() - 1] in " \t"):
            return "", m.start()
        if part[0] == "'" and (len(part) == 1 or part[-1] != "'"):
            return "'", -1
        if part[0] == '"' and (len(part) == 1 or not part.endswith('"') or part.endswith('\\"')
                               and not _RUN_DOUBLE_REST.fullmatch(part[1:])):
            return '"', -1
    return "", -1


def _run_mask(word: str) -> str:
    """`word` with everything the shell or a placeholder fills in
    (`_RUN_FILLED`) replaced by NUL, same length."""
    return _RUN_FILLED.sub(lambda m: "\x00" * len(m.group()), word)


def _run_literal(word: str) -> bool:
    """Is `word` plain text the shell runs as written (no variable, output,
    placeholder, quoting or glob)?"""
    return not _RUN_FILLED.search(word) and "*" not in word and "?" not in word


def _run_shell_words(line: str, code: bool) -> list:
    """The words of one line as bash reads them, quotes kept. `_RUN_SEP`
    stands where a command ends. In code a word that starts with `#` starts
    a comment, which is not a command. Outside code, Markdown's backquote is
    `_RUN_TICK` and ends the word, and parentheses end it too."""
    words = []
    for m in (_RUN_CODE_TOKENS if code else _RUN_TOKENS).finditer(line):
        if m.group("w"):
            if code and m.group("w").startswith("#"):
                break
            words.append(m.group("w"))
        elif m.group("s") and (code or m.group("s")[0] in ";|&"):
            if m.group("s") == ")":
                words.append(_RUN_CLOSE)
            elif m.group("s") == "(":
                words.append(_RUN_OPEN)
            elif words and words[-1] != _RUN_SEP:
                words.append(_RUN_SEP)
        elif not code and m.group("t"):
            words.append(_RUN_TICK)
    return words


def _run_joined(word: str, plain: str) -> list:
    """The parts of `word` between `,`, `=` and `:` that nothing fills in
    (`plain` is its `_run_mask`)."""
    parts, start = [], 0
    for at, ch in enumerate(plain):
        if ch in ",=:":
            parts.append(word[start:at])
            start = at + 1
    return parts + [word[start:]]


def _run_inner(word: str, code: bool) -> list:
    """The commands `word` (quotes kept) runs to fill itself in
    (`_RUN_INNER`); nothing inside single quotes."""
    found, plain = [], _run_quoted_spans(word) if ("'" in word or "\\" in word) else word
    for m in _RUN_INNER.finditer(plain):
        text = word[m.start():m.end()]
        if text[0] == "`":
            if code:
                found.append(text.strip("`"))
        elif not text[2:].startswith("("):   # `$((...))` is arithmetic
            found.append(text[2:-1] if text.endswith(")") else text[2:])
    return found


def _run_own_output(command: str):
    """What `command` prints, when that is not a file of the home: None when
    it may be; else the words it echoes (each a path the caller reads). Each
    of its commands (`a || b`) is a program named in full, not an
    interpreter or one of `_RUN_READERS`, with only plain words, options and
    addresses after it, or `echo` with the words it prints."""
    echoed, part = [], []
    for word in _run_shell_words(command, True) + [_RUN_SEP]:
        if word not in (_RUN_SEP, _RUN_CLOSE, _RUN_OPEN):
            part.append(_run_unquote(word))
            continue
        if not part:
            continue
        program, rest = part[0], part[1:]
        part = []
        if program in ("echo", "printf"):
            echoed.extend(word for word in rest if not word.startswith("-"))
            continue
        if (not _run_literal(program) or "/" in program or program in _RUN_READERS
                or name_class(program) in ("interpreter", CONFIG_FIRST)):
            return None
        if not all(_run_literal(word) and (word.startswith("-") or "://" in word or (
                "/" not in word and not word.lower().endswith(RUN_SCRIPT_SUFFIXES))) for word in rest):
            return None
    return echoed


_RUN_CLASSES: dict = {}


def _run_class(word: str) -> Optional[str]:
    """`name_class` of a word's last part, remembered (a text repeats its
    words; the table stays small)."""
    base = word[word.rfind("/") + 1:]
    if base in _RUN_CLASSES:
        return _RUN_CLASSES[base]
    kind = name_class(base)
    if len(_RUN_CLASSES) < 4096:
        _RUN_CLASSES[base] = kind
    return kind


def _run_rel(word: str, home: str):
    """`(rel, anchored)` for a word that may name a path in the home: the
    path after the home's own lead, or the word as written; None for a word
    that names nothing there."""
    root = home.rstrip("/")
    for lead in _RUN_HOME_LEADS + (root + "/",):
        if word.startswith(lead):
            return word[len(lead):], True
    if word.startswith(("/", "~", "@")):
        return None
    return word, False


def _run_tail(rel: str) -> str:
    """The fixed end of a folder below one the text does not fix. A `..` at
    its start leads out of that folder into another unknown one, so it falls
    away; "" says nothing about the folder is fixed."""
    path = posixpath.normpath(rel) if rel else "."
    while path == ".." or path.startswith("../"):
        path = path[3:] or "."
    return "" if path == "." else path


def _run_name_glob(name: str) -> str:
    """The part of a name nothing fills in, as a glob: what follows the last
    place the shell or a placeholder fills (a variable may hold a slash, so
    what comes before it may be a folder). `*` and `?` stay as they are."""
    cut = _run_mask(name).rfind("\x00") + 1
    if cut:
        name = "*" + name[cut:]
    return re.sub(r"\*+", "*", name)


def _run_unfixed(rel: str, *, folder: bool = False):
    """For a path whose first folder is not fixed text: `(tail, name)`, the
    fixed folders after the last one that is filled in (`_run_tail`) and the
    last part as a glob (`_run_name_glob`). A slash inside what is filled in
    divides nothing. For a `folder`, the last part is in the tail."""
    masked = _run_mask(rel)
    parts, start = [], 0
    for at, ch in enumerate(masked + "/"):
        if ch == "/":
            if at > start:
                parts.append((rel[start:at], masked[start:at]))
            start = at + 1
    name = ""
    if not folder and parts:
        name, parts = parts[-1][0], parts[:-1]
    last = max((i for i, (_, mask) in enumerate(parts) if "\x00" in mask or "*" in mask or "?" in mask),
               default=-1)
    return _run_tail("/".join(part for part, _ in parts[last + 1:])), _run_name_glob(name) if name else ""


def _run_glob_rx(glob: str):
    """A glob of one path part (`*`, `?`) as a regex for `match`; the policy
    module has `fnmatch`, this one keeps its imports. Built as `fnmatch`
    builds it: each `*` before more fixed text takes the first place that
    text fits and is not tried again, so one match costs about the name's
    length times the glob's, however many `*` the glob has."""
    def fixed(part):
        return "".join("." if ch == "?" else re.escape(ch) for ch in part)
    parts = glob.split("*")
    if len(parts) == 1:
        return re.compile(fixed(glob) + r"\Z", re.DOTALL)
    middle = "".join("(?>.*?" + fixed(part) + ")" for part in parts[1:-1])
    return re.compile(fixed(parts[0]) + middle + ".*" + fixed(parts[-1]) + r"\Z", re.DOTALL)


def _run_path(word: str, home: str):
    """What a word names: `(path inside the home, whole, anchored)`; None for
    a word that names nothing in the home; `(None, False, anchored)` for a
    path whose first folder is not fixed text (a variable, a placeholder, a
    step out of an unknown folder). `whole` is False when something filled in
    comes later in the word: the path is then the fixed folder before it.
    `anchored` says the word named the home itself (`~/`, `$HOME/`, the
    home's own path), so no folder a `cd` named applies. A relative path may
    start with `..`: where it leads depends on the folder it is read in."""
    if (not word or "://" in word or _RUN_CONTROL.search(word) or word.startswith(_RUN_OWN_LEADS)
            or word + "/" in _RUN_HOME_LEADS):
        return None
    found = _run_rel(word, home)
    if found is None:
        return None
    rel, anchored = found
    whole = True
    masked = _run_mask(rel)
    odd = next((i for i, ch in enumerate(masked) if ch in "\x00*?"), -1)
    if odd >= 0:
        cut = rel.rfind("/", 0, odd)
        if cut < 1:
            return (None, False, anchored)
        rel, whole = rel[:cut], False
    path = posixpath.normpath(rel) if rel else "."
    if path == ".":
        # The folder itself, or (`./run_<x>.sh`) a name in it not fixed.
        return None if whole else (None, False, anchored)
    if anchored and (path == ".." or path.startswith("../")):
        return None   # out of the home
    return path, whole, anchored   # a relative path may still start with `..`


def _run_top(home: str):
    """`[(name, is a file)]` for the top of the home; None when it holds more
    than `RUN_TOP_MAX` entries (listing them is not bounded), False when it
    cannot be listed."""
    found = []
    try:
        with os.scandir(home) as listing:
            for entry in listing:
                if len(found) >= RUN_TOP_MAX:
                    return None
                try:
                    found.append((entry.name, entry.is_file()))
                except OSError:
                    found.append((entry.name, False))
    except OSError:
        return False
    return found


class _RunText:
    """What the agent's text has named so far, across every file read."""

    def __init__(self, home: str):
        self.home = home.rstrip("/")
        self.entries, self.files, self.imports = set(), set(), []
        # Where the text does not fix a script's folder: folders by how their
        # path ends, names anywhere, names at the top of the home.
        self.tails, self.names, self.top = set(), set(), set()
        self.in_home, self.error = False, None
        self.lines = self.words = self.read = 0
        self.checked = 0   # `read` when the limits were last looked at
        self.started = os.times()[4]
        self._is_file = {}
        self._top = None

    def over(self) -> bool:
        if not self.error and (len(self.entries) + len(self.files) + len(self.tails) + len(self.names)
                               + len(self.top) > RUN_ENTRIES_MAX or os.times()[4] - self.started >= RUN_SECONDS_MAX):
            self.error = RUN_OVER_LIMIT
        return bool(self.error)

    def spend(self, text: str) -> bool:
        """Count `text` (never longer than a line) as taken in by the line
        reader: True, and the reading stops, once the scan is past
        `RUN_READ_MAX` or another limit, or has an answer of not known
        already."""
        self.read += len(text)
        if not self.error and self.read > RUN_READ_MAX:
            self.error = RUN_OVER_LIMIT
        if self.read - self.checked >= RUN_CHECK_EVERY:
            self.checked = self.read
            self.over()
        return bool(self.error)

    def lines_of(self, text: str):
        """`text.splitlines()`, or None (and the reading stops) for a text of
        more than `RUN_TEXT_LINES_MAX` lines."""
        # `\r\n` is one line end, as `str.splitlines` reads it.
        if sum(text.count(end) for end in _RUN_LINE_ENDS) - text.count("\r\n") > RUN_TEXT_LINES_MAX:
            self.error = self.error or RUN_OVER_LIMIT
            return None
        return text.splitlines()

    def hold_top(self, glob: str) -> None:
        """A glob directly in the home (`*.py`): a script there makes the home
        a run folder; otherwise nobody below the owner creates one."""
        if self._top is None:
            top = _run_top(self.home)
            if top is None:
                self._top = []
                self.error = self.error or RUN_OVER_LIMIT
            elif top is False:
                self._top = []
                self.error = self.error or RUN_UNREADABLE
            else:
                self._top = [name for name, is_file in top if is_file]
        rx = _run_glob_rx(glob)
        if any(rx.match(name) for name in self._top):
            self.in_home = True
        else:
            self.top.add(glob)

    def is_file(self, name: str) -> bool:
        known = self._is_file.get(name)
        if known is None:
            known = self._is_file[name] = os.path.isfile(self.home + "/" + name)
        return known

    def hold(self, name: str) -> None:
        """A name directly in the home: a script there makes the home a run
        folder; otherwise nobody below the owner creates it."""
        if self.is_file(name):
            self.in_home = True
        else:
            self.files.add(name)


def _run_names(text: str, state: _RunText, *, base: str = "", config: bool = False, code: bool = False) -> None:
    """Add what one text names to `state`.

    A script is a path with a script suffix, wherever it stands; the path that
    follows an interpreter, a shell or a program that starts another (past
    their options and the options' values); a path written `./x`; a module
    started by name (`python3 -m name`). Where a command's name stands (in a
    shell code block, in the program configuration, after `exec`, `nohup` and
    the like, in code `bash -c` or `eval` runs, in what `$(...)` runs) that
    name is one too, and so is what `source` or `.` reads. A path with
    something filled in after a fixed folder names "some script in that
    folder" (`<folder>/*`). A relative path is read in the home and in every
    folder the text has moved to with `cd` or `pushd` before it. In the
    program configuration (`config`) every path is a script's. In the agent's
    text a word `@path` is an import, read in `base` (the text's own folder)
    and in the home. `code` says every line is a command line (the commands
    the program configuration names).

    Where the text does not fix a script's folder (something filled in first,
    or a `cd` to such a folder) the script is held by what it does fix
    (`_RunText.tails`, `names`, `top`). A run with nothing fixed at all (its
    word, or the code it runs, is filled in entirely) ends the reading
    (`state.error`)."""
    home = state.home
    text = text.removeprefix("\ufeff")
    # Where a relative path may be read, besides the home: `moves`, folders
    # the text names; `leads`, folders a `cd` goes somewhere under; `tails`,
    # folders a `cd` goes to that end in these parts ("": any folder);
    # `deep`, somewhere under a folder that ends in these parts.
    moves, leads, tails, deep = [], [], [], []

    def readings(path, anchored, own=False):
        """Where a path may lie: as written, and in every folder moved to.
        Not out of the home, and not under `.claude` (owner tier already)."""
        # Once a `cd` may lead to any folder (`tails` holds ""), what a named
        # folder adds is held already, by name or by how the folder ends.
        found = [path] if anchored or "" in tails else [path] + [posixpath.normpath(known + "/" + path) for known in moves]
        return [reading for reading in found
                if reading not in (".", "..") and not reading.startswith("../")
                and (own or not _under(reading, ".claude"))]

    def unknown(tail, name):
        """A script in a folder ending in `tail` ("": any folder) named `name`."""
        if tail:
            state.tails.add(tail)
        elif name.replace("*", "").replace("?", ""):
            state.names.add(name)
        else:
            state.error = state.error or RUN_UNKNOWN_FOLDER

    def elsewhere(path, whole):
        """The other places a relative `path` may be, after a `cd` to a
        folder the text does not fix. Not `whole`: some script under `path`."""
        rest = path if not whole else posixpath.dirname(path)
        name = posixpath.basename(path) if whole else ""
        stepped = rest == ".." or rest.startswith("../")
        for lead in leads:
            state.entries.add((None, lead + "/*"))
        for tail in deep:
            state.tails.add(tail)
        for tail in tails + ([""] if stepped and (leads or deep) and "" not in tails else []):
            unknown(_run_tail(posixpath.join(tail, rest) if rest else tail), name)

    def place(word, depth, sourced=False, command=False):
        """`word` stands where a script does (`command`: where a command's
        name does)."""
        found = _run_path(word, home)
        if found is not None and found[0] is not None:
            script(found, word, sure=True, strict=True, sourced=sourced)
            if command and found[1]:
                for reading in readings(found[0], found[2]):
                    state.entries.add((reading, None))   # a program: its environment too (`.venv/bin/x`)
        elif found is not None:
            somewhere(word, depth, sourced=sourced, command=command)

    def somewhere(word, depth=0, sourced=False, command=False):
        """A script word whose first folder is not fixed text. A variable
        alone is each value this text gives it (`NAME=value`, `for NAME in`),
        and a default (`${NAME:-value}`) is its value. Where a command's name
        stands, a value is a command line of its own."""
        found = _run_rel(word, home)
        if found is None:
            return
        rel = found[0]
        if depth < 3 and _RUN_DEFAULT.search(word):
            given = _RUN_DEFAULT.sub(lambda m: m.group(3), word)
            nested(given, depth + 1) if command else place(given, depth + 1, sourced)
            return
        alone = _RUN_VARIABLE.fullmatch(rel)
        if alone and depth < 3 and assigned().get(alone.group(1)):
            for value in assigned()[alone.group(1)]:
                if state.spend(value):
                    return
                nested(value, depth + 1) if command else place(value, depth + 1, sourced)
            return
        if "/" not in rel.strip("/") and "\x00" not in _run_mask(rel):
            # A glob alone (`*.py`): in the folder the text is in.
            state.hold_top(rel.strip("/"))
            if not found[1]:
                for known in moves:
                    state.entries.add((None, known + "/*"))
                elsewhere(rel.strip("/"), True)
            return
        unknown(*_run_unfixed(rel))

    def script(found, raw, *, sure, strict, sourced=False):
        """`found` from `_run_path`; `sure` says the word stands where a script
        does; `strict` that the words are whole (see `read`). A `sourced`
        hidden file directly in the home is held as that file alone."""
        path, whole, anchored = found
        if path is None:
            if strict and (sure or (raw.lower().endswith(RUN_SCRIPT_SUFFIXES) and not raw.startswith("*"))):
                somewhere(raw, sourced=sourced)
            return
        for reading in readings(path, anchored):
            if whole and "/" not in reading:
                if sourced and reading.startswith("."):
                    state.files.add(reading)
                else:
                    state.hold(reading)
            else:
                state.entries.add((None, reading if whole else reading + "/*"))
        if not anchored:
            elsewhere(path, whole)
            if (sure and whole and "/" not in path and path.lower().endswith(RUN_SCRIPT_SUFFIXES)
                    and not state.is_file(path)):
                state.names.add(path)   # run from whichever folder the turn is in

    def add(places, place_):
        if place_ not in places:
            places.append(place_)

    def move(word):
        if len(moves) + len(leads) + len(tails) + len(deep) > RUN_MOVES_MAX:
            add(tails, "")   # too many to follow: from here on, any folder
            return
        if word == "-":
            add(tails, "")   # back where the shell was before
            return
        if word.startswith("/") and not word.startswith(home + "/"):
            return   # out of the home
        found = _run_path(word, home)
        if found is None:
            return   # the home itself, or a folder under `.claude`
        path, whole, anchored = found
        if path is None:
            add(tails, _run_unfixed(_run_rel(word, home)[0], folder=True)[0])
            return
        stepped = path == ".." or path.startswith("../")
        for reading in readings(path, anchored, own=True):
            add(moves if whole else leads, reading)
        if anchored:
            return
        for tail in list(tails):
            joined = _run_tail(posixpath.join(tail, path))
            add(tails if whole or not joined else deep, joined)
        if stepped and (leads or deep):
            add(tails, "")

    def nested(code_text, depth, strict=True):
        """Code a line hands on to run (`bash -c`, `eval`, `$(...)`), read as
        a command line of its own; deeper than `RUN_NEST_MAX`, not read, and
        every file is held. Not `strict`: a command written as a quoted
        argument, which may run anywhere or nowhere: what it names is held,
        and it never says what runs is not known."""
        if depth > RUN_NEST_MAX:
            if strict:
                state.error = state.error or RUN_UNKNOWN_FOLDER
            return
        if state.spend(code_text):
            return
        read(_run_shell_words(code_text, True), strict, code=True, depth=depth)

    def output_run(quoted, depth):
        """`quoted` (a word, quotes kept) is run as code, or read by `source`:
        what it is filled in with must be fixed."""
        code_text = _run_outer(quoted)
        inner = _run_inner(code_text, True)
        printed = _run_own_output(inner[0]) if inner and _RUN_INNER.fullmatch(code_text) else None
        if printed is not None:
            for word in printed:   # `$(command -v uv || echo "$HOME/.local/bin/uv")`
                nested(word, depth + 1) if (" " in word or "\t" in word) else place(word, depth)
            return   # otherwise what a named program prints (`eval "$(ssh-agent -s)"`)
        if not _run_mask(_run_unquote(code_text)).replace("\x00", "").strip():
            state.error = state.error or RUN_UNKNOWN_FOLDER

    def path_variable(name, value):
        """`PYTHONPATH=src` and the like: each folder is one code is loaded from."""
        for part in value.split(":"):
            if not part or _RUN_VARIABLE.fullmatch(part) and _RUN_VARIABLE.fullmatch(part).group(1) == name:
                continue   # the variable's own value, from the environment
            found = _run_path(part, home)
            if found is None:
                continue
            if found[0] is not None:
                for reading in readings(found[0], found[2]):
                    state.files.add(reading)
            else:
                unknown(_run_unfixed(_run_rel(part, home)[0], folder=True)[0], "")

    def read(words, strict, code=False, depth=0):
        """One reading of a line. `strict` is False for the reading that cuts
        words at quotes: a piece of a quoted word adds what it names, and only
        a whole word can say that what runs is not fixed. `code` says the
        line is a command line (a shell code block, the program
        configuration, code another command runs)."""
        going, after, first, module = False, 0, False, False
        command = code            # this word is where a command's name stands
        launched = False          # a program that starts another was named
        value = None              # the option before this word, in a script's place
        then = None               # what the next word is: "shell" or "code" to run, "source"
        shell_, comment, inline, evaled, at = False, False, False, None, 0
        start, cd_start = True, False   # this word begins a command; the `cd` being read did
        opted = False                   # the word before was an option of a program that starts another
        testing, target, ticked = None, False, False   # inside `[[ ... ]]`; a redirection's target is next
        interpreter_values = ()
        opened_inline = False   # the program that runs the next word was named inside inline code
        last = None             # that program's word as written
        opened = 0              # parentheses opened in these words and not closed
        seq = words + [_RUN_SEP]
        for i, raw in enumerate(seq):
            if raw == _RUN_OPEN:
                opened, raw = opened + 1, _RUN_SEP
            elif raw == _RUN_CLOSE:
                opened, raw = max(opened - 1, 0), _RUN_SEP
            if raw == _RUN_SEP:
                if testing:
                    continue   # `||` and parentheses inside a test
                start = True
                if evaled is not None:
                    if evaled:
                        nested(" ".join(evaled), depth + 1)
                    evaled = None
                going, after, first, module, value, launched, then = False, 0, False, False, None, False, None
                opted = target = False
                command = code and not comment
                continue
            if raw == _RUN_TICK:
                if inline and first and opened_inline:
                    first, after, value, module = False, 0, None, False   # the inline code that ran it ends
                elif not inline and first and strict and not opened_inline and seq[i - 1:i] == [last]:
                    # `python3 `cat .current``: a command right in the script's
                    # place is its output, as the shell reads a backquote.
                    span, closed = [], False
                    for item in seq[i + 1:]:
                        if item == _RUN_TICK:
                            closed = True
                            break
                        span.append(item)
                    head = _run_unquote(span[0]) if span else ""
                    if (closed and len(span) > 1 and not head.startswith("-") and "/" not in head
                            and not head.lower().endswith(RUN_SCRIPT_SUFFIXES)):
                        state.error = state.error or RUN_UNKNOWN_FOLDER
                inline, ticked = not inline, not inline
                continue
            quoted, raw = raw, _run_unquote(raw)
            labelled = not code and quoted.rstrip("*").endswith((":", ","))
            was_ticked, ticked = ticked, False
            state.words += 1
            if state.words > RUN_WORDS_MAX:
                state.error = state.error or RUN_OVER_LIMIT
            if state.error or (not state.words % 256 and state.over()):
                return
            at += 1
            word = _run_word(raw)
            if not word:
                continue
            began, start = start, False
            if evaled is not None:
                evaled.append(quoted)
                if len(evaled) == 1 and strict:
                    output_run(quoted, depth)
            if strict and ("$(" in quoted or "<(" in quoted or ">(" in quoted or (code and "`" in quoted)):
                for inner in _run_inner(quoted, code):
                    nested(inner, depth + 1)
            if testing:
                if word == testing:
                    testing = None
                continue   # a test's words run nothing
            if strict and command and code and depth == 0 and at == 1 and word in _RUN_PROMPTS:
                continue   # a prompt; the command follows
            if strict and (command or first or launched):
                redirect = _RUN_REDIRECT.fullmatch(word)
                fed = word.lstrip("0123456789")
                if first and fed.startswith("<") and not fed.startswith("<<"):
                    redirect = None   # `python3 < x.py`: what it reads is the script
                if target or (redirect and not word.startswith(("<(", ">(")) and not _RUN_FILLED_NAME.match(word)):
                    target = bool(redirect) and not redirect.group(1) and not target
                    continue   # a redirection and its target: no command, no script
            if strict and then:
                pending, then = then, None
                if pending == "shell":
                    nested(_run_outer(quoted), depth + 1)
                    continue
                if pending == "source":
                    if _RUN_INNER.fullmatch(word):
                        output_run(quoted, depth)
                    else:
                        place(word, depth, sourced=True)
                    continue
                output_run(quoted, depth)   # code another interpreter runs
            if not any(ch.isalnum() or ch in "$*?~./<{[`" for ch in word):
                continue   # punctuation of the sentence
            if strict and not comment and (command or (not code and word in ("eval", "exec") and (began or was_ticked)
                                                       and "$" in seq[i + 1])
                                           or (not code and at == 1 and quoted.startswith('"$') and not labelled)):
                if word.startswith("#"):
                    comment, command = True, False
                elif _RUN_ASSIGN.fullmatch(word) or word in _RUN_RESERVED or (
                        launched and (word.startswith("-") or _RUN_DURATION.fullmatch(word) or opted
                                      or word in _RUN_SUBCOMMANDS)):
                    # The command's name is still to come (an option's value, too).
                    opted = launched and word in _RUN_VALUE_OPTIONS + _RUN_LAUNCHER_VALUE_OPTIONS
                elif word in _RUN_TESTS:
                    command, testing = False, "]]" if word == "[[" else "]"
                    continue
                elif (code and seq[i + 1] == _RUN_CLOSE and not (opened and seq[i - 1] != _RUN_OPEN)
                      and not (_run_literal(word) and ("/" in word or word.startswith("~")
                                                       or word.lower().endswith(RUN_SCRIPT_SUFFIXES)))):
                    # A case pattern (`a|b)`, `(a)`): the command follows it. A
                    # subshell's last command (`(cd x && y)`) and a path are no pattern.
                    continue
                else:
                    command = False
                    if word == "eval":
                        evaled = []
                        continue
                    if word.startswith("!`"):
                        continue   # Claude Code runs what it holds (read above); its output is text
                    if word in _RUN_RESERVED_ENDS:
                        continue
                    if word in ("source", ".") and code:
                        then = "source"
                        continue
                    if posixpath.basename(word) in _RUN_COMMAND_STARTERS:
                        command = launched = True
                    elif not _run_literal(word):
                        if _RUN_INNER.fullmatch(word):
                            output_run(quoted, depth)
                        else:
                            place(word, depth, command=True)
                    elif ("/" in word or word.startswith("~")) and _run_class(word) is None:
                        place(word, depth, command=True)   # a path written as the command's name
            if strict and _RUN_ASSIGN.fullmatch(word):
                pair = _RUN_ASSIGN.fullmatch(word)
                if pair.group(1) in _RUN_PATH_VARIABLES:
                    path_variable(pair.group(1), pair.group(2))
            if word.isalnum() and not (going or module or first) and word not in ("cd", "pushd") \
                    and _run_class(word) is None:
                after = max(after - 1, 0)   # a plain word: no branch below reads it
                continue
            if going:
                going = False
                if word.startswith("-") and word != "-":
                    if not word.strip("-LPe@"):
                        going = True   # an option of `cd`; the folder follows
                        continue
                    # Not a folder (prose: "`cd`-ing"): an ordinary word.
                elif strict and (code or inline or word == "-" or "/" in word
                                 or word.startswith((".", "~", "$", "<", "{"))
                                 or (cd_start and seq[i + 1] == _RUN_SEP)):
                    move(word)
                    continue
                elif strict:
                    continue   # "cd into the folder": prose, not a move
            if word in ("cd", "pushd"):
                going, after, first, cd_start = True, 0, False, began
                continue
            if word.startswith("-") and len(word) > 1:
                # A flag. Its value may be a script (`--config=tools/x.py`);
                # `-c` and `-e` take code, `-m` a module's name.
                for part in _RUN_JOINED.split(word)[1:]:
                    found = _run_path(part, home)
                    if found and part.lower().endswith(RUN_SCRIPT_SUFFIXES):
                        script(found, part, sure=False, strict=strict)
                if first and word in ("-c", "-e", "--eval"):
                    after, first = 0, False
                    then = "shell" if shell_ else "code"
                    continue
                module = (first or launched) and word == "-m"
                value = word if first and not module and "=" not in word else None
                continue
            if module:
                module, after, first = False, 0, False
                name = word.split(".", 1)[0]
                if not name or "/" in name:
                    continue
                if not _run_literal(name):
                    if strict:
                        unknown("", _run_name_glob(name))
                        unknown("", _run_name_glob(name) + ".py")
                    continue
                for reading in readings(name, False):
                    state.files.add(reading)
                    if "/" in reading:
                        state.entries.add((None, reading + ".py"))
                    else:
                        state.hold(reading + ".py")
                elsewhere(name, True)
                elsewhere(name + ".py", True)
                continue
            if first and value in _RUN_VALUE_OPTIONS + interpreter_values:
                value = None
                continue   # the option's value; the script's place is still open
            kind = _run_class(word) if not labelled else None   # "python3, node": a list
            if kind and word == "R" and not code:
                kind = None   # the letter, in a sentence
            if kind in ("interpreter", CONFIG_FIRST):
                found = _run_path(word, home) if "/" in word else None
                if found and found[0] and found[1]:
                    for reading in readings(found[0], found[2]):
                        state.entries.add((reading, None))
                after, first, value, opened_inline, last = _RUN_AFTER, True, None, inline, quoted
                bare = re.sub(r"[0-9.]+$", "", posixpath.basename(word))
                shell_ = bare in SHELLS
                interpreter_values = _RUN_SHELL_VALUE_OPTIONS if shell_ else _RUN_VALUE_OPTIONS_BY.get(bare, ())
                continue
            if kind == "launcher" and posixpath.basename(word) in _RUN_STARTERS:
                after, first, launched = _RUN_AFTER, False, True
                # The program it starts follows (in prose, only where a command begins).
                command = command or (strict and not comment and (code or began or was_ticked))
                continue
            if not config and word.startswith("@") and len(word) > 1:
                found = _run_path(word[1:], home)
                if found and found[0] and found[1] and ("/" in found[0] or found[0].lower().endswith(RUN_IMPORT_SUFFIXES)):
                    named = [found[0]] if found[2] else [posixpath.normpath(posixpath.join(base, found[0])), found[0]]
                    for reading in named:
                        if reading != ".." and not reading.startswith("../") and reading != ".":
                            state.imports.append(reading)
                            if not _under(reading, ".claude"):
                                state.files.add(reading)
                continue
            if "://" in word:
                first, after = False, max(after - 1, 0)
                continue
            if strict and not (first or after) and (" " in word or "\t" in word):
                head = word.split(None, 1)[0]
                if (head in ("cd", "pushd", "source", "eval", "exec") or head in _RUN_RESERVED
                        or name_class(posixpath.basename(head)) is not None):
                    nested(_run_outer(quoted), depth + 1, strict=False)   # a command written as one quoted string
                    after = max(after - 1, 0)
                    continue
            scriptish = (word.lower().endswith(RUN_SCRIPT_SUFFIXES) or "/" in word or not _run_literal(word))
            plain = _run_mask(word)   # a `=` the shell fills in joins nothing
            joined = "=" in plain or "," in plain or ":" in plain
            for part in ([word] if "=" not in plain else []) + (_run_joined(word, plain) if joined else []):
                if not (config or "/" in part or (first and part is word)
                        or part.lower().endswith(RUN_SCRIPT_SUFFIXES)):
                    continue   # no branch below reads it
                found = _run_path(part, home)
                if not found:
                    continue
                suffixed = part.lower().endswith(RUN_SCRIPT_SUFFIXES)
                slashed = "/" in (found[0] or part)
                # `./tools/deploy` is a program; `./docs/guide.md` is a file.
                started = (part.startswith("./") and not part.endswith("/")
                           and not _RUN_EXTENSION.search(posixpath.basename(part)) and (code or inline or config))
                if suffixed or started or (after and slashed) or (config and slashed):
                    # A few words after a program that runs another, or `./x`, in
                    # code; in prose only the word right after such a program
                    # stands where a script does (`./$NAME` there is a folder named).
                    script(found, part, sure=((bool(after) or started) and code) or (first and part is word),
                           strict=strict)
                    after = 0
                elif first and part is word:
                    # The plain word after an interpreter: a script or a
                    # folder of that name in the home (`python3 app`). In a
                    # sentence ("bash tools") a plain word is the sentence's.
                    if found[0] is None:
                        if strict:
                            somewhere(part)
                    elif not (code or inline or config) and _run_literal(part) and "/" not in part:
                        pass
                    else:
                        for reading in readings(found[0], False):
                            if "/" in reading:
                                state.entries.add((None, reading))
                            else:
                                state.hold(reading)
                        if not found[2]:
                            elsewhere(found[0], True)
                elif config and found[0] and found[1] and _RUN_EXTENSION.search(found[0]):
                    state.files.add(found[0])
            # After an option, this word may have been its value: the script's
            # place stays open while the word does not look like one.
            keep = first and ((value is not None and not scriptish) or word in _RUN_SUBCOMMANDS)
            first, value = keep, None
            after = max(after - 1, 0) if not keep else after

    lines, fenced = [], []
    fence, shell_fence, heredoc, joins, open_quote = None, False, None, 0, ""
    # The last line, in pieces while it may still go on, and its length.
    last, size = None, 0

    def closed():
        """The last line made whole, before another is added."""
        if last is not None and len(last) > 1:
            lines[-1] = "".join(last)

    split = state.lines_of(text)
    if split is None:
        return
    taken = 0
    for line in split:
        taken += len(line) + 64
        if len(line) > RUN_LINE_MAX:
            state.error = state.error or RUN_OVER_LIMIT
        if state.error or (taken >= RUN_CHECK_EVERY and state.over()):
            return
        if taken >= RUN_CHECK_EVERY:
            taken = 0
        if last is not None and last[-1].endswith("\\"):
            size += len(line)
            if size > RUN_LINE_MAX:
                state.error = state.error or RUN_OVER_LIMIT
                return
            last[-1] = last[-1][:-1]
            last.append(" " + line)   # a line that goes on
            if fenced[-1]:
                open_quote = _run_open_quote(line, open_quote)
            continue
        if (last is not None and fenced[-1] and joins and open_quote
                and line.lstrip(" \t>")[:3] not in ("```", "~~~") and size < RUN_JOIN_MAX):
            size += len(line) + 1
            if size > RUN_LINE_MAX:
                state.error = state.error or RUN_OVER_LIMIT
                return
            last.append("\n" + line)   # a quoted program text that runs on
            open_quote = _run_open_quote(line, open_quote)
            joins -= 1
            continue
        open_quote = ""
        mark = line.lstrip(" \t>")[:3]
        in_code = code or (fence is not None and shell_fence)
        if heredoc is not None:
            if line.strip() == heredoc[0]:
                heredoc = None
            else:
                closed()
                lines.append(line)
                last, size = [line], len(line)
                fenced.append(heredoc[1])   # a command's input: code only for a shell
                continue
        if mark in ("```", "~~~"):
            rest = line.lstrip(" \t>")
            if fence is None and rest.count(mark) == 1:
                fence = mark
                shell_fence = rest.lstrip("`~").strip().split(" ")[0].lower() in _RUN_SHELL_FENCES
                in_code = False
            elif fence == mark and rest.strip() == rest.strip()[0] * len(rest.strip()):
                fence, in_code = None, False
        closed()
        lines.append(line)
        last, size = [line], len(line)
        fenced.append(in_code)
        joins = 200
        open_quote = _run_open_quote(line) if in_code else ""
        found = _RUN_HEREDOC.search(line) if fence is None or in_code else None
        if found:
            # A here-doc: its lines are the command's input, code when a shell
            # reads it. Outside code, only a line that starts with a shell.
            head = _run_unquote(line.split(None, 1)[0]) if line.split() else ""
            shell_ = re.sub(r"[0-9.]+$", "", posixpath.basename(head)) in SHELLS
            if in_code or shell_:
                heredoc = (found.group(2), shell_)
    closed()
    values = []

    def assigned():
        """What this text assigns to each variable, read once when needed."""
        if not values:
            found = {}
            for line, in_code in zip(lines, fenced):
                if "=" not in line and " in " not in line:
                    continue
                if state.spend(line):
                    break
                words = [_run_unquote(word) for word in _run_shell_words(line, in_code)
                         if word not in (_RUN_SEP, _RUN_CLOSE, _RUN_OPEN, _RUN_TICK)]
                for i, word in enumerate(words):
                    pair = _RUN_ASSIGN.fullmatch(word)
                    if pair:
                        found.setdefault(pair.group(1), []).append(pair.group(2))
                    elif word == "for" and words[i + 2:i + 3] == ["in"] and _RUN_NAME.fullmatch(words[i + 1]):
                        for value_ in words[i + 3:]:
                            if value_ == "do":
                                break
                            found.setdefault(words[i + 1], []).append(value_)
                for m in _RUN_DEFAULT.finditer(line):
                    if m.group(2) == "=":
                        found.setdefault(m.group(1), []).append(m.group(3))
            values.append(found)
        return values[0]
    taken = 0
    for line, in_code in zip(lines, fenced):
        taken += len(line) + 64   # a line not read is still looked at
        if in_code:
            taken += len(line) ** 2 // _RUN_FILTER_WEIGHT
        if taken >= RUN_CHECK_EVERY:
            taken = 0
            if state.over():
                return
        bang = not in_code and "!`" in line
        if (not config and not _RUN_HINT.search(line)
                and not (in_code and (len(line) > RUN_FILTER_MAX or _RUN_COMMAND_PATH.search(line)))
                and not bang):
            continue
        state.lines += 1
        if state.lines > RUN_LINES_MAX:
            state.error = state.error or RUN_OVER_LIMIT
            return
        if ('"' in line or "'" in line) and not state.spend(line):
            read([word for word in _RUN_SPLIT.split(line) if word], False)
        if state.spend(line):
            return
        cut = _run_comment_at(line) if in_code and "#" in line else -1
        read(_run_shell_words(line if cut < 0 else line[:cut], in_code), True, code=in_code)
        if cut >= 0:
            read(_run_shell_words(line[cut:], False), True)   # a comment is read as prose is
        for found in _RUN_BANG.finditer(line) if bang else ():
            nested(found.group(1), 1)   # run before the prompt is sent
        if state.over():
            return


def _run_config_lines(node, lines, commands, key=None) -> None:
    """The strings one program-configuration value holds (`lines`), and the
    command lines among them (`commands`): a `command` with its `args`, a
    string under a key that names a command, a command a permission allows."""
    stack = [(node, key)]
    while stack:
        node, key = stack.pop()
        if isinstance(node, str):
            (commands if key in _RUN_CONFIG_COMMANDS else lines).extend(node.splitlines())
        elif isinstance(node, list):
            stack.extend((item, key) for item in node)
        elif isinstance(node, dict):
            for name, item in node.items():
                if name == "extraKnownMarketplaces" and isinstance(item, dict):
                    for market in item.values():
                        source = market.get("source") if isinstance(market, dict) else None
                        if isinstance(source, dict) and source.get("source") in _RUN_REMOTE_SOURCES:
                            continue   # fetched from elsewhere: no folder of the home
                        stack.append((market, name))
                    continue
                if name == "permissions" and isinstance(item, dict):
                    for rule in [rule for rules in item.values() if isinstance(rules, list) for rule in rules]:
                        if isinstance(rule, str) and rule.startswith("Bash(") and rule.endswith(")"):
                            commands.append(rule[5:-1].rsplit(":*", 1)[0])   # a command the agent may run
                    continue
                stack.append((item, name))
            command, args = node.get("command"), node.get("args")
            words = (command if isinstance(command, list) else [command]) + (args if isinstance(args, list) else [])
            if len(words) > 1 and all(isinstance(word, str) for word in words):
                commands.append(" ".join("'" + word + "'" if " " in word and "'" not in word else word
                                         for word in words))


# Keys whose string value is a command line a program runs.
_RUN_CONFIG_COMMANDS = ("command", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper")
# The kinds of marketplace that are fetched rather than read from a folder of
# the home.
_RUN_REMOTE_SOURCES = ("github", "git", "url", "npm", "pip")


def _run_config(raw: str, state: _RunText) -> None:
    """Add what one program-configuration file names to `state`. JSON is read
    as JSON, each string on its own and each `command` with its `args` as one
    command line, past what names plugins or a fetched marketplace; a
    permission counts only for a command it allows. Anything else line by
    line."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, (dict, list)):
        _run_names(raw, state, config=True)
        return
    lines, commands = [], []
    _run_config_lines(data, lines, commands)
    _run_names("\n".join(lines), state, config=True)
    _run_names("\n".join(commands), state, config=True, code=True)


# A key of a skill's, an agent's or a command's frontmatter whose value is a
# command line (a hook's `command`, an MCP server's `command`), and its words.
_RUN_FRONT_COMMAND = re.compile(r"""(?:^|(?<=[\s{,]))["']?command["']?[ \t]*:(?:[ \t]+|$)""")
_RUN_FRONT_ARGS = re.compile(r"""(?:^|(?<=[\s{,]))["']?args["']?[ \t]*:(?:[ \t]+|$)""")


def _run_front_value(rest: str, flow: bool) -> str:
    """One YAML value as the text it holds: a quoted string unquoted, a plain
    one as written."""
    rest = rest.strip()
    if rest[:1] in ("'", '"'):
        quote, i, out = rest[0], 1, []
        while i < len(rest):
            ch = rest[i]
            if quote == "'" and rest.startswith("''", i):
                out.append("'")
                i += 2
                continue
            if quote == '"' and ch == "\\" and i + 1 < len(rest):
                out.append(rest[i + 1])
                i += 2
                continue
            if ch == quote:
                after = rest[i + 1:].lstrip()
                if not after or (flow and after[0] in ",}"):
                    return "".join(out)
                break   # text goes on after the quote: not one YAML string
            out.append(ch)
            i += 1
        return rest   # read as the shell would read it
    return rest.strip()   # in a flow mapping a `,` or `}` after it is punctuation the reading drops


def _run_front_block(body, at: int, indent: int) -> list:
    """The lines after `at` indented deeper than `indent` (a block scalar or
    a block list)."""
    found = []
    for line in body[at + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        found.append(line.strip())
    return found


def _run_front_args(body, at: int, indent: int) -> list:
    """The `args` beside the `command` on line `at`: in the same flow
    mapping, or a key at the same indent in the same block."""
    line = body[at]
    found = _RUN_FRONT_ARGS.search(line, 0)
    if found and "{" in line[:found.start()]:
        rest = line[found.end():]
        inner = rest[rest.find("[") + 1:rest.find("]")] if "[" in rest and "]" in rest else ""
        return [_run_front_value(part, True) for part in inner.split(",") if part.strip()]
    lo = at
    while lo > 0 and body[lo - 1].strip() and len(body[lo - 1]) - len(body[lo - 1].lstrip()) >= indent:
        lo -= 1
    for j in range(lo, len(body)):
        other = body[j]
        if j > at and other.strip() and len(other) - len(other.lstrip()) < indent:
            break
        found = _RUN_FRONT_ARGS.match(other.lstrip()) if len(other) - len(other.lstrip()) == indent else None
        if not found:
            continue
        rest = other.lstrip()[found.end():].strip()
        if rest.startswith("["):
            inner = rest[1:rest.rfind("]")] if "]" in rest else rest[1:]
            return [_run_front_value(part, True) for part in inner.split(",") if part.strip()]
        if not rest:
            return [_run_front_value(item[1:], False) for item in _run_front_block(body, j, indent)
                    if item.startswith("-")]
        return [_run_front_value(rest, False)]
    return []


def _run_frontmatter(text: str):
    """The command lines a skill's, an agent's or a command's frontmatter
    names: each `command` (a hook's, an MCP server's) with its `args`. None
    when the frontmatter is longer than `RUN_FRONT_MAX_CHARS` or
    `RUN_FRONT_LINES_MAX`, or names more than `RUN_FRONT_COMMANDS_MAX`
    commands: not read."""
    lines = text.removeprefix("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    end, chars = None, 0
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
        chars += len(lines[i]) + 1
        if chars > RUN_FRONT_MAX_CHARS or i > RUN_FRONT_LINES_MAX:
            return None
    if end is None:
        return []
    if sum(len(_RUN_FRONT_COMMAND.findall(line)) for line in lines[1:end]) > RUN_FRONT_COMMANDS_MAX:
        return None
    body = [_yaml_comment_cut(line).rstrip() for line in lines[1:end]]
    commands = []
    for at, line in enumerate(body):
        for found in _RUN_FRONT_COMMAND.finditer(line):
            flow = "{" in line[:found.start()]
            rest = line[found.end():]
            indent = len(line) - len(line.lstrip()) if not flow else -1
            key = line.lstrip()
            if key.startswith("- "):
                indent += 2   # the key of a list item's mapping
            if not rest.strip() or rest.strip()[:1] in ("|", ">"):
                value = " ".join(_run_front_block(body, at, max(indent, 0)))
            else:
                value = _run_front_value(rest, flow)
            if value:
                args = _run_front_args(body, at, indent) if indent >= 0 else _run_front_args(body, at, 0)
                commands.append(" ".join([value] + ["'" + arg + "'" if " " in arg and "'" not in arg else arg
                                                    for arg in args if arg]))
    return commands


def _run_own(path: str, root: str, real_root: str) -> bool:
    """Does `path`, one of the agent's own files, lie where its name says, or
    link to another place only the owner changes (an instruction file, or
    `.claude`)? What the scan reads must be what the owner wrote."""
    real = os.path.realpath(path)
    if real == real_root + path[len(root):]:
        return True
    if not real.startswith(real_root + "/"):
        return False
    rel = real[len(real_root) + 1:]
    return _under(rel, ".claude") or posixpath.basename(rel) in RUN_INSTRUCTION_NAMES


def _run_read(path: str, limit: int):
    """(bytes, error) for a regular file, at most `limit` + 1 bytes of it;
    (None, None) when nothing has that name. Anything else there (a folder, a
    pipe) is not text and not nothing: unreadable."""
    try:
        os.lstat(path)
        if not os.path.isfile(path):
            return None, (None if not os.path.lexists(os.path.realpath(path)) else RUN_UNREADABLE)
        with open(path, "rb") as f:
            return f.read(limit + 1), None
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except OSError:
        return None, RUN_UNREADABLE


def _run_files(home: str, max_files: int):
    """(files, error): where the agent's own text and its program
    configuration lie, each as `(path, is configuration)`."""
    root, real_root = home.rstrip("/"), os.path.realpath(home)
    files = [(root + "/" + rel, False) for rel in RUN_TEXT_FILES] + [(root + "/" + rel, True) for rel in RUN_CONFIG_FILES]
    seen, listed = set(), 0
    stack = [root + "/" + rel for rel in RUN_TEXT_DIRS]
    while stack:
        folder = stack.pop()
        if not _run_own(folder, root, real_root):
            return None, RUN_LINKED
        real = os.path.realpath(folder)
        if real in seen:
            continue   # a link back into what was read
        seen.add(real)
        names = []
        try:
            with os.scandir(folder) as listing:
                for entry in listing:
                    listed += 1
                    if listed > 20 * max_files:
                        return None, RUN_OVER_LIMIT
                    names.append(entry.name)
        except FileNotFoundError:
            continue
        except OSError:
            return None, RUN_UNREADABLE
        for name in sorted(names):
            path = folder + "/" + name
            if os.path.isdir(path):
                if name not in RUN_TEXT_SKIP:
                    stack.append(path)
            elif name.lower().endswith(".md"):
                files.append((path, False))
    return files, None


def _yaml_comment_cut(line: str) -> str:
    """A line without its ` # comment` (a `#` inside quotes is text)."""
    if "#" not in line:
        return line
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _yaml_plain(raw: str) -> Optional[str]:
    """One plain or quoted YAML string with no escapes, or None."""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        inner = value[1:-1]
        return None if (value[0] in inner or "\\" in inner) else inner
    if not value or value[0] in "'\"[]{}&*!|>%@`#?:,-" or ": " in value or value.endswith(":"):
        return None
    return value


def _yaml_top_is_plain(lines) -> bool:
    """Is this a block mapping written from the first column, one document,
    with no key form a line-by-line reading would miss?"""
    content = [line for line in lines if line.strip() and not line.startswith("%")]
    if content and content[0].strip() == "---":
        content = content[1:]
    for i, line in enumerate(content):
        if line.startswith(("?", "<<", "---", "...", "*", "&", "!")):
            return False
        if i == 0 and line[0] in " \t{[":
            return False
    return True


def _yaml_key_may_hide(lines) -> bool:
    """Could a key be spelled with an escape (`"r\\u0075ns"`)? Only a
    double-quoted key can, at the first column or anywhere in a flow mapping."""
    content = [line for line in lines if line.strip() and line.strip() != "---"]
    flow = bool(content) and content[0].lstrip()[:1] in "{["
    return any("\\" in line and (flow or line.startswith('"')) for line in content)


def declared_runs(text: str, home: str = HOME):
    """(paths, readable): what a `template.yaml` lists under its top-level
    `runs:` key, as paths inside the home (`""` is the home itself). Read
    without a YAML library (the hooks run with none): a flow list on the key's
    line, or a block list under it, in a block mapping written from the first
    column. Any other place the key's name stands as a key (a flow mapping, a
    second document, an indented or tagged or merged top level), anything else
    under the key (no value at all included: `runs: []` is the empty list), or
    an entry that is not a plain path inside the home is not readable, and the
    caller holds every file. A key of that name inside another block is not
    this one."""
    lines = [_yaml_comment_cut(line).rstrip() for line in text.removeprefix("\ufeff").splitlines()]
    if _yaml_key_may_hide(lines):
        return [], False
    if not any(_RUN_KEY_WORD.search(line) for line in lines):
        return [], True
    tokens = sum(len(_RUN_KEY_TOKEN.findall(line)) for line in lines)
    keys = [i for i, line in enumerate(lines) if _RUN_KEY_LINE.match(line)]
    nested = sum(1 for line in lines if _RUN_KEY_NESTED.match(line))
    if len(keys) > 1 or tokens != len(keys) + nested or not _yaml_top_is_plain(lines):
        return [], False
    if not keys:
        return [], True
    at = keys[0]
    raw = lines[at].split(":", 1)[1].strip()
    items = []
    if raw.startswith("["):
        inner = raw[1:-1]
        if not raw.endswith("]") or any(ch in inner for ch in "[]{}"):
            return [], False
        parts = [part.strip() for part in inner.split(",")]
        if parts and parts[-1] == "":
            parts.pop()
        items = parts
    elif raw == "":
        for body in lines[at + 1:]:
            if not body.strip():
                continue
            entry = re.match(r"[ \t]*-(?:[ \t]+(.*))?$", body)
            if entry:
                items.append(entry.group(1) or "")
            elif body[0] in " \t":
                return [], False   # a mapping, or a value that runs on
            else:
                break
        if not items:
            return [], False   # the key with no value (null) is no list; `runs: []` declares none
    else:
        return [], False
    root = home.rstrip("/")
    paths = []
    for item in items:
        value = _yaml_plain(item)
        if value is None:
            return [], False
        if value == "~" or value == root:
            value = "."
        elif value.startswith("~/"):
            value = value[2:]
        elif value.startswith(root + "/"):
            value = value[len(root) + 1:]
        path = posixpath.normpath(value) if value else ""
        if (not path or path == ".." or path.startswith(("/", "~", "../"))
                or _RUN_PLACEHOLDER.search(path) or _RUN_CONTROL.search(path)):
            return [], False
        path = "" if path == "." else path
        if path not in paths:
            paths.append(path)
    return paths, True


# Git reads its configuration from the repository's `config` (and a linked
# worktree's `config.worktree`) and these in the home, and from every file they
# include (abilityai/trinity-enterprise#1770): `.config/git/config` is
# `$XDG_CONFIG_HOME/git/config`, which `startup.sh` moves under `.tmp/opencode`
# for an OpenCode agent. Each is the owner's by name; a file one includes, and
# a folder or program any of them names for the platform's git calls to run,
# is another file the agent runs.
RUN_GIT_GLOBALS = (".gitconfig", ".config/git/config", ".tmp/opencode/config/git/config")
RUN_GIT_INCLUDE_DEPTH = 10   # git follows includes this deep and refuses a deeper one
RUN_GIT_CONFIGS_MAX = 32     # configuration files one scan reads, included ones counted
RUN_GIT_HOOKS_MAX = 64       # entries of one hooks folder a scan lists
RUN_GIT_HOOK_BYTES = 64 * 1024   # a hook read for the configuration file it names
RUN_GIT_LINES_MAX = RUN_TEXT_LINES_MAX   # lines of git configuration one scan reads, every file counted
RUN_GIT_PIECES_MAX = 256 * 1024          # pieces of quoted or escaped values one scan reads
RUN_GIT_USERS_MAX = 32       # `~user/` names one scan looks up
# Git's own reading of a configuration file (`config.c`): its white space
# inside a line is space, tab and a carriage return not before a line end; a
# line ends at `\n` only. Anything git refuses, the reader does not guess at.
_RUN_GIT_SPACE = re.compile(r"[ \t\r]*")
_RUN_GIT_BLANK = re.compile(r"[ \t]*")   # between a key and its `=`
_RUN_GIT_NAME = re.compile(r"[A-Za-z0-9.-]*")
_RUN_GIT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_RUN_GIT_SUB = re.compile(r'((?:[^"\\]|\\.)*)"')
_RUN_GIT_UNESCAPE = re.compile(r"\\(.)")
_RUN_GIT_PIECE = re.compile(r'[^"\\#; \t\r]+|[ \t\r]+|.')
_RUN_GIT_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}
# Git up to 2.45 turns each white space character inside an unquoted value
# into a space; later git keeps it. Both readings are held.
_RUN_GIT_OLD_SPACE = str.maketrans("\t\r", "  ")
_RUN_GIT_BOOLS = ("", "true", "false", "yes", "no", "on", "off", "1", "0")
# `~user/...` as a shell, or git reading a path, expands it.
_RUN_GIT_TILDE = re.compile(r"(?<![^\s;&|()=:'\"])~([A-Za-z0-9._-]+)(/[^\s;&|()'\"]*)?")
# The pre-commit framework's own hook: the configuration file it reads.
_RUN_PRE_COMMIT = re.compile(r"--config[= ]['\"]?([^\s)'\"]+)")   # on its `hook-impl` line


# Git's own spelling of the settings the reader names in a refusal; the reader
# compares them in lower case.
_RUN_GIT_SPELLING = {name.lower(): name for name in (
    "includeIf", "hooksPath", "sshCommand", "askPass", "gitProxy", "alternateRefsCommand", "defaultKeyCommand",
    "insteadOf", "pushInsteadOf", "pushurl", "uploadpack", "receivepack", "fsmonitor")}


def _run_git_setting(section: str, sub: str | None, key: str) -> str:
    """The setting as a refusal names it: no subsection, no value."""
    spell = _RUN_GIT_SPELLING.get
    return ".".join([spell(section, section)] + (["<name>"] if sub is not None else []) + [spell(key, key)])


def _run_git_end(rx: "re.Pattern[str]", line: str, pos: int) -> int:
    """Where `rx` (one that matches nothing as well) stops matching from `pos`."""
    match = rx.match(line, pos)
    return match.end() if match else pos


def _run_git_value(line: str, at: int, lines: list[str], count: list[int]) -> tuple[tuple[str, ...] | None, int]:
    """(readings, next line) of the value that starts in `line` after its
    `=`: quotes and escapes taken out, a comment cut, a line ending in `\\`
    joined to the next, white space at either end dropped. The readings are
    git's before and after 2.46, one when they agree. None for a value git
    refuses (an escape it does not know, a quote left open) or past a limit."""
    if '"' not in line and "\\" not in line:
        cut = min([i for i in (line.find("#"), line.find(";")) if i >= 0] or [len(line)])
        value = line[:cut].strip(" \t\r")
        older = value.translate(_RUN_GIT_OLD_SPACE)
        return ((value,) if older == value else (older, value)), at
    old: list[str] = []
    new: list[str] = []
    space = ""
    quoted, i, joined = False, 0, len(line)
    while True:
        if i >= len(line):
            break
        piece = _RUN_GIT_PIECE.match(line, i)
        if piece is None:   # never: `.` takes any one character
            return None, at
        text, i = piece.group(), piece.end()
        count[1] += 1
        if count[1] > RUN_GIT_PIECES_MAX:
            return None, at
        first = text[0]
        if first in " \t\r":
            if quoted:
                old.append(text)
                new.append(text)
            elif old:
                space += text
            continue
        if first in "#;" and not quoted:
            break
        if space:
            old.append(space.translate(_RUN_GIT_OLD_SPACE))
            new.append(space)
            space = ""
        if first == "\\":
            if i >= len(line):   # the value goes on on the next line
                if at >= len(lines):
                    break
                line, i, at = lines[at], 0, at + 1
                joined += len(line)
                if joined > RUN_JOIN_MAX:
                    return None, at
                continue
            escaped = _RUN_GIT_ESCAPES.get(line[i])
            if escaped is None:
                return None, at
            i += 1
            old.append(escaped)
            new.append(escaped)
        elif first == '"':
            quoted = not quoted
        else:
            old.append(text)
            new.append(text)
    if quoted:
        return None, at
    older, value = "".join(old), "".join(new)
    return ((value,) if older == value else (older, value)), at


def _run_git_entries(text: str, count: list[int]) -> list[tuple[str, str | None, str, tuple[str, ...]]] | None:
    """`(section, subsection, key, readings)` of one configuration file, the
    section and key in lower case as git compares them, each reading cut at a
    NUL as git uses it. None for a file git refuses, one the reader cannot read
    as git does, or one past a limit: the scan's answer is then not known."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    count[0] += text.count("\n")
    if count[0] > RUN_GIT_LINES_MAX:
        return None
    lines = text.split("\n")
    if max(map(len, lines)) > RUN_LINE_MAX:
        return None
    found: list[tuple[str, str | None, str, tuple[str, ...]]] = []
    section, at = "", 0
    sub: str | None = None
    while at < len(lines):
        line, pos = lines[at], 0
        at += 1
        while True:   # one line may hold several headers, then one key
            pos = _run_git_end(_RUN_GIT_SPACE, line, pos)
            if pos >= len(line) or line[pos] in "#;":
                break
            if line[pos] == "[":
                start = pos + 1
                pos = _run_git_end(_RUN_GIT_NAME, line, start)
                name = line[start:pos]
                if pos >= len(line):
                    return None
                base, dot, rest = name.lower().partition(".")
                if line[pos] == "]":
                    if not name:
                        return None
                    section, sub, pos = base, (rest if dot else None), pos + 1
                    continue
                if line[pos] not in " \t\r":
                    return None
                pos = _run_git_end(_RUN_GIT_SPACE, line, pos)
                quoted = _RUN_GIT_SUB.match(line, pos + 1) if line[pos:pos + 1] == '"' else None
                if quoted is None or line[quoted.end():quoted.end() + 1] != "]":
                    return None
                section = base
                sub = (rest + "." if dot else "") + _RUN_GIT_UNESCAPE.sub(r"\1", quoted.group(1))
                pos = quoted.end() + 1
                continue
            key = _RUN_GIT_KEY.match(line, pos)
            if key is None:
                return None
            pos = _run_git_end(_RUN_GIT_BLANK, line, key.end())
            readings: tuple[str, ...] = ("",)
            if pos < len(line):
                if line[pos] != "=":
                    return None
                value, at = _run_git_value(line[pos + 1:], at, lines, count)
                if value is None:
                    return None
                readings = value
            found.append((section, sub, key.group().lower(), tuple(dict.fromkeys(
                each.split("\0", 1)[0] for each in readings))))
            break
    return found


def _run_git_program(section: str, sub: str | None, key: str, value: str) -> str | None:
    """The command line a platform git call can run for this setting, or None.
    Those calls (status, add, commit, fetch, pull, push, merge, rebase, reset,
    stash, clone, `credential fill`) run no alias, editor, pager, diff or
    merge tool, and show no content diff: what only those run is not read."""
    if section == "remote" and key in ("url", "pushurl") and value.startswith("ext::"):
        return value[5:]
    if section == "url" and (sub or "").startswith("ext::") and key in ("insteadof", "pushinsteadof"):
        return (sub or "")[5:]
    if section == "credential" and key == "helper":
        if value.startswith("!"):
            return value[1:]
        first = value.split(None, 1)[0] if value.split() else ""
        return value if "/" in first else None
    if section == "core" and key == "fsmonitor":
        return None if value.lower() in _RUN_GIT_BOOLS else value
    if (section, key) in (("core", "sshcommand"), ("core", "askpass"), ("core", "gitproxy"),
                          ("core", "alternaterefscommand"), ("gpg", "program"), ("gpg", "defaultkeycommand")):
        return value
    if sub is not None and (section, key) in (("filter", "clean"), ("filter", "smudge"), ("filter", "process"),
                                              ("merge", "driver"), ("remote", "uploadpack"),
                                              ("remote", "receivepack")):
        return value
    return None


def _run_git_user(name: str, users: dict[str, str | None]) -> str | None:
    """The home folder `~name` stands for, None for a user nobody knows; a
    scan past `RUN_GIT_USERS_MAX` names answers "" (not known)."""
    if name not in users:
        if len(users) >= RUN_GIT_USERS_MAX:
            return ""
        try:
            import pwd
            users[name] = pwd.getpwnam(name).pw_dir.rstrip("/") or "/"
        except (ImportError, KeyError):
            users[name] = None
    return users[name]


def _run_git_path(value: str, base: str, root: str, users: dict[str, str | None]) -> str | None:
    """A path git reads from a configuration value, as git opens it (not
    normalised: the system follows a link before a `..`): `~/` is the home,
    `~user/` that user's home, a relative path lies under `base`. None for a
    value naming no path here; "" for one the reader cannot place."""
    if not value or value.startswith("%("):
        return None
    if value.startswith("~"):
        name, slash, rest = value[1:].partition("/")
        home = _run_git_user(name, users) if name else root
        if not home:
            return ""
        value = home + slash + rest
    return value if value.startswith("/") else base + "/" + value


def _run_git_local(url: str, root: str) -> str | None:
    """The folder a remote URL names when it is a path on this machine (git
    pushes there by running that repository's own receive hooks), or None."""
    if url.startswith("file://"):
        url = url[7:]
    elif "://" in url or (":" in url and "/" not in url.split(":", 1)[0]):
        return None   # a URL, or `host:path`
    if not url:
        return None
    return posixpath.normpath(root + url[1:] if url.startswith("~/") else url if url.startswith("/")
                              else root + "/" + url)


def _run_git_hold(path: str, root: str, state: "_RunText", *, real: bool = True) -> None:
    """Hold `path` as it is named and, with `real`, where it really leads."""
    for each in {posixpath.normpath(path), os.path.realpath(path)} if real else {posixpath.normpath(path)}:
        if each == root:
            state.in_home = True
        elif _under(each, root):
            state.files.add(each[len(root) + 1:])


def _run_git_tilde(program: str, root: str, users: dict[str, str | None]) -> str | None:
    """`program` with each `~user/...` the shell expands written out (the
    home's own as `~/...`). None when a name cannot be looked up."""
    unknown = False

    def expand(match: "re.Match[str]") -> str:
        nonlocal unknown
        home = _run_git_user(match.group(1), users)
        if home == "":
            unknown = True
        if not home:
            return match.group(0)
        path = posixpath.normpath(home + (match.group(2) or ""))
        return "~/" + path[len(root) + 1:] if _under(path, root) else "~" if path == root else path

    program = _RUN_GIT_TILDE.sub(expand, program) if "~" in program else program
    return None if unknown else program


def _run_git(home: str, state: "_RunText", budget: int, where: dict | None = None) -> str | None:
    """Add what the agent's git configuration names to `state`
    (abilityai/trinity-enterprise#1770), and answer `RUN_GIT_CONFIG` when it
    cannot be worked out (every file is then held): every file a
    configuration file includes (`include.path`, `includeIf.*.path`, whatever
    its condition), the hooks folder (husky's whole folder for `.husky/_`),
    each program a setting names for a platform git call to run (an
    fsmonitor, a filter or merge driver, a signing program, a credential
    helper, an ssh command, an `ext::` remote or rewrite), a remote that is a
    path in the home (whole: a push there runs its receive hooks), `origin`
    when no remote has that name (git then reads it as a path), the
    configuration file the pre-commit framework's hook reads, and a repository
    kept elsewhere by a `.git` file. `where`, when given, ends naming the file
    and the setting the reading stopped at (`run_cause_text`)."""
    where = {} if where is None else where
    error = _run_git_read(home, state, budget, where)
    return RUN_GIT_CONFIG if error or state.over() else None


def _run_git_at(where: dict, root: str, path: str, setting: str | None = None) -> None:
    """Note in `where` the file (inside the home, or "" outside) and setting
    being read."""
    path = posixpath.normpath(path)
    where["file"] = path[len(root) + 1:] if _under(path, root) else ""
    where["setting"] = setting


def _run_git_read(home: str, state: "_RunText", budget: int, where: dict) -> str | None:
    root = home.rstrip("/")
    users: dict[str, str | None] = {}
    gitdir = common = root + "/.git"
    _run_git_at(where, root, gitdir)
    if os.path.isfile(gitdir):
        raw, error = _run_read(gitdir, 4096)
        if error:
            return str(error)
        text = (raw or b"").decode("utf-8", "replace").strip()
        if text.startswith("gitdir:"):
            gitdir = common = _run_git_path(text[7:].strip(), root, root, users) or gitdir
            _run_git_hold(gitdir, root, state)
    _run_git_at(where, root, gitdir + "/commondir")
    raw, error = _run_read(gitdir + "/commondir", 4096)   # a linked worktree's shared repository
    if error:
        return str(error)
    if raw:
        common = _run_git_path(raw.decode("utf-8", "replace").strip(), gitdir, root, users) or common
        _run_git_hold(common, root, state)
    queue = [(common + "/config", 0), (gitdir + "/config.worktree", 0)] + [
        (root + "/" + rel, 0) for rel in RUN_GIT_GLOBALS]
    seen, hooks, count, origin = set(), [], 0, False
    pieces = [0, 0]   # lines and value pieces read
    repository = os.path.isfile(common + "/config")
    while queue:
        path, depth = queue.pop(0)
        if state.over():
            return state.error
        _run_git_at(where, root, path)
        if not _run_settles(path):
            return RUN_LINKED
        real = os.path.realpath(path)
        if depth or real != path:
            _run_git_hold(path, root, state)
        if real in seen:
            continue
        seen.add(real)
        raw, error = _run_read(real, max(0, min(RUN_CONFIG_MAX_BYTES, budget)))
        if error:
            return str(error)
        if raw is None:
            continue
        count += 1
        budget -= len(raw)
        if count > RUN_GIT_CONFIGS_MAX or len(raw) > RUN_CONFIG_MAX_BYTES or budget < 0:
            return RUN_OVER_LIMIT
        entries = _run_git_entries(raw.decode("utf-8", "replace"), pieces)
        if entries is None:
            return RUN_OVER_LIMIT
        for section, sub, key, readings in entries:
            _run_git_at(where, root, path, _run_git_setting(section, sub, key))
            for value in readings:
                if (section, sub, key) == ("remote", "origin", "url"):
                    origin = True
                if key == "path" and ((section, sub) == ("include", None) or (section == "includeif" and sub)):
                    target = _run_git_path(value, posixpath.dirname(path), root, users)
                    if target == "" or "\ufffd" in value:
                        return RUN_UNREADABLE
                    if target is None:
                        continue
                    if depth + 1 > RUN_GIT_INCLUDE_DEPTH:
                        return RUN_OVER_LIMIT
                    queue.append((target, depth + 1))
                elif (section, key) == ("core", "hookspath"):
                    folder = _run_git_path(value, root, root, users)
                    if folder == "" or "\ufffd" in value:
                        return RUN_UNREADABLE
                    if folder and folder not in hooks:
                        hooks.append(folder)
                        _run_git_hold(posixpath.dirname(posixpath.normpath(folder))
                                      if posixpath.basename(posixpath.normpath(folder)) == "_" else folder,
                                      root, state)
                elif ((section, key) in (("remote", "url"), ("remote", "pushurl")) and not value.startswith("ext::")) or (
                        section == "url" and sub and key in ("insteadof", "pushinsteadof")
                        and not sub.startswith("ext::")):
                    local = _run_git_local(value if section == "remote" else sub or "", root)
                    if local:
                        _run_git_hold(local, root, state)   # its hooks and config with it
                else:
                    program = _run_git_program(section, sub, key, value)
                    if program:
                        program = _run_git_tilde(program, root, users) if "\ufffd" not in program else None
                        if program is None:
                            return RUN_UNREADABLE
                        _run_names(program, state, config=True, code=True)
                if state.over():
                    return state.error
    if repository and not origin:
        _run_git_hold(root + "/origin", root, state)
    for folder in hooks or [common + "/hooks"]:
        _run_git_at(where, root, folder)
        try:
            with os.scandir(folder) as listing:
                names = []
                for entry in listing:
                    names.append(entry.name)
                    if len(names) > RUN_GIT_HOOKS_MAX:
                        return RUN_OVER_LIMIT
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return RUN_UNREADABLE
        for name in sorted(names):
            if name.endswith(".sample") or not os.path.isfile(folder + "/" + name):
                continue
            _run_git_at(where, root, folder + "/" + name)
            raw, error = _run_read(folder + "/" + name, max(0, min(RUN_GIT_HOOK_BYTES, budget)))
            if error:
                return str(error)
            budget -= len(raw or b"")
            if budget < 0:
                return RUN_OVER_LIMIT   # the scan's bytes, hooks counted
            for line in (raw or b"")[:RUN_GIT_HOOK_BYTES].decode("utf-8", "replace").split("\n"):
                match = _RUN_PRE_COMMIT.search(line, line.find("hook-impl")) if "hook-impl" in line else None
                if match:
                    _run_git_hold(root + "/" + match.group(1), root, state, real=False)
    return None


def run_scan(home: str = HOME, *, max_files: int = RUN_SCAN_MAX_FILES, max_bytes: int = RUN_SCAN_MAX_BYTES) -> dict:
    """What the agent's own text, its program configuration and its template
    say it runs: `{entries, files, tails, names, top, declared, in_home,
    error}`, every path inside the home.

    `entries` are `{program, script}` as `lock_dirs` takes them; `files` are
    single paths held as they are (an imported file, a name in the home that a
    script would take); `tails`, `names` and `top` are scripts in folders the
    text does not fix (`_RunText`); `declared` is the template's `runs:` list; `in_home`
    says a named script lies directly in the home. `error` is why the answer
    is not known (`over_limit`, `unreadable`, `declaration`, `linked`,
    `unknown_folder`, `git_config`): the caller then holds every file. With
    `git_config`, `git_where` names the file and the setting the git reading
    stopped at (`run_cause_text`)."""
    answer = {"entries": [], "files": [], "tails": [], "names": [], "top": [], "declared": [], "in_home": False,
              "error": None}
    root, real_root = home.rstrip("/"), os.path.realpath(home)
    template = root + "/" + RUN_TEMPLATE
    if not _run_own(template, root, real_root):
        return dict(answer, error=RUN_LINKED)
    raw, error = _run_read(template, RUN_TEMPLATE_MAX_BYTES)
    if error:
        return dict(answer, error=error)
    if len(raw or b"") > RUN_TEMPLATE_MAX_BYTES:
        return dict(answer, error=RUN_OVER_LIMIT)
    declared, readable = declared_runs((raw or b"").decode("utf-8", "replace"), home)
    if not readable:
        return dict(answer, error=RUN_DECLARATION)
    files, error = _run_files(home, max_files)
    if error:
        return dict(answer, error=error)
    state = _RunText(home)
    queue = [(path, config, 0) for path, config in files]
    seen, size, count = set(), 0, 0
    while queue:
        path, config, depth = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        if not _run_own(path, root, real_root):
            return dict(answer, error=RUN_LINKED)
        raw, error = _run_read(path, max_bytes - size)
        if error:
            return dict(answer, error=error)
        if raw is None:
            continue
        count += 1
        size += len(raw)
        if count > max_files or size > max_bytes:
            return dict(answer, error=RUN_OVER_LIMIT)
        if config and len(raw) > RUN_CONFIG_MAX_BYTES:
            return dict(answer, error=RUN_OVER_LIMIT)
        text = raw.decode("utf-8", "replace")
        state.imports = []
        if config:
            _run_config(text, state)
        else:
            _run_names(text, state, base=posixpath.dirname(path[len(root) + 1:]))
            commands = _run_frontmatter(text) if not state.over() else []
            if commands is None:
                state.error = state.error or RUN_OVER_LIMIT
            elif commands:
                _run_names("\n".join(commands), state, config=True, code=True)
        if state.over():
            return dict(answer, error=state.error)
        if depth < RUN_IMPORT_DEPTH:
            queue.extend((root + "/" + rel, False, depth + 1) for rel in state.imports)
    where: dict = {}
    error = _run_git(home, state, max_bytes - size, where)
    if error or state.over():
        if error == RUN_GIT_CONFIG:
            return dict(answer, error=error, git_where=dict(where))
        return dict(answer, error=error or state.error)
    answer["entries"] = [{"program": program, "script": script} for program, script in sorted(
        state.entries, key=lambda entry: (entry[0] or "", entry[1] or ""))]
    answer["files"] = sorted(state.files)
    answer["tails"], answer["names"], answer["top"] = sorted(state.tails), sorted(state.names), sorted(state.top)
    answer["declared"] = declared
    answer["in_home"] = state.in_home
    return answer


def _run_settles(path: str) -> bool:
    """Does following `path` come to an end? A missing file does, and so does
    a name longer than a file system takes (nothing can be there); links that
    lead back into themselves do not."""
    if len(path.encode()) > 4095 or any(len(part.encode()) > 255 for part in path.split("/")):
        return True
    try:
        os.path.realpath(path, strict=True)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return True


def _run_above_over(entries, paths, home: str) -> bool:
    """Is the work of listing the folders above these paths past
    `RUN_ABOVE_MAX`: each path's length times the folders in it, summed?"""
    work = 0
    for path in [entry.get(key) for entry in entries for key in ("program", "script")] + list(paths):
        if path:
            full = posixpath.normpath(_entry_abs(path, home))
            work += full.count("/") * len(full)
            if work > RUN_ABOVE_MAX:
                return True
    return False


def run_hold(home: str = HOME, *, resolve: bool = False, scan: Optional[dict] = None) -> tuple:
    """(folders, cause): the folders inside the home the agent runs scripts
    from, for `file_path_policy` (`run_dirs=`), and why the home itself is
    among them when it is.

    The folders are what `lock_dirs` holds for every script the scan found
    (the script's folder, an interpreter's environment in the home,
    `node_modules` and `package.json` above, the home's `bin`), the scan's
    single files, and every path the template declares: a folder that exists
    as that folder, anything else as a script (so a script that is not there
    yet holds its folder); and, when it declares any, the template itself, so
    the list stays the owner's to change. As named by default; with `resolve`, as the
    container's files really lie, plus every link on the way. Nothing under
    `.claude` is returned: it has its own classes. Scripts in folders the
    text does not fix come as patterns (`RUN_ANYWHERE`, `RUN_AT_TOP`), with
    the folders `lock_dirs` would hold around them; the folder of an existing
    file a pattern names is `run_dirs_at`'s to add.

    The home joins them, with `RUN_HOME_SCRIPT` or `RUN_HOME_DECLARED`, when a
    script lies directly in it or the template declares it. When the folders
    cannot be worked out (`scan["error"]`, more than `RUN_DIRS_MAX` of them,
    more folders above them than `RUN_ABOVE_MAX` allows, links that never
    settle) the answer is the home and `RUN_HOME_OPEN` inside it, which is
    every file, and the cause says why."""
    root = os.path.realpath(home) if resolve else posixpath.normpath(home)

    def unknown(cause):
        return run_every_file(root), cause

    try:
        scan = run_scan(home) if scan is None else scan
        if scan["error"]:
            return unknown(scan["error"])
        cause = RUN_HOME_SCRIPT if scan["in_home"] else None
        entries, folders = list(scan["entries"]), []
        for path in scan["declared"]:
            full = _entry_abs(path, home)
            if not _run_settles(full):
                return unknown(RUN_LINKED)
            if not path:
                cause = cause or RUN_HOME_DECLARED
            elif os.path.isdir(full):
                folders.append(path)
            elif "/" in path:
                entries.append({"program": None, "script": path})
            else:
                cause = cause or RUN_HOME_DECLARED   # a script directly in the home
        if _run_above_over(entries, list(scan["files"]) + folders, home):
            return unknown(RUN_OVER_LIMIT)
        for entry in entries:
            for key in ("program", "script"):
                if entry.get(key) and not _run_settles(_entry_abs(entry[key], home)):
                    return unknown(RUN_LINKED)
        found = set(lock_dirs(entries, home, resolve=resolve))
        if scan["declared"]:
            # The declaration is the owner's to change: the file that holds it
            # is held with what it lists.
            found.add(root + "/" + RUN_TEMPLATE)
        for path in list(scan["files"]) + folders:
            full = _entry_abs(path, home)
            if not _run_settles(full):
                return unknown(RUN_LINKED)
            if resolve:
                found.update(link for link in _links_on(full) if link != root and _under(link, root))
                full = os.path.realpath(full)
            else:
                full = posixpath.normpath(full)
            if full == root:
                cause = cause or RUN_HOME_DECLARED
            elif _under(full, root):
                found.add(full)
    except (OSError, ValueError, RecursionError):
        return unknown(RUN_UNREADABLE)
    found = {path for path in found if not _under(path, root + "/.claude")}
    tails, names, top = scan.get("tails") or (), scan.get("names") or (), scan.get("top") or ()
    if tails or names or top:
        found.update(root + RUN_ANYWHERE + tail + "/*" for tail in tails)
        found.update(root + RUN_ANYWHERE + name for name in names)
        found.update(root + RUN_AT_TOP + glob for glob in top)
        # As `lock_dirs` holds around a script whose folder it knows.
        found.update((root + RUN_ANYWHERE + "node_modules/*", root + RUN_ANYWHERE + "package.json", root + "/bin"))
        here = _run_top(root)
        if here is None:
            return unknown(RUN_OVER_LIMIT)
        if here is False:
            return unknown(RUN_UNREADABLE)
        here = [name for name, _ in here]
        # A hidden settings file (`.env`) is read where it lies; it is not a
        # script whose folder it loads.
        rxs = [_run_glob_rx(name) for name in names
               if not name.startswith(".") or name.lower().endswith(RUN_SCRIPT_SUFFIXES)]
        if any(rx.match(entry) for rx in rxs for entry in here):
            cause = cause or RUN_HOME_SCRIPT   # a script of that name directly in the home
    if len(found) > RUN_DIRS_MAX:
        return unknown(RUN_OVER_LIMIT)
    if cause:
        found.add(root)
    return tuple(sorted(found)), cause


def run_dirs(home: str = HOME, *, resolve: bool = False, scan: Optional[dict] = None) -> tuple:
    """The folders of `run_hold`, alone."""
    return run_hold(home, resolve=resolve, scan=scan)[0]


def run_names(folders) -> list:
    """`(root, regex)` for every name `run_hold` holds anywhere (a script
    whose folder the text does not fix)."""
    found = []
    for folder in folders or ():
        root, sep, rest = folder.partition(RUN_ANYWHERE)
        if sep and rest and "/" not in rest:
            found.append((root, _run_glob_rx(rest)))
    return found


def _run_lists_match(folder: str, rx) -> bool:
    """Does `folder` hold an entry whose name `rx` matches? A folder of more
    than `RUN_LIST_MAX` entries is not listed to the end: it counts as
    holding one."""
    try:
        if not os.path.isdir(folder):
            return False
        with os.scandir(folder) as listing:
            for seen, entry in enumerate(listing):
                if seen >= RUN_LIST_MAX or rx.match(entry.name):
                    return True
    except OSError:
        return False
    return False


def run_dirs_at(path: str, folders) -> tuple:
    """`folders` and every folder above `path` (below the home, `path`
    itself included) that holds a file or folder of a name `run_hold` holds
    anywhere: the folder such a script runs from. For a caller deciding about
    `path` (absolute, normalised); it reads those folders, nothing else."""
    held = run_names(folders)
    if not held:
        return tuple(folders)
    found, by_root, listed = set(folders), {}, {}
    for root, rx in held:
        by_root.setdefault(root.rstrip("/"), []).append(rx.pattern)
    for root, patterns in by_root.items():
        rx = re.compile("|".join("(?:" + pattern + ")" for pattern in patterns), re.DOTALL)
        folder = path.rstrip("/")
        while folder.startswith(root + "/"):
            if (folder, root) not in listed:
                listed[(folder, root)] = _run_lists_match(folder, rx)
            if listed[(folder, root)]:
                found.add(folder)
            folder = posixpath.dirname(folder)
    return tuple(sorted(found))


# How many entries of the home are looked at for a file's other names.
RUN_LINK_LOOK_MAX = 20000


def run_second_names(path: str, home: str = HOME):
    """The other names inside the home of the regular file at `path` (its
    hard links): [] for a file with one name or none; None when finding them
    would mean looking at more than `RUN_LINK_LOOK_MAX` entries, and the
    caller then holds the file as it holds a file it cannot place. A name
    outside the home is not looked for, so a file with one there comes back
    as None too: the folder a `scripts` link leads to may lie outside the home
    (`file_path_policy.run_folder_targets`)."""
    try:
        found = os.lstat(path)
    except OSError:
        return []
    if found.st_mode & 0o170000 != 0o100000 or found.st_nlink < 2:
        return []
    want, names, seen = (found.st_dev, found.st_ino), [], 0
    stack = [home.rstrip("/")]
    while stack and len(names) < found.st_nlink - 1:
        folder, below = stack.pop(), []
        try:
            with os.scandir(folder) as listing:
                for entry in listing:
                    seen += 1
                    if seen > RUN_LINK_LOOK_MAX:
                        return None
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            below.append(entry.path)
                            continue
                        same = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if (same.st_dev, same.st_ino) == want and entry.path != path:
                        names.append(entry.path)
        except OSError:
            continue
        stack.extend(reversed(below))   # in the order they are listed, each folder before the next
    return names if len(names) >= found.st_nlink - 1 else None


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
