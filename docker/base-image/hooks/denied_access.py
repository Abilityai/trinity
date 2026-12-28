#!/usr/bin/env python3
"""Files and tools only the agent's owner may use (trinity-enterprise#1636).

The owner names paths and tools; a turn that is not the owner's does not use
them. This file is the whole rule: what an entry is, whether a path or a tool
is on the list, whether a shell command or an MCP argument names a listed
path, and the list file the container holds. The backend validates a save and
holds the Files routes with it, the guard hook checks tool calls with it, the
agent server builds a turn's start options and resolves links with it.

VENDORED, BYTE-IDENTICAL (architecture.md Invariant #5):
  src/backend/services/denied_access.py
  docker/base-image/hooks/denied_access.py
  docker/base-image/agent_server/denied_access.py
Edit one, copy it to the others; tests/unit/test_ent1636_parity.py fails when
they differ. Pure stdlib, no imports from any tree.

A path entry is one file or folder below the home, stored relative to it; ""
is the home itself. No save stores "": it stands for a list that cannot be
read, and holds everything.

The shell check reads names, it does not run the command: a name built while
the command runs, a script that opens the file, and a recursive read started
above a listed folder pass. That limit is stated to the owner. A folder above a
listed path is not moved, renamed or deleted: an entry is a path, so it would
name nothing afterwards.
"""
import base64
import fnmatch
import glob
import hashlib
import itertools
import json
import os
import posixpath
import re
import stat
import sys
import unicodedata
from typing import NamedTuple, Optional

HOME = "/home/developer"
LIST_PATH = "/opt/trinity/denied-access.json"
CONFIG_KEY = "denied_access"
# The Files routes send the paths to the agent server in this header.
HEADER = "X-Trinity-Denied-Paths"

MAX_PATHS = 20
MAX_TOOLS = 20
MAX_PATH_LEN = 256
MAX_TOOL_LEN = 128
MAX_COMMAND_LEN = 64 * 1024
EVERYTHING = ""

# Fault codes.
NOT_A_LIST = "not_a_list"
TOO_MANY = "too_many"
EMPTY = "empty"
TOO_LONG = "too_long"
BAD_CHARACTER = "bad_character"
PARENT_FOLDER = "parent_folder"
OUTSIDE_HOME = "outside_home"
WHOLE_HOME = "whole_home"
INSTRUCTIONS = "instructions"
PUBLISHED = "published"
SHARED_OUT = "shared_out"
UNKNOWN_TOOL = "unknown_tool"
BAD_TOOL_NAME = "bad_tool_name"

_MESSAGES = {
    NOT_A_LIST: "Send the paths and the tools as lists.",
    TOO_MANY: "At most {limit} of these can be listed.",
    EMPTY: "An entry is empty.",
    TOO_LONG: "An entry is longer than {limit} characters.",
    BAD_CHARACTER: ("A path may hold letters, digits, spaces and the characters . _ / - @ + only. "
                    "Patterns are not supported: name the file or the folder."),
    PARENT_FOLDER: "A path may not hold `..`.",
    OUTSIDE_HOME: "Only files and folders below the agent's home can be listed.",
    WHOLE_HOME: "The agent's whole home cannot be listed. Name the files or folders inside it.",
    INSTRUCTIONS: ("The agent loads its instruction files and `.claude` in every turn, so they cannot be "
                   "kept from anyone who talks to it."),
    PUBLISHED: "The agent's pipelines are shown to everyone who can open it, so they cannot be listed.",
    SHARED_OUT: "Other agents read `shared-out`, and this list does not reach them. Move the file instead.",
    UNKNOWN_TOOL: ("`{name}` is not a tool this platform knows. Use a tool name such as WebFetch, a whole MCP "
                   "server such as mcp__stripe, or one MCP tool such as mcp__stripe__create_refund."),
    BAD_TOOL_NAME: "An MCP name is mcp__server or mcp__server__tool, with letters, digits, `_` and `-`.",
}

# The tools Claude Code offers, for the check that a listed name is not a typo.
BUILT_IN_TOOLS = frozenset((
    "Agent", "AskUserQuestion", "Bash", "BashOutput", "DesignSync", "Edit", "EnterWorktree", "ExitWorktree",
    "Glob", "Grep", "KillShell", "ListMcpResourcesTool", "MultiEdit", "NotebookEdit", "NotebookRead", "Read",
    "ReadMcpResourceTool", "ReportFindings", "Skill", "Task", "TaskCreate", "TaskGet", "TaskList", "TaskStop",
    "TaskUpdate", "TodoWrite", "ToolSearch", "WebFetch", "WebSearch", "Write",
))
# Two names of one tool: listing either lists both.
_SAME_TOOL = {"Agent": "Task", "BashOutput": "Bash", "KillShell": "Bash"}
_TOOL_NAMES = {"Task": ("Task", "Agent"), "Bash": ("Bash", "BashOutput", "KillShell")}
_MCP_NAME = re.compile(r"mcp__[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*(?:__[A-Za-z0-9_-]+)?")
MCP_PREFIX = "mcp__"
_NOT_IN_A_TOOL_NAME = re.compile(r"[^A-Za-z0-9_-]")   # Claude Code writes `_` for these

_INSTRUCTION_NAMES = frozenset(("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", "GEMINI.md"))
_PUBLISHED = (".trinity/pipelines", ".trinity/pipeline-state")
_SHARED_OUT = "shared-out"

# What the runtimes keep of past conversations. Closed to a bound turn while a
# list exists: they hold what the owner's turns read.
HISTORY_DIRS = (".codex/sessions", ".gemini/tmp", ".local/share/opencode")
HISTORY_FILES = (".claude/history.jsonl", ".codex/history.jsonl", ".bash_history", ".zsh_history")
_CLAUDE_PROJECTS = ".claude/projects"

# Bounds of one shell check.
_MAX_PIECES = 4000
_MAX_GLOBS = 50
_MAX_GLOB_HITS = 500
_MAX_TEXTS = 2000
_LOOK_MAX = 20000


class Problem(NamedTuple):
    """Why a save is refused: `field` is `paths` or `tools`."""
    code: str
    message: str
    field: str
    index: Optional[int] = None


def _problem(code: str, field: str, index: Optional[int] = None, **words) -> Problem:
    return Problem(code, _MESSAGES[code].format(**words), field, index)


# --- entries ------------------------------------------------------------------

def _path_char(ch: str) -> bool:
    return ch.isalnum() or ch in " ._/-@+" or unicodedata.category(ch) in ("Mn", "Mc")


def _clean_path(raw, home: str):
    """(path relative to `home`, code): one of the two is None."""
    if not isinstance(raw, str) or not raw.strip():
        return None, EMPTY
    text = unicodedata.normalize("NFC", raw.strip())
    if len(text) > MAX_PATH_LEN + len(home) + 1:
        return None, TOO_LONG
    if text == "~" or text.startswith("~/"):
        text = home + text[1:]
    if not all(_path_char(ch) for ch in text):
        return None, BAD_CHARACTER
    if ".." in text.split("/"):
        return None, PARENT_FOLDER
    full = posixpath.normpath(text if text.startswith("/") else home + "/" + text)
    full = "/" + full.lstrip("/")
    if full == home:
        return None, WHOLE_HOME
    if not full.startswith(home + "/"):
        return None, WHOLE_HOME if (home + "/").startswith(full.rstrip("/") + "/") else OUTSIDE_HOME
    rel = full[len(home) + 1:]
    if len(rel) > MAX_PATH_LEN:
        return None, TOO_LONG
    parts = rel.split("/")
    if parts[-1] in _INSTRUCTION_NAMES or ".claude" in parts or rel == ".gemini" or parts[0] == ".agents":
        return None, INSTRUCTIONS
    if any(covers(rel, place) or covers(place, rel) for place in _PUBLISHED):
        return None, PUBLISHED
    if parts[0] == _SHARED_OUT:
        return None, SHARED_OUT
    return rel, None


def _clean_tool(raw):
    """(tool, code): one of the two is None."""
    if not isinstance(raw, str) or not raw.strip():
        return None, EMPTY
    name = raw.strip()
    if len(name) > MAX_TOOL_LEN:
        return None, TOO_LONG
    if name.startswith(MCP_PREFIX):
        name = name[:-3] if name.endswith("__*") else name
        return (name, None) if _MCP_NAME.fullmatch(name) else (None, BAD_TOOL_NAME)
    if name not in BUILT_IN_TOOLS:
        return None, UNKNOWN_TOOL
    return _SAME_TOOL.get(name, name), None


def clean(raw_paths, raw_tools, home: str = HOME):
    """(paths, tools, None) as they are stored, or (None, None, Problem)."""
    home = home.rstrip("/")
    results = []
    for field, raw, limit, length, check in (
            ("paths", raw_paths, MAX_PATHS, MAX_PATH_LEN, lambda item: _clean_path(item, home)),
            ("tools", raw_tools, MAX_TOOLS, MAX_TOOL_LEN, _clean_tool)):
        if not isinstance(raw, list):
            return None, None, _problem(NOT_A_LIST, field)
        if len(raw) > limit:
            return None, None, _problem(TOO_MANY, field, limit=limit)
        kept = []
        for index, item in enumerate(raw):
            entry, code = check(item)
            if code is not None:
                name = "".join(ch for ch in str(item)[:40] if ch.isprintable())
                return None, None, _problem(code, field, index, limit=length, name=name)
            if entry not in kept:
                kept.append(entry)
        results.append(kept)
    return results[0], results[1], None


def revision(paths, tools) -> str:
    """Names the list: the container's copy is good only with the platform's."""
    body = json.dumps([list(paths), list(tools)], sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(body.encode("ascii")).hexdigest()[:16]


# --- paths --------------------------------------------------------------------

def covers(entry: str, path: str) -> bool:
    """Is `path` the entry or below it? Both relative to one folder, or both absolute."""
    return entry == EVERYTHING or path == entry or path.startswith(entry.rstrip("/") + "/")


def relative(path: str, home: str = HOME) -> Optional[str]:
    """`path` relative to the home, as written (no link followed); None outside it."""
    home = home.rstrip("/")
    full = posixpath.normpath(path if path.startswith("/") else home + "/" + path)
    full = unicodedata.normalize("NFC", "/" + full.lstrip("/"))
    if full == home:
        return ""
    return full[len(home) + 1:] if full.startswith(home + "/") else None


def named(paths, path: str, home: str = HOME, *, above: bool = False) -> bool:
    """Is `path`, as written, on the list? With `above`, also a folder that
    holds a listed path (deleting it would remove the path)."""
    if not paths:
        return False
    if EVERYTHING in paths:
        return True
    rel = relative(path, home)
    if rel is None:
        return above and (home.rstrip("/") + "/").startswith(posixpath.normpath(path).rstrip("/") + "/")
    return any(covers(entry, rel) or (above and covers(rel, entry)) for entry in paths)


def roots(paths, home: str = HOME) -> tuple:
    """The listed places on this disk: each as named and as its links resolve."""
    base = home.rstrip("/")
    found = []
    for entry in paths:
        full = base + "/" + entry if entry else base
        for place in (full, os.path.realpath(full)):
            if place not in found:
                found.append(place)
    return tuple(found)


def held(places, path: str, *, above: bool = False) -> bool:
    """Is the absolute `path`, as written or as its links resolve, in one of
    `places` (from `roots`)? With `above`, also a folder that holds one."""
    if not places:
        return False
    lexical = os.path.normpath(path)
    for one in {lexical, unicodedata.normalize("NFC", lexical), os.path.realpath(path)}:
        for place in places:
            if covers(place, one) or (above and covers(one.rstrip("/") or "/", place)) or (above and one == "/"):
                return True
    return False


def second_names(places) -> Optional[frozenset]:
    """The listed files that also have another name (a hard link), as
    (device, inode). None when there is too much to look through: any file with
    a second name then counts as listed."""
    found, seen = set(), 0

    def add(path) -> None:
        try:
            one = os.lstat(path)
        except OSError:
            return
        if stat.S_ISREG(one.st_mode) and one.st_nlink > 1:
            found.add((one.st_dev, one.st_ino))
    for place in places:
        add(place)
        for folder, _dirs, files in os.walk(place):
            for name in files:
                seen += 1
                if seen > _LOOK_MAX:
                    return None
                add(os.path.join(folder, name))
    return frozenset(found)


def second_name(places, path: str, known=False) -> bool:
    """Is the file at `path` another name of a listed file? `known` is
    `second_names(places)` when the caller has it."""
    try:
        one = os.stat(path)
    except (OSError, ValueError):
        return False
    if not places or not stat.S_ISREG(one.st_mode) or one.st_nlink < 2:
        return False
    known = second_names(places) if known is False else known
    return known is None or (one.st_dev, one.st_ino) in known


def tree_reaches(places, root: str) -> bool:
    """Does the folder `root` hold a link to a listed place, or another name of
    a listed file? A folder too large to look through counts as holding one."""
    known, seen = False, 0
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            seen += 1
            if seen > _LOOK_MAX:
                return True
            full = os.path.join(folder, name)
            try:
                one = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(one.st_mode):
                if held(places, full, above=True):
                    return True
            elif stat.S_ISREG(one.st_mode) and one.st_nlink > 1:
                known = second_names(places) if known is False else known
                if known is None or (one.st_dev, one.st_ino) in known:
                    return True
    return False


def history(path: str, home: str = HOME, own_session: str = "", *, above: bool = False) -> bool:
    """Is `path` a runtime's saved conversations (with `above`, also a folder
    that holds some)? The agent's notes under
    `.claude/projects/*/memory` are not, nor the files of the turn's own
    session (`own_session`: its transcript path without the ending)."""
    for one in {os.path.normpath(path), os.path.realpath(path)}:
        for base in {home.rstrip("/"), os.path.realpath(home)}:
            if above and covers(one, base):
                return True
            if not one.startswith(base + "/"):
                continue
            rel = one[len(base) + 1:]
            if above and any(covers(rel, kept) and os.path.lexists(os.path.join(base, kept))
                             for kept in (_CLAUDE_PROJECTS, *HISTORY_DIRS, *HISTORY_FILES)):
                return True
            if rel in HISTORY_FILES or any(covers(folder, rel) for folder in HISTORY_DIRS):
                return True
            if covers(_CLAUDE_PROJECTS, rel):
                parts = rel.split("/")
                if len(parts) > 3 and parts[3] == "memory":
                    return False
                if own_session and covers(os.path.normpath(own_session), one):
                    return False
                if rel.endswith(".jsonl") or "tool-results" in parts or "subagents" in parts:
                    return True
    return False


# --- tools --------------------------------------------------------------------

def tool_listed(tools, tool: str) -> bool:
    """Is `tool` on the list, itself or by an MCP name above it? A server's own
    name may hold `__`, so `mcp__a__b` is a tool of `a` or the whole server
    `a__b`: it covers everything under it."""
    tool = _SAME_TOOL.get(tool, tool)
    if tool.startswith(MCP_PREFIX):
        tool = _NOT_IN_A_TOOL_NAME.sub("_", tool)
    return any(tool == entry or (entry.startswith(MCP_PREFIX) and tool.startswith(entry + "__"))
               for entry in tools)


def shell_names_tool(command, tools) -> bool:
    """Does the command name a listed MCP server or MCP tool? A built-in tool's
    name is an ordinary word (`Read`), so those are not looked for."""
    return isinstance(command, str) and any(
        re.search(re.escape(entry) + r"(?![A-Za-z0-9-]|_(?!_))", command)
        for entry in tools if entry.startswith(MCP_PREFIX))


def tool_names(tools) -> list:
    """The listed tools by every name Claude Code has for them."""
    return [name for entry in tools for name in _TOOL_NAMES.get(entry, (entry,))]


def read_rules(paths, home: str = HOME) -> list:
    """Claude Code permission rules that close the listed places to its file
    tools and to the files a message mentions. `//` anchors at the disk's root;
    a folder needs both forms. A place whose links lead to a name with a
    character the rule grammar reads is left to the guard hook."""
    return [f"Read(/{LIST_PATH})"] + [
        f"{verb}(/{place}{tail})" for place in roots(paths, home) if all(_path_char(ch) for ch in place)
        for verb in ("Read", "Edit") for tail in ("", "/**")]


# --- text that names a path ---------------------------------------------------

_HOME_WORDS = re.compile(r"\$HOME\b|\$\{HOME\}|(?<![^\s=:'\"(,])~(?=/|\s|$|['\"])")
_PWD_WORDS = re.compile(r"\$PWD\b|\$\{PWD\}")
_SPLIT = re.compile(r"[\s=:@,;|&()<>'\"`{}$\\]+")
_GLOB_CHARS = re.compile(r"[*?\[]")
_NAME_CHAR = re.compile(r"[\w.\-@+]")


# Where the list itself is: which entries it has is the owner's to know.
_LIST_NAMES = (posixpath.basename(LIST_PATH), "AGENT_GUARDRAILS")


def _words(command: str) -> list:
    """The command's words with quotes and backslashes taken out, and None
    where one simple command ends."""
    out, word, quote, i = [], None, "", 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and command[i + 1:i + 2] in ('"', "\\", "$", "`"):
                i += 1
                word.append(command[i])
            else:
                word.append(ch)
        elif ch in "'\"":
            quote, word = ch, [] if word is None else word
        elif ch == "\\":
            i += 1
            if command[i:i + 1] != "\n":
                word = [] if word is None else word
                word.append(command[i:i + 1])
        elif ch in " \t\r\n;|&()<>`":
            if word is not None:
                out.append("".join(word))
                word = None
            if ch in "\n;|&()`" and (out and out[-1] is not None):
                out.append(None)
        else:
            word = [] if word is None else word
            word.append(ch)
        i += 1
    if word is not None:
        out.append("".join(word))
    return out


def _text_has(text: str, entry: str, home: str) -> bool:
    """Does the entry stand in `text` at a path boundary, by its full path or
    relative to the home?"""
    for name in (home + "/" + entry, entry):
        start = text.find(name)
        while start != -1:
            before, after = text[start - 1:start], text[start + len(name):start + len(name) + 1]
            free = not before or not (_NAME_CHAR.match(before) or before == "/")
            if free and (not after or not _NAME_CHAR.match(after)):
                return True
            start = text.find(name, start + 1)
    return False


def _pattern_hits(pattern: str, place: str) -> bool:
    """Can the absolute shell `pattern` expand to `place` or a name below it?"""
    want, have = pattern.strip("/").split("/"), place.strip("/").split("/")
    if len(want) < len(have):
        return False
    return all(fnmatch.fnmatchcase(name, part) and not (name.startswith(".") and part[:1] in "*?[")
               for part, name in zip(want, have))


def _prints_environment(words: list) -> bool:
    """A command that prints the turn's variables, where `.env` values also are."""
    simple = []
    for word in words + [None]:
        if word is not None:
            simple.append(word)
            continue
        while simple and re.fullmatch(r"[A-Za-z_]\w*=.*", simple[0], re.S):
            simple.pop(0)
        if simple:
            program, rest = posixpath.basename(simple[0]), simple[1:]
            if program == "printenv" or (program in ("set", "export") and not rest):
                return True
            if program == "env" and all(re.match(r"-|\w+=", arg) for arg in rest):
                return True
            if program in ("export", "declare", "typeset") and rest and all(
                    re.fullmatch(r"-[a-z]*[px][a-z]*", arg) for arg in rest):
                return True
        simple = []
    return False


def shell_names(command, paths, *, cwd=None, home: str = HOME, own_session: str = "") -> bool:
    """Does this shell command name a listed path, or a saved conversation?

    Called while a list exists, also one with tools only. True as well for a
    command too long to check. See the module docstring for what this cannot
    see."""
    if EVERYTHING in paths or not isinstance(command, str) or len(command) > MAX_COMMAND_LEN:
        return True
    home = home.rstrip("/")
    base = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else home
    command = unicodedata.normalize("NFC", command)
    words = _words(command)
    if any(covers(entry, ".env") for entry in paths) and (
            _prints_environment(words) or ("/proc/" in command and "environ" in command)):
        return True
    if any(name in command or name in "".join(word or " " for word in words) for name in _LIST_NAMES):
        return True
    places = roots(paths, home) + (LIST_PATH,)
    texts = [" ".join(word for word in words if word is not None), command]
    texts = [_PWD_WORDS.sub(lambda _m: base, _HOME_WORDS.sub(lambda _m: home, text)) for text in texts]
    if any(_text_has(text, entry, home) for text in texts for entry in paths):
        return True
    pieces = {}
    starts, _names = _work_folders(command, [word and _HOME_WORDS.sub(lambda _m: home, word) for word in words],
                                   base, home)
    for word in words:
        if word is None:
            continue
        word = _PWD_WORDS.sub(lambda _m: base, _HOME_WORDS.sub(lambda _m: home, word))
        for piece in (word, *(name for part in word.split() for name in _braces(part)), *_SPLIT.split(word)):
            if piece and "\0" not in piece and len(piece) <= 4096:
                pieces.setdefault(piece)
    if len(pieces) > _MAX_PIECES:
        return True
    known, globs = False, 0
    tails = {tail for entry in paths for tail in _tails(entry)}
    for piece in pieces:
        for full in dict.fromkeys(os.path.join(start, piece) for start in starts):
            if held(places, full) or history(full, home, own_session):
                return True
            if places and _is_linked(full):
                known = second_names(places) if known is False else known
                if second_name(places, full, known):
                    return True
        if _GLOB_CHARS.search(piece):
            globs += 1
            if globs > _MAX_GLOBS:
                return True
            for full in dict.fromkeys(os.path.normpath(os.path.join(start, piece)) for start in starts):
                if any(_pattern_hits(full, place) for place in places):
                    return True
                for hit in itertools.islice(glob.iglob(full), _MAX_GLOB_HITS):
                    if held(places, hit) or history(hit, home, own_session):
                        return True
        elif not piece.startswith("/"):
            name = posixpath.normpath(piece)
            if (any(name == tail or name.startswith(tail + "/") for tail in tails)
                    and not os.path.lexists(os.path.join(base, piece))):
                return True
    return False


_CD = ("cd", "pushd", "-C")
_MAX_STARTS = 8
_BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")
_MAX_BRACES = 256


def _braces(text: str) -> list:
    """`a/{b,c}d` -> `a/bd`, `a/cd`, as the shell writes it out. Text with
    quotes left in it is data, not a list of names."""
    if "{" not in text or "," not in text or "'" in text or '"' in text or len(text) > 4096:
        return [text]
    done, todo = [], [text]
    while todo:
        one = todo.pop()
        found = _BRACES.search(one)
        if found is None:
            done.append(one)
            continue
        todo.extend(one[:found.start()] + part + one[found.end():] for part in found.group(1).split(","))
        if len(done) + len(todo) > _MAX_BRACES:
            return [text]
    return done


def _work_folders(command: str, words: list, base: str, home: str) -> tuple:
    """(every folder the command may run in, those its names are read from):
    its own, and each folder it changes to by name. The second leaves its own
    folder out when the command starts with a plain `cd` and never goes back,
    and has the home in it when it changes to a folder it does not write out."""
    found, first, unsure = [base], None, False
    for at, word in enumerate(words):
        if word == "popd":
            unsure = True
        if word not in _CD:
            continue
        name = words[at + 1] if at + 1 < len(words) else None
        if not name or name == "-" or "$" in name:
            unsure = True
            continue
        for one in _braces(name):
            for start in tuple(found):
                full = os.path.normpath(os.path.join(start, one))
                for hit in ([full] if not _GLOB_CHARS.search(one)
                            else itertools.islice(glob.iglob(full), _MAX_STARTS)):
                    if hit not in found and len(found) < _MAX_STARTS and os.path.isdir(hit):
                        found.append(hit)
                        if at == 0 and word == "cd" and hit == full:
                            first = hit
    if unsure:
        found.append(home)
    elif first and not re.search(r"[()`|]|(?<!&)&(?!&)", command):
        return tuple(dict.fromkeys(found + [home])), tuple(one for one in found if one != base)
    return tuple(dict.fromkeys(found + [home])), tuple(dict.fromkeys(found))


# --- a folder above a listed path ---------------------------------------------

_MOVES = frozenset(("mv", "rename", "prename"))
_REMOVES = frozenset(("rm", "rmdir", "unlink", "trash", "trash-put", "shred"))
_PLAIN_MV = re.compile(r"-[finuvbZ]+|--(?:force|interactive|no-clobber|update|verbose|backup)(?:=.*)?|--")
_TAKES_AWAY = re.compile(r"--(?:remove-source-files|remove-files|delete[a-z-]*)")
# The same thing said in a program's own words.
_CODE_TAKES = re.compile(
    r"\b(?:rename|renames|renameSync|rmtree|remove_tree|rmSync|rmdirSync|removedirs|rmdir|rm_rf|rm_r|moveSync)\b"
    r"|\bshutil\.move\b|\bFileUtils\.mv\b|\bos\.replace\b|\)\s*\.replace\s*\(|\.rm\s*\(")
_QUOTED = re.compile(r"""(['"])([^'"\n]{1,4096})\1""")


def _above(places, home: str, full: str, *, whole_home: bool = True) -> bool:
    """Is the absolute `full` (a shell pattern counts for what it can expand
    to) a folder that holds one of `places`?"""
    full = os.path.normpath(full)
    if not whole_home and any(covers(full, one) for one in (home, os.path.realpath(home))):
        return False
    if held(places, full, above=True):
        return True
    if not _GLOB_CHARS.search(full):
        return False
    parents = {place.rsplit("/", n)[0] for place in places for n in range(1, place.count("/"))}
    return any(one.count("/") == full.count("/") and _pattern_hits(full, one) for one in parents)


def _taken(words: list):
    """What one simple command moves, renames or deletes: its operands, None
    when it does no such thing, and `[]` when they are not written out."""
    names = [posixpath.basename(word) for word in words]
    if "find" in names:
        at = names.index("find")
        if "-delete" in words or any(name in _MOVES | _REMOVES for name in names[at + 1:]):
            roots_given = list(itertools.takewhile(lambda word: word[:1] not in ("-", "(", "!"), words[at + 1:]))
            return roots_given or ["."]
        return None
    at = next((i for i, name in enumerate(names) if name in _MOVES | _REMOVES), None)
    if at is None:
        if "git" in names and "clean" in names:
            given = [word for word in words[names.index("clean") + 1:] if word[:1] != "-"]
            return given or ["."]
        if {"rsync", "tar"} & set(names) and any(_TAKES_AWAY.fullmatch(word) for word in words):
            return [word for word in words[1:] if word[:1] != "-"]
        return None
    options = [word for word in words[at + 1:] if word[:1] == "-"]
    given = [word for word in words[at + 1:] if word[:1] != "-"]
    if any(re.search(r"[$`]|\{\}", word) for word in given) or "xargs" in names[:at]:
        return []
    if names[at] == "mv" and len(given) > 1 and all(_PLAIN_MV.fullmatch(word) for word in options):
        given.pop()     # where the rest goes
    return given


def shell_takes_above(command, paths, *, cwd=None, home: str = HOME, _depth: int = 0) -> bool:
    """Does this shell command move, rename or delete a folder that holds a
    listed path? Where it does not write out which folder, any such folder the
    command names counts."""
    if not paths or not isinstance(command, str):
        return False
    if EVERYTHING in paths or len(command) > MAX_COMMAND_LEN:
        return True
    home = home.rstrip("/")
    base = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else home
    command = unicodedata.normalize("NFC", command)
    words = [None if word is None else _HOME_WORDS.sub(lambda _m: home, word) for word in _words(command)]
    places = roots(paths, home)
    _all, starts = _work_folders(command, words, base, home)
    ends = {tail for entry in paths for n in range(1, entry.count("/") + 1)
            for tail in _tails(entry.rsplit("/", n)[0])}

    def names_one(text: str, whole_home: bool = True) -> bool:
        for name in _braces(text):
            if not name or "\0" in name or len(name) > 4096:
                continue
            for start in starts:
                full = os.path.join(start, _PWD_WORDS.sub(lambda _m: start, name))
                if _above(places, home, full, whole_home=whole_home):
                    return True
            if posixpath.normpath(name) in ends and not os.path.lexists(os.path.join(base, name)):
                return True
        return False

    simple, unclear = [], False
    for word in words + [None]:
        if word is not None:
            simple.append(word)
            continue
        taken = _taken(simple) if simple else None
        simple = []
        if taken is None:
            continue
        if any(names_one(name) for name in taken):
            return True
        unclear = unclear or not taken
    if unclear:
        pieces = dict.fromkeys(piece for word in words if word for piece in (word, *_SPLIT.split(word)) if piece)
        if len(pieces) > _MAX_PIECES or any(names_one(piece, whole_home=False) for piece in pieces):
            return True
        if "pwd" in command.lower() and any(_above(places, home, one, whole_home=False) for one in starts):
            return True
    if _CODE_TAKES.search(command) and any(
            names_one(found.group(2).rstrip("\\")) for found in _QUOTED.finditer(command)):
        return True
    return _depth < 3 and any(
        shell_takes_above(word, paths, cwd=base, home=home, _depth=_depth + 1)
        for word in dict.fromkeys(words) if word and re.search(r"\s", word) and word != command)


def _is_linked(path: str) -> bool:
    try:
        return os.stat(path).st_nlink > 1
    except (OSError, ValueError):
        return False


def _tails(entry: str) -> list:
    """`a/b/c` -> `b/c`, `c`: what is left to type after a `cd`."""
    parts = entry.split("/")
    return ["/".join(parts[i:]) for i in range(1, len(parts))]


# An argument of an MCP call that holds a place, and one that holds a command.
_PLACE_KEY = re.compile(r"(?:^|[_\-.]|(?<=[a-z]))(?:paths?|dirs?|directory|directories|folders?|root|roots|cwd|source|"
                        r"sources|src|from|old|target|files?|uri|location|base|workspace)(?:$|[_\-.]|(?=[A-Z]))", re.I)
_COMMAND_KEY = re.compile(r"(?:^|_)(?:command|cmd|script|shell|bash)(?:$|_)", re.I)


def _plain_word_named(text: str, entry: str, home: str) -> bool:
    """An entry at the top of the home inside longer text. A name such as
    `notes.txt` counts wherever it stands; an ordinary word (`ledger`) only
    where the text writes it as a place: `ledger/`, `./ledger`, in quotes."""
    if (home + "/" + entry) in text:
        return True
    if not entry.isalpha():
        return _text_has(text, entry, home)
    name = re.escape(entry)
    return re.search(rf"(?<![\w.\-@+/]){name}/|(?<![\w.\-@+/])\./{name}(?![\w.\-@+])"
                     rf"|(['\"`]){name}\1", text) is not None


def value_names(value, paths, *, home: str = HOME, own_session: str = "") -> bool:
    """Does an MCP call's argument name a listed path, or a folder above one? A
    text that is one path is resolved; inside longer text an entry counts at a
    path boundary (`_plain_word_named` for one at the top of the home). A
    folder above a listed path counts where the argument is a place by its name
    or its spelling: what the server does there (a search, a move, a delete) is
    not known. An argument that is a command is read as one."""
    if EVERYTHING in paths:
        return True
    home = home.rstrip("/")
    places, stack, seen = roots(paths, home) + (LIST_PATH,), [("", value)], 0
    while stack:
        key, item = stack.pop()
        seen += 1
        if seen > _MAX_TEXTS:
            return True
        if isinstance(item, dict):
            stack.extend(("", name) for name in item)
            stack.extend((str(name), one) for name, one in item.items())
        elif isinstance(item, (list, tuple)):
            stack.extend((key, one) for one in item)
        elif isinstance(item, str) and item.strip():
            text = unicodedata.normalize("NFC", item.strip()[:MAX_COMMAND_LEN])
            if _COMMAND_KEY.search(key) and (shell_names(text, paths, home=home, own_session=own_session)
                                             or shell_takes_above(text, paths, home=home)):
                return True
            text = _HOME_WORDS.sub(lambda _m: home, text)
            if len(text) <= 4096 and "\n" not in text and "\0" not in text:
                path = re.sub(r"^file://(localhost)?", "", text)
                full = os.path.join(home, path)
                if held(places, full) or history(full, home, own_session) or second_name(places, full):
                    return True
                if paths and (_PLACE_KEY.search(key) or path in (".", "..") or path.startswith(("/", "./", "../"))
                              or path.endswith("/")) and (_above(places, home, full) or (
                                  _GLOB_CHARS.search(path)
                                  and any(_pattern_hits(os.path.normpath(full), place) for place in places))):
                    return True
            if any(_text_has(text, entry, home) if "/" in entry else _plain_word_named(text, entry, home)
                   for entry in paths):
                return True
            if len(item) > MAX_COMMAND_LEN:
                return True
    return False


# --- between the platform and the agent server --------------------------------

def to_header(paths) -> str:
    """The paths as one header value (names may hold any letter)."""
    return base64.b64encode(json.dumps(list(paths)).encode("utf-8")).decode("ascii")


def from_header(value: str) -> tuple:
    """The paths `to_header` wrote. Raises ValueError for anything else."""
    paths = json.loads(base64.b64decode(value.encode("ascii"), validate=True).decode("utf-8"))
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError("not a list of paths")
    return tuple(paths)


# --- the list file the container holds ----------------------------------------

def shape_ok(payload) -> bool:
    """Is this a stored list: `{seq, paths, tools}`?"""
    return (isinstance(payload, dict)
            and isinstance(payload.get("seq"), int) and not isinstance(payload.get("seq"), bool)
            and all(isinstance(payload.get(key), list) and all(isinstance(item, str) for item in payload[key])
                    for key in ("paths", "tools")))


def load(path: str = LIST_PATH) -> dict:
    """The list the container holds: `{seq, rev, paths, tools, error}`. `rev`
    is None with no entries. A file that exists and cannot be read holds
    everything (`EVERYTHING`), with the error `unreadable`."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"seq": 0, "rev": None, "paths": [], "tools": [], "error": "missing"}
    except (OSError, ValueError):
        data = None
    if not shape_ok(data):
        return {"seq": 0, "rev": None, "paths": [EVERYTHING], "tools": [], "error": "unreadable"}
    paths, tools = data["paths"], data["tools"]
    return {"seq": data["seq"], "rev": revision(paths, tools) if paths or tools else None,
            "paths": paths, "tools": tools, "error": None}


def write(payload, path: str = LIST_PATH) -> dict:
    """Put the list in the file, read-only, unless it already holds one with a
    higher `seq` (a save that arrives late). Run as root."""
    if not shape_ok(payload):
        return {"written": False, "reason": "invalid"}
    now = load(path)
    if now["error"] is None and now["seq"] > payload["seq"]:
        return {"written": False, "reason": "newer"}
    body = json.dumps({key: payload[key] for key in ("seq", "paths", "tools")}, sort_keys=True)
    temp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(temp, 0o444)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return {"written": True}


def command(argv, path: str = LIST_PATH, home: str = HOME) -> dict:
    """What the backend runs in the container: `write <json>` puts the list in
    place, `report` only reads. Both answer the revision held and whether each
    listed path exists. `holds <paths> <path>` answers whether `path` leads to
    one of `paths` (as `to_header` writes them) or is another name of one."""
    answer = {"supported": True}
    if argv[:1] == ["holds"] and len(argv) == 3:
        try:
            places = roots(from_header(argv[1]), home)
        except ValueError:
            return dict(answer, holds=True)
        return dict(answer, holds=held(places, argv[2]) or second_name(places, argv[2]))
    if argv[:1] == ["write"] and len(argv) == 2:
        try:
            payload = json.loads(argv[1])
        except ValueError:
            payload = None
        answer.update(write(payload, path))
    elif argv != ["report"]:
        return {"supported": True, "error": "usage"}
    now = load(path)
    answer.update(seq=now["seq"], rev=now["rev"], error=now["error"],
                  found=[os.path.lexists(os.path.join(home, entry)) for entry in now["paths"]])
    return answer


if __name__ == "__main__":
    print(json.dumps(command(sys.argv[1:])))
