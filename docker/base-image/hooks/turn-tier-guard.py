#!/usr/bin/env python3
"""PreToolUse hook: a shared person's turn does not do through the agent what
the API refuses them (trinity-enterprise#926).

An agent acts for whoever chats with it. The shared path policy
(`file_path_policy.py`, the same file the Files API enforces) keeps instruction
files, skills, shell startup files, credentials and conversation transcripts at
owner tier. Without this hook a person the agent is merely shared with asks it
in chat to rewrite its own CLAUDE.md, or to read the owner's past conversations.

Registered in /etc/claude-code/managed-settings.json (root-owned) for the file
tools. The decision is cheap and local for the common case:

  1. the path is allowed to a shared person   -> allow (no network, no lookup)
  2. the path is owner-tier                   -> ask the platform which tier this
     turn acts for; owner -> allow; share or unknown or unreachable -> deny

The turn is identified by `TRINITY_EXECUTION_ID` in the claude process's launch
environment (`/proc/<parent>/environ`), never this hook's own environment (the
registration clears it, and a settings `env` from the agent-writable repo must
not steer it). The agent cannot change that once the process is running. No
execution id means no platform turn (a terminal or manual shell, owner-only
surfaces) and the hook allows.

The shell is owner tier (ent#926 ruling 2026-10-19). A command reaches files
the file tools never see, no filter over a command string is sound, and the
container cannot host an OS sandbox (no user namespaces, the reason Codex runs
without its own). So a shared person's turn gets no Bash at all; the owner's
turns keep it, and so do channel and public-link visitors unless the owner
turned the `visitor_shell` guardrail off. The platform answers that (`shell` in
the turn-tier reply); every Bash call in a platform turn asks it (trinity#5173
below covers a backend that does not answer).

A search reads everything under its root, so Grep/Glob are judged by the tree,
not the `path` argument alone: a search with no path (it runs in the home), one
rooted at or above the home or a fixed owner-only location, one whose name
filter leaves its root, or one whose folder holds an owner-only file (bounded
walk; too large to check counts as holding one) takes the owner tier.

MCP servers the owner added (`.mcp.json`, plugins) are matched too: a
filesystem or exec server is the shell by another name, so their tools follow
the shell's line. The platform's own `trinity` server passes here; the backend
fences it per route from the turn header the MCP server forwards.

A schedule's runs are rated by its creator, and nobody is chatting in them
(trinity#4281). For such a run the platform's answer also says why it is not
the owner's (`cause`, the schedule's name, its creator, a `remedy` code), and
the refusal says that instead of describing a chat. The text keys on `cause`,
never on `kind`. An answer with no `cause` (any other turn, or a platform from
before #4281) gets the text it always got.

The owner may allow named commands for every turn (trinity-enterprise#1637).
The container holds the list in a root-owned file; the platform's answer names
the list's revision. In a turn with no shell, a `Bash` call that is exactly one
allowed command (`command_allow_list.check`) runs, but only while the file's
revision is the platform's: a copy that is missing, older or unreadable runs
nothing. A line that tries to be an allowed command and breaks a rule is told
the fix. While a list exists, the folders it runs from are owner tier for the
file tools here (the same locks the Files API applies).

A share covers the agent's files except the ones it runs
(trinity-enterprise#1579). The folders its own skills, commands and
instructions run scripts from, and the ones its template declares under
`runs:`, are owner tier for the file tools here, list or no list
(`command_allow_list.run_hold`, the rule the Files API applies). When a script
lies directly in the home, the home is one: a shared turn then writes only to
`uploads/` and the temp folder. When the folders cannot be worked out, it
writes no file, and the refusal says why.

The owner may keep files and tools for themselves (trinity-enterprise#1636).
The container holds that list in a root-owned file, itself closed to a held
turn, and every call this hook is registered for is compared with it first
(`denied_access`): a call that meets nothing goes on as above, with no question
asked. The tools it is not registered for are held where the turn starts
(`--disallowedTools`), so a change to those applies from the next message. One that meets an entry is refused unless the
platform says the turn is the owner's own (`bound` false): a seated person's, a
member's and a delegated turn are owner tier and are held all the same. The
platform's answer names the list's revision (`denied_rev`); a shell or MCP call
under another revision does not run. A command that moves, renames or deletes a
folder above a listed path is refused too: an entry is a path and does not
follow a move. An answer that names none (the list
was emptied) holds nothing. The check cannot see a name a command builds while
it runs. The log names the tool, never the entry.

A backend restart does not stop the owner's running work (trinity#5173). Each
answer that gives the turn the owner's tier and the shell leaves a note for
that run under `/logs/turn-tier`, a folder the shared policy keeps from a
shared person's file tools; any other answer removes it. When nothing answers
(refused, reset, a name that does not resolve, a timeout, a 5xx, a reply cut
off), the hook asks again about once a second: 10 seconds when the run has a
note, else up to a minute, and only once per outage for a turn that already
waited that minute. Then a note no older than 15 minutes, counted from the
answer that wrote it, gives the owner's tier; anything else is refused. Only
the owner's tier carries over, never freedom from the owner's own list: a turn
with the shell could write such a note itself, so while nothing answers, a call
that meets an entry is refused to everyone, the owner included
(trinity-enterprise#1636). A seat or share removed after the turn's last answer
keeps that turn's tier for those 15 minutes at most. No attempt outlives its limit, a blocked name lookup included,
and the hook always ends with exit 0 or 2: Claude Code lets the tool run when a
hook times out or crashes.
"""
import hashlib
import json
import os
import random
import re
import signal
import stat
import sys
import threading
import time
import unicodedata

sys.path.insert(0, "/opt/trinity/hooks")
from lib import allow, deny, log_event, read_stdin_json, run_hook  # noqa: E402

PROC_ROOT = "/proc"
HOME = "/home/developer"
DEFAULT_BACKEND_URL = "http://backend:8000"
TURN_TIER_PATH = "/api/agents/{agent}/executions/{run}/turn-tier"
HTTP_TIMEOUT_SECONDS = 4
ENVIRON_MAX_BYTES = 1 << 20
RESPONSE_MAX_BYTES = 4096
MAX_ID_LEN = 128
# trinity#5173: what carries a running turn through a backend restart. The
# registered hook timeout (60-turn-tier-guard.json, 90 s) must outlast the
# longest wait plus one attempt, with room to spare (unit-tested).
NOTE_DIR = "/logs/turn-tier"
NOTE_MAX_AGE_SECONDS = 15 * 60
NOTE_MAX_BYTES = 4096
NOTE_PRUNE_MAX_ENTRIES = 1000
WAIT_SECONDS = 60
WAIT_WITH_NOTE_SECONDS = 10
ATTEMPT_LIMIT_SECONDS = 5
RETRY_PAUSE_SECONDS = 1.0
# Waits count from the hook's own start: one process per tool call.
STARTED_AT = time.monotonic()
# A search of a folder holding more than this is refused in a shared turn rather
# than checked partly (narrow the search instead).
SEARCH_WALK_MAX_ENTRIES = 5000
SEARCH_OWNER_TIER = "owner_tier_search"

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "NotebookRead"}
SEARCH_TOOLS = {"Grep", "Glob"}
SHELL_TOOLS = {"Bash"}
MCP_PREFIX = "mcp__"
PLATFORM_MCP_PREFIX = "mcp__trinity__"
# Claude Code's MCP RESOURCE tools are not `mcp__*` names, but they read through
# the owner's servers just the same (PR #3778 review): a server exposing files as
# resources is the filesystem by another name. Judged by the server they target.
MCP_RESOURCE_TOOLS = frozenset({"ReadMcpResourceTool", "ListMcpResourcesTool"})
PLATFORM_MCP_SERVER = "trinity"

# The opening clause is the agent server's own refusal (`turn_scope.COULD_NOT_CHECK`,
# the sentence `failure_classifier.TURN_CHECK_UNAVAILABLE_MARKERS` recognises):
# one sentence for one cause, wherever the agent meets it.
COULD_NOT_CHECK = (
    "Trinity could not be reached to check whose turn this is, so this path was not touched. "
    "Do not do it another way. Trinity may be restarting: go on with what you can, then try "
    "this once more. If it still cannot be checked, say so in your answer."
)
COULD_NOT_CHECK_COMMAND = (
    "Trinity could not be reached to check whose turn this is, so this command was not run. "
    "Do not do it another way. Trinity may be restarting: go on with what you can, then try "
    "this once more. If it still cannot be checked, say so in your answer."
)
COULD_NOT_CHECK_TOOL = (
    "Trinity could not be reached to check whose turn this is, so this tool was not used. "
    "Do not do it another way. Trinity may be restarting: go on with what you can, then try "
    "this once more. If it still cannot be checked, say so in your answer."
)
SHELL_OWNER_ONLY = (
    "This turn is for a person the agent is shared with, and running commands is "
    "owner-only. Answer without the shell, or ask the agent's owner to run it."
)
SHELL_VISITOR_OFF = (
    "This conversation comes from a channel or a public link, and the agent's owner "
    "has turned off running commands for those. Answer without the shell."
)
# trinity-enterprise#1318: a person seated on the agent, held back by the
# owner's switch. The platform says so with `reason` on a share answer; the
# words name no seat kind, so widening who is seated changes nothing here.
SEAT_REACH_OFF = "seat_reach_off"
SHELL_SEAT_REACH_OFF = (
    "This turn is for a person seated on this agent, and the agent's owner has turned off "
    "the agent working in full for them here, so running commands is owner-only. Answer "
    "without the shell; the owner can turn it back on in the agent's Guardrails settings."
)
MCP_SEAT_REACH_OFF = (
    "This turn is for a person seated on this agent, and the agent's owner has turned off "
    "the agent working in full for them here, which includes the MCP servers the owner "
    "added. Answer without them; the owner can turn it back on in the agent's Guardrails "
    "settings."
)
MCP_OWNER_ONLY = (
    "This turn is for a person the agent is shared with, and the MCP servers the agent's "
    "owner added are owner-only (they can reach files and commands the agent's own tools "
    "may not). Answer without them, or ask the agent's owner."
)
MCP_VISITOR_OFF = (
    "This conversation comes from a channel or a public link, and the agent's owner has "
    "turned off running commands for those, which includes the MCP servers the owner "
    "added. Answer without them."
)
OWNER_ONLY = (
    "This turn is for a person the agent is shared with, and that path is owner-only. "
    "Ask the agent's owner to do it."
)
# trinity-enterprise#1579: the agent's `scripts` folder, told in its own words.
RUN_FOLDER = "run_folder"
RUN_FOLDER_OWNER_ONLY = (
    "This turn is for a person the agent is shared with, and the agent's scripts folder is "
    "owner-only: it holds the scripts the agent runs. Ask the agent's owner to change it."
)
# trinity-enterprise#1637: commands the owner allows for every turn. Must equal
# `command_allow_list.LIST_PATH` (unit-tested).
ALLOW_LIST_PATH = "/opt/trinity/command-allow-list.json"
REV_SHAPE = re.compile(r"[0-9a-f]{16}")
LISTED_MAX = 5
LISTED_ENTRY_MAX = 160
COMMAND_LOCK = "allowed_command_folder"
HIDDEN_LOCK = "allowed_command_hidden_path"
HARD_LINKED = "hard_linked_file"
# abilityai/trinity-enterprise#1967: an existing executable file, or the file a
# link with a build or test file's name leads to (`command_allow_list.tool_loaded_rule`).
TOOL_LOADED = "tool_loaded_file"
COMMAND_FOLDER_OWNER_ONLY = (
    "A command the owner allows for everyone depends on this, so only the owner changes it. "
    "Ask the agent's owner."
)
HIDDEN_PATH_OWNER_ONLY = (
    "While the owner allows commands for everyone, only the owner changes hidden files at the top "
    "of the home. Ask the agent's owner."
)
# trinity-enterprise#1579: another folder the agent runs things from (its
# skills, instructions or configuration name it, or its template lists it).
RUN_FILES_OWNER_ONLY = OWNER_ONLY.rstrip() + (
    " The agent runs what is in that folder (its skills, instructions or configuration name it).")
ALLOWED_COMMANDS_FOLLOW = (
    " The owner allows these commands in every turn: {listed}. Run one of them alone, by its "
    "path, with plain arguments."
)
LIST_OUT_OF_DATE = (
    "The owner's list of allowed commands is being updated on this agent, so no command can run "
    "right now. Answer without it, and say the owner may need to restart the agent."
)
COMMAND_BACKGROUND = (
    "An allowed command cannot run in the background in this turn. Run it normally and wait for "
    "its output."
)
COMMAND_TOOL_OPTION = (
    "This command was sent with an option that is not allowed in this turn (`{char}`). Run it "
    "without."
)
# Why one line is not the allowed command, and the fix (`command_allow_list` codes).
COMMAND_FIXES = {
    "chain": ("Only one command can run here, and this line has more than one (`;`, `&&`, `||`, `|` "
              "or `&`). Run the allowed command alone. Do not `cd` first: call it by its path, `{path}`."),
    "redirect": ("Redirection (`<`, `>`) is not allowed in this command. Run it without; its output "
                 "comes back to you."),
    "dollar": ("A `$` is not allowed in this command. Write the value without `$` (for example "
               "2,000,000 USD) and run it again."),
    "backtick": "A backtick is not allowed in this command. Write the text without it and run it again.",
    "backslash": "A backslash is not allowed in this command. Write the text without it and run it again.",
    "control": ("Line breaks and tabs are not allowed in this command. Put the text on one line, with "
                "spaces, and run it again."),
    "assignment": ("Setting a variable before the command (`NAME=value`) is not allowed. Run the "
                   "command alone."),
    "unquoted": ("The character `{char}` must be inside quotes here. Put that argument in double "
                 "quotes and run it again."),
    "quote": ("The quotes in this command do not close. Put each argument in double quotes; if the "
              "text has a double quote, use single quotes."),
    "too_long": "This command is too long. Shorten the arguments and run it again.",
    "interpreter_option": ("Nothing may come between `{program}` and `{script}`: no `-c`, `-m` or "
                           "other option."),
    "not_the_script": ("Nothing may come between `{program}` and `{script}`: no `-c`, `-m` or "
                       "other option."),
    "fixed_options": "This command must start exactly with `{entry}`. Put your arguments after that.",
    "wrong_path": "Call the allowed command by this path: `{path}`.",
    "bare_name": "Call the allowed command by this path: `{path}`.",
    "entry_unusable": ("`{entry}` is on the owner's list but cannot run: {state}. Tell the person that "
                       "the agent's owner has to fix it in Settings."),
}
ENTRY_STATES = {
    "missing": "its file was not found",
    "needs_script": "it is a shell or an interpreter with no script",
    "launcher": "it starts other programs",
    "config_first": "before its script starts, it reads files from a folder that is not locked",
    "in_home": "its folder is the agent's whole home",
    "shared_folder": "its folder can be changed from outside",
    "temp_folder": "its folder can be changed from outside",
    "writable_outside_home": "the agent's own user can change it",
}
ENTRY_STATE_GENERIC = "it cannot be used as it is"

# trinity-enterprise#1636: files and tools the owner keeps for themselves. Must
# equal `denied_access.LIST_PATH` (unit-tested).
DENIED_LIST_PATH = "/opt/trinity/denied-access.json"
# Beside a note that names no revision of the owner's list: held, whatever the
# list's revision.
REV_NOT_KNOWN = "?"
_ASK_THE_OWNER = " Do not try another way; tell the person that their request needs the agent's owner."
DENIED_REFUSALS = {
    "path": "Here only the agent's owner may use this file." + _ASK_THE_OWNER,
    "tool": "Here only the agent's owner may use this tool." + _ASK_THE_OWNER,
    "command": "This command uses a file or a tool that only the agent's owner may use here." + _ASK_THE_OWNER,
    "above": ("This would move, rename or delete a folder that holds files only the agent's owner may use "
              "here." + _ASK_THE_OWNER),
    "argument": ("This call names a file that only the agent's owner may use here, or a folder that holds "
                 "one." + _ASK_THE_OWNER),
    "search": ("This search would read files that only the agent's owner may use here. Search a narrower "
               "folder." + _ASK_THE_OWNER),
    "not_checked": ("This could not be checked in time against what only the agent's owner may use here, so "
                    "it was not done. Use a narrower path or a shorter command." + _ASK_THE_OWNER),
}
DENIED_LIST_OUT_OF_DATE = (
    "What only the agent's owner may use here is being updated on this agent, so this was not done. "
    "Answer without it, and say the owner may need to save that list again or restart the agent."
)

SEARCH_OWNER_ONLY = (
    "This turn is for a person the agent is shared with, and that search would read "
    "owner-only files (a search with no path runs over the agent's whole home). Search "
    "a narrower folder that holds only ordinary files, or ask the agent's owner."
)

# A run refused because of its schedule (trinity#4281). The schedule's name and
# its creator's label are text a share holder chose, so they are bounded here as
# well as by the platform before the model reads them. The agent server's copy
# (`agent_server/services/turn_scope.py`) states the same facts; a test pins it.
SCHEDULE_UNREADABLE = "schedule_unreadable"
CODE_SCHEDULE_CREATOR = "schedule_creator_tier"
CODE_SHAPE = re.compile(r"[a-z0-9_]{1,64}")
SCHEDULE_LABEL_MAX = 80
CREATOR_LABEL_MAX = 64
SCHEDULE_REMEDIES = {
    "take_over": "the agent's owner or an admin to take it over",
    "recreate": "the agent's owner or an admin to re-create it as their own and disable this one",
    "repair_agent_owner": "an admin to restore this agent's owner record",
}
SCHEDULE_REMEDY_GENERIC = "the agent's owner or an admin to take it over or re-create it as their own"
# What the run cannot do, and what to do instead, per refusal.
SCHEDULE_DENIED = {
    "shell": ("running commands is not available", "Do what you can without the shell"),
    "mcp": ("the MCP servers the agent's owner added are not available (they can reach files "
            "and commands the agent's own tools may not)", "Do what you can without them"),
    "path": ("that path is owner-only", "Do what you can without it"),
    "search": ("that search would read owner-only files (a search with no path runs over the "
               "agent's whole home)", "Search a narrower folder that holds only ordinary files"),
}


def read_environ(pid) -> dict:
    """A process's launch environment, first value wins; {} when unreadable."""
    try:
        with open(os.path.join(PROC_ROOT, str(pid), "environ"), "rb") as f:
            raw = f.read(ENVIRON_MAX_BYTES)
    except OSError:
        return {}
    env = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            key, value = item.split(b"=", 1)
            env.setdefault(key.decode("utf-8", "replace"), value.decode("utf-8", "replace"))
    return env


def resolve(raw: str) -> str:
    """The path a tool would really touch: home-anchored, links followed."""
    # `~` is the agent's home, not whatever HOME this process was launched with.
    expanded = HOME + raw[1:] if raw == "~" or raw.startswith("~/") else raw
    if not os.path.isabs(expanded):
        expanded = os.path.join(HOME, expanded)
    return os.path.realpath(expanded)


PATH_MAX = 4096
# What the CLI trims from a path. It also composes it (NFC).
CLI_TRIM = (
    "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")


def spellings(raw: str, cwd=None) -> list:
    """Every path `raw` may come to mean, resolved.

    The guard reads the tool input; the CLI may trim it and anchors a relative
    path at the folder the session works in, which is the home unless a tool
    moved it (`cwd` in the hook input). Each reading is judged, and one refused
    reading refuses the call, so the guard never depends on which of them the
    CLI hands a hook."""
    found = []
    trimmed = raw.strip(CLI_TRIM)
    if len(trimmed) <= PATH_MAX:          # a longer path names no file, and is slow to compose
        trimmed = unicodedata.normalize("NFC", trimmed)
    for form in dict.fromkeys((raw, raw.strip(), trimmed)):
        if not form:
            continue
        readings = [resolve(form)]
        relative = not (os.path.isabs(form) or form == "~" or form.startswith("~/"))
        if relative and isinstance(cwd, str) and os.path.isabs(cwd):
            readings.append(os.path.realpath(os.path.join(cwd, form)))
        found += [path for path in readings if path not in found]
    return found


def targets(tool: str, tool_input: dict) -> list:
    """(verb, path) pairs this tool call touches."""
    if tool in WRITE_TOOLS:
        raw = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        return [("write", raw)] if raw else []
    if tool in READ_TOOLS:
        raw = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        return [("read", raw)] if raw else []
    if tool in SEARCH_TOOLS:
        raw = tool_input.get("path") or ""
        if not raw:
            return []
        # A search aimed at a directory reads what is under it; aimed at a file it
        # reads the file. Either way the path itself must pass both; what lies
        # under it is `search_refusal`'s question.
        return [("list", raw), ("read", raw)]
    return []


def _escapes_root(pattern: str) -> bool:
    """A glob filter that can name files outside the search root."""
    return bool(pattern) and (pattern.startswith(("/", "~"))
                              or ".." in pattern.replace("\\", "/").split("/"))


def _owner_only_anchors(policy) -> tuple:
    """Fixed locations that hold owner-tier-to-read files, from the shared
    policy's own path-anchored patterns, plus the home itself (its top level
    holds `.env`, `.mcp.json` and the rest by basename)."""
    patterns = (policy.CREDENTIAL_PATH_PATTERNS + policy.RUNTIME_CONFIG_PATTERNS
                + policy.PATH_ALIAS_PATTERNS + policy.TRINITY_CREDENTIAL_COPY_PATTERNS
                + policy.SECRET_FILE_CLASS_PATTERNS)
    return (HOME,) + tuple(policy.deny_anchor(p, HOME) for p in patterns if "/" in p)


def _tree_holds_owner_only(policy, root: str) -> bool:
    """Whether a search of `root` would read a file a shared person may not.

    Walks the tree (bounded): any file the policy keeps at owner tier to read, a
    link to a folder (the search may follow it anywhere), or more entries than
    the bound counts as reaching one, so a search too large to check is refused,
    never waved through."""
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            seen += 1
            if seen > SEARCH_WALK_MAX_ENTRIES:
                return True
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                real = os.path.realpath(full)
                if os.path.isdir(real) or not policy.decide(policy.SHARE, "read", real).allowed:
                    return True
            elif name in filenames and not policy.decide(policy.SHARE, "read", full).allowed:
                return True
    return False


def search_refusal(policy, tool: str, tool_input: dict, cwd=None):
    """(verb, path, code) when a Grep/Glob would reach owner-tier files for a
    shared person, else None (PR #3778 review: judging the `path` argument
    alone let a search with no path, which runs in the home, or one rooted at
    the home read every transcript and `.env`; Grep includes dotfiles).

    The root is judged in every reading `spellings` gives it, as a path is.
    Refused, unless the turn is the owner's: no path; a root that is the home,
    above it, or above any fixed owner-only location; a glob filter that can
    leave the root; a root whose tree holds an owner-only file."""
    raw = tool_input.get("path") or ""
    if not raw.strip(CLI_TRIM):
        return ("search", HOME, SEARCH_OWNER_TIER)
    # Glob's `pattern` and Grep's `glob` name files (Grep's `pattern` is the text).
    name_filter = tool_input.get("pattern" if tool == "Glob" else "glob")
    escapes = isinstance(name_filter, str) and _escapes_root(name_filter)
    anchors = _owner_only_anchors(policy)
    for root in spellings(raw, cwd):
        if (escapes or any(root == a or a.startswith(root.rstrip("/") + "/") for a in anchors)
                or os.path.isdir(root) and _tree_holds_owner_only(policy, root)):
            return ("search", root, SEARCH_OWNER_TIER)
    return None


def hard_linked(path: str) -> bool:
    """An existing regular file with more than one name."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink > 1


def second_name_held(policy, acl, path: str, runs: dict) -> bool:
    """Is another name of the file at `path` one a shared turn may not write,
    as the table and the run folders `runs` (if any) hold the home, or could
    its other names not all be found? Asked only with no `scripts` folder and
    no list, which refuse every such file."""
    others = acl.run_second_names(path, HOME)
    if others is None:
        return True
    for other in others:
        ran = {"run_dirs": acl.run_dirs_at(other, runs["run_dirs"])} if runs else {}
        if not policy.decide(policy.SHARE, policy.WRITE, other, HOME, **ran).allowed:
            return True
    return False


def ask_tier(container_env: dict, agent: str, run: str) -> str:
    """The platform's answer for this turn: owner | share | unknown | unreachable."""
    return ask_turn(container_env, agent, run)[0]


def bounded_label(value, limit: int):
    """`value` with control, format and separator characters replaced, whitespace
    runs folded to one space, cut to `limit` characters; None when nothing is left."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text[:limit].rstrip() or None


def schedule_detail(answer: dict):
    """Why a schedule-backed shared turn is not the owner's (trinity#4281):
    `{cause, schedule, creator, remedy}` from the platform's answer, or None when
    it names no cause. The labels are bounded, and an email loses its domain."""
    cause = answer.get("cause")
    if not isinstance(cause, str) or not CODE_SHAPE.fullmatch(cause):
        return None
    creator = answer.get("creator")
    if isinstance(creator, str) and "@" in creator:
        creator = creator.split("@", 1)[0]
    remedy = answer.get("remedy")
    return {"cause": cause,
            "schedule": bounded_label(answer.get("schedule"), SCHEDULE_LABEL_MAX),
            "creator": bounded_label(creator, CREATOR_LABEL_MAX),
            "remedy": remedy if isinstance(remedy, str) and remedy in SCHEDULE_REMEDIES else None}


def schedule_runs_as(cause: str, creator) -> str:
    """Whose access a schedule's runs have, by the answer's cause."""
    named = f", {creator}" if creator else ""
    if cause == "creator_not_owner_tier":
        return f"It runs with the access of the person who created it{named}, who is not this agent's owner or an admin"
    if cause == "creator_missing":
        return "It runs with the access of the person who created it, an account that no longer exists"
    if cause == "agent_has_no_owner":
        return f"This agent has no owner on record, so it runs with the access of the person who created it{named}"
    return f"It runs with the access of the person who created it{named}, not with an owner's"


def schedule_refusal(surface: str, detail: dict) -> str:
    """The refusal for a run refused because of its schedule: names the schedule,
    whose access it has and the remedy; never describes a chat."""
    denied, instead = SCHEDULE_DENIED[surface]
    if detail["cause"] == SCHEDULE_UNREADABLE:
        return (f"This run is a scheduled task whose schedule can no longer be read (it was deleted or "
                f"changed while the run was in progress), not a chat, so it does not have the agent's "
                f"owner's access and {denied}. {instead}, and say in your answer that the schedule this "
                f"run came from could not be read.")
    name = f"the scheduled task '{detail['schedule']}'" if detail["schedule"] else "a scheduled task"
    remedy = SCHEDULE_REMEDIES.get(detail["remedy"], SCHEDULE_REMEDY_GENERIC)
    return (f"This run is {name}, not a chat. {schedule_runs_as(detail['cause'], detail['creator'])}, "
            f"so {denied}. {instead}, and say in your answer that this schedule needs {remedy}.")


def deny_for_schedule(detail: dict, surface: str, tail: str = "", **fields) -> None:
    """Refuse with the schedule's text and its own code (ent#165 forwards `code`;
    the turn's kind is `turn_kind`, never `kind`, which ent#165 derives). `tail`
    follows the text (the commands the owner allows for every turn)."""
    code = SCHEDULE_UNREADABLE if detail["cause"] == SCHEDULE_UNREADABLE else CODE_SCHEDULE_CREATOR
    deny(schedule_refusal(surface, detail) + tail, cause=detail["cause"], code=code, **fields)


class Turn(tuple):
    """(tier, shell, kind, schedule), and beside them the revision of the
    owner's allowed-commands list when the platform's answer names one, whether
    the turn is held to what the owner keeps for themselves, and that list's
    revision (trinity-enterprise#1636). `reused`: read from the run's note, not
    answered now."""
    commands_rev = None
    reused = False
    bound = True
    denied_rev = None


UNREACHABLE = ("unreachable", False, None, None)
# What one question got (trinity#5173): an answer, a refusal that waiting will
# not change, or nothing at all (the backend may be restarting).
ANSWERED, REFUSED, NO_ANSWER = "answered", "refused", "no_answer"


def ask_turn(container_env: dict, agent: str, run: str):
    """(tier, shell, kind, schedule) for this turn; shell is False unless the
    platform says True; kind is `person` or `visitor` for a share turn, or
    `seat_reach_off` for a seated person the owner's switch holds back, else
    None; schedule is `schedule_detail` for a share turn, else None. A share
    answer also carries `commands_rev` (trinity-enterprise#1637).

    When nothing answers, asks again for a while and may give the owner's tier
    from this run's note (trinity#5173, the module docstring)."""
    target = _question(container_env, agent, run)
    if target is None:
        return UNREACHABLE  # this container cannot ask at all: nothing to wait for
    noted = _note_times(_read_note(agent, run))
    deadline = STARTED_AT + (WAIT_WITH_NOTE_SECONDS if noted else WAIT_SECONDS)
    while True:
        asked_at = time.time()
        outcome, turn = _attempt(target)
        if outcome != NO_ANSWER:
            break
        pause = RETRY_PAUSE_SECONDS * random.uniform(0.5, 1.5)
        if time.monotonic() + pause >= deadline:
            break
        time.sleep(pause)
    if outcome == ANSWERED and turn[0] == "owner" and turn[1] is True:
        _write_note(agent, run, {"owner_at": asked_at, "denied_rev": turn.denied_rev})
        return turn
    if outcome != NO_ANSWER:
        _drop_note(agent, run)  # the last answer wins: no longer the owner's
        return turn
    # Nothing answered for the whole wait. The note is read again: a parallel
    # call of this turn may have heard from the backend meanwhile.
    note = _read_note(agent, run)
    owner_at = _note_times(note).get("owner_at")
    if owner_at is not None:
        log_event("turn_tier_reused", age_seconds=round(time.time() - owner_at))
        turn = Turn(("owner", True, None, None))
        turn.reused = True   # held to the owner's list, whoever wrote the note
        rev = note.get("denied_rev")
        turn.denied_rev = rev if isinstance(rev, str) else REV_NOT_KNOWN
        return turn
    if not noted:
        _write_note(agent, run, {"waited_at": time.time()})  # the full wait, once per outage
    return UNREACHABLE


def _question(container_env: dict, agent: str, run: str):
    """(connection class, host, port, path, key) for this turn's question, or
    None when the container cannot ask (no key, no agent, a URL that does not
    parse or names no host)."""
    import http.client
    from urllib.parse import quote, urlsplit

    key = container_env.get("TRINITY_MCP_API_KEY")
    if not key or not agent:
        return None
    try:
        url = urlsplit(container_env.get("TRINITY_BACKEND_URL") or DEFAULT_BACKEND_URL)
        if url.scheme not in ("http", "https") or not url.hostname:
            return None
        port = url.port or (443 if url.scheme == "https" else 80)
    except ValueError:  # a port that is not a number or out of range
        return None
    path = url.path.rstrip("/") + TURN_TIER_PATH.format(agent=quote(agent, safe=""), run=quote(run, safe=""))
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    return connection, url.hostname, port, path, key


def _attempt(target):
    """(outcome, turn) of one question, never longer than ATTEMPT_LIMIT_SECONDS
    whatever blocks: the socket timeout does not cover the name lookup. The
    worker never prints, and anything it raises is a refusal."""
    box = {}

    def ask():
        try:
            box["result"] = _request(target)
        except BaseException:  # noqa: BLE001 - not a network fault: waiting will not change it
            box["result"] = (REFUSED, UNREACHABLE)

    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    worker.join(ATTEMPT_LIMIT_SECONDS)
    return box.get("result", (NO_ANSWER, None))


def _request(target):
    import http.client

    connection, host, port, path, key = target
    conn = connection(host, port, timeout=HTTP_TIMEOUT_SECONDS)
    try:
        conn.request("GET", path, headers={"Authorization": f"Bearer {key}"})
        response = conn.getresponse()
        expected = response.length
        body = response.read(RESPONSE_MAX_BYTES)
    except (OSError, http.client.HTTPException):
        # Refused, reset, no route, a name that does not resolve, a timeout, a
        # broken reply: the backend may be restarting.
        return NO_ANSWER, None
    finally:
        conn.close()
    if 500 <= response.status <= 599:
        return NO_ANSWER, None
    if expected is not None and len(body) < min(expected, RESPONSE_MAX_BYTES):
        return NO_ANSWER, None  # cut off: the backend went away half way through
    if response.status == 404:
        return REFUSED, ("unknown", False, None, None)
    if response.status != 200:
        return REFUSED, UNREACHABLE
    return _read_answer(body)


def _read_answer(body: bytes):
    try:
        answer = json.loads(body.decode("utf-8"))
        tier = answer.get("tier")
    except (ValueError, AttributeError):
        return REFUSED, UNREACHABLE
    if tier not in ("owner", "share"):
        return REFUSED, UNREACHABLE
    kind = answer.get("kind") if answer.get("kind") in ("person", "visitor") else None
    # Only on a share answer: the reason chooses words, it never widens.
    if tier == "share" and answer.get("reason") == SEAT_REACH_OFF:
        kind = SEAT_REACH_OFF
    schedule = schedule_detail(answer) if tier == "share" else None
    turn = Turn((tier, answer.get("shell") is True, kind, schedule))
    rev = answer.get("commands_rev")
    if tier == "share" and isinstance(rev, str) and REV_SHAPE.fullmatch(rev):
        turn.commands_rev = rev
    turn.bound = not (tier == "owner" and answer.get("bound") is False)
    denied_rev = answer.get("denied_rev")
    if turn.bound and denied_rev is not None:
        turn.denied_rev = denied_rev if isinstance(denied_rev, str) else ""   # no copy has it
    return ANSWERED, turn


# ---- the run's note (trinity#5173) ----------------------------------------------------------

def _note_path(agent: str, run: str) -> str:
    digest = hashlib.sha256(f"{agent}\0{run}".encode("utf-8", "replace")).hexdigest()
    return os.path.join(NOTE_DIR, digest + ".json")


def _note_dir_is_real(create: bool) -> bool:
    """The note folder, only when it is the folder itself: a link anywhere on
    the way could lead into the home, where a shared person's file tools write."""
    try:
        if create:
            os.makedirs(NOTE_DIR, mode=0o700, exist_ok=True)
        st = os.lstat(NOTE_DIR)
    except OSError:
        return False
    return (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and os.path.realpath(NOTE_DIR) == os.path.normpath(NOTE_DIR))


def _read_note(agent: str, run: str):
    """This run's note, or None. Anything but a plain file this user wrote, with
    one name, for this agent and this run, counts as none."""
    if not _note_dir_is_real(create=False):
        return None
    try:
        fd = os.open(_note_path(agent, run), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid()
                or st.st_size > NOTE_MAX_BYTES):
            return None
        note = json.loads(os.read(fd, NOTE_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    if not isinstance(note, dict) or note.get("agent") != agent or note.get("run") != run:
        return None
    return note


def _note_times(note) -> dict:
    """The note's times that still count: `owner_at` (the owner's answer) and
    `waited_at` (the turn waited the full time), each a number no older than
    NOTE_MAX_AGE_SECONDS and not in the future."""
    now = time.time()
    times = {}
    for name in ("owner_at", "waited_at"):
        value = (note or {}).get(name)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and 0 <= now - value <= NOTE_MAX_AGE_SECONDS):
            times[name] = value
    return times


def _write_note(agent: str, run: str, fields: dict) -> None:
    """Replace this run's note. Never raises: a note that cannot be written is
    no note, and the turn keeps the rule it had."""
    temp = None
    try:
        if not _note_dir_is_real(create=True):
            return
        _prune_notes()
        final = _note_path(agent, run)
        temp = f"{final}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, json.dumps({"agent": agent, "run": run, **fields}).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(temp, final)
        temp = None
    except Exception:  # noqa: BLE001
        pass
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass


def _drop_note(agent: str, run: str) -> None:
    if not _note_dir_is_real(create=False):
        return
    try:
        os.unlink(_note_path(agent, run))
    except OSError:
        pass


def _prune_notes() -> None:
    """Remove notes no reader could use any more (bounded)."""
    now = time.time()
    try:
        with os.scandir(NOTE_DIR) as entries:
            for seen, entry in enumerate(entries):
                if seen >= NOTE_PRUNE_MAX_ENTRIES:
                    break
                try:
                    if now - entry.stat(follow_symlinks=False).st_mtime > NOTE_MAX_AGE_SECONDS:
                        os.unlink(entry.path)
                except OSError:
                    pass
    except OSError:
        pass


def turn_context():
    """(agent, execution id, container env) for the running turn; run is '' when
    there is no platform turn (a terminal or manual shell)."""
    claude_env = read_environ(os.getppid())
    run = claude_env.get("TRINITY_EXECUTION_ID") or ""
    if len(run) > MAX_ID_LEN:
        run = ""
    container = read_environ(1)
    agent = container.get("AGENT_NAME") or container.get("TRINITY_AGENT_NAME") or ""
    return agent, run, container


def held_commands():
    """(`command_allow_list`, the list this container holds). A file that cannot
    be read holds nothing, and says so in the log."""
    import command_allow_list as acl
    held = acl.load(ALLOW_LIST_PATH, HOME)
    if held["error"] == "unreadable":
        log_event("config_load_error", path=ALLOW_LIST_PATH, error="unreadable")
    return acl, held


# The guard has to answer within its registered timeout, so its own work on
# the agent's files stops here and a call it has not cleared by then is held
# like any path in a home held whole. The platform question that follows has
# its own network timeouts.
GUARD_LOCAL_SECONDS = 12


class OutOfTime(BaseException):
    """The guard's local decision ran past `GUARD_LOCAL_SECONDS`. Not an
    `Exception`, so no handler on the way swallows it into an answer."""


_DEADLINE = {"armed": False}


def _out_of_time(signum, frame) -> None:
    if _DEADLINE["armed"]:
        _DEADLINE["armed"] = False
        raise OutOfTime()


def within_deadline(work, fallback):
    """`work()`, or `fallback()` once `GUARD_LOCAL_SECONDS` have passed."""
    previous = signal.signal(signal.SIGALRM, _out_of_time)
    _DEADLINE["armed"] = True
    signal.setitimer(signal.ITIMER_REAL, GUARD_LOCAL_SECONDS)
    try:
        try:
            found = work()
            _DEADLINE["armed"] = False
            return found
        except OutOfTime:
            return fallback()
    finally:
        _DEADLINE["armed"] = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL if previous is None else previous)


def run_folders() -> tuple:
    """(folders, cause, where): the folders the agent runs scripts from, as
    its files really lie, why the home itself is among them when it is
    (trinity-enterprise#1579), and, for a `git_config` cause, the file and the
    setting the git reading stopped at (trinity-enterprise#1770; None
    otherwise). When they cannot be worked out every file is held, and the log
    says why."""
    import command_allow_list as acl
    error, where = None, None
    try:
        scan = acl.run_scan(HOME)
        folders, cause = acl.run_hold(HOME, resolve=True, scan=scan)
        where = scan.get("git_where") if cause == acl.RUN_GIT_CONFIG else None
    except Exception as e:  # noqa: BLE001 - not known is held, never open
        folders, cause, error = acl.run_every_file(os.path.realpath(HOME)), acl.RUN_UNREADABLE, type(e).__name__
    if cause in acl.RUN_NOT_KNOWN:
        log_event("run_folders_unknown", error=error or cause)
    return folders, cause, where


def run_cause_for(policy, verb: str, path: str, folders: tuple, cause) -> str:
    """The cause to tell, when it is the home's being held that refuses
    `path` and not a folder the agent's text or template names."""
    import command_allow_list as acl
    if not cause:
        return ""
    homes = {HOME.rstrip("/"), os.path.realpath(HOME)}
    named = [folder for folder in folders if folder.rstrip("/") not in homes]
    if cause in acl.RUN_NOT_KNOWN or policy.decide(policy.SHARE, verb, path, HOME, run_dirs=named).allowed:
        return cause
    return ""


def entry_line(entry: dict) -> str:
    """An entry as the agent would type it."""
    words = [entry.get("program") or "", entry.get("script") or ""] + list(entry.get("options") or [])
    return " ".join(word for word in words if word)


def command_refusal(verdict) -> str:
    """The fix for a line that is about an allowed command and is not one."""
    entry = verdict.entry or {}
    program = entry.get("program") or ""
    char = verdict.detail if verdict.detail.isprintable() and not verdict.detail.isspace() else "that"
    path = verdict.detail if verdict.code in ("wrong_path", "bare_name") else (
        program if program.startswith("/") else f"{HOME}/{program}")
    return COMMAND_FIXES[verdict.code].format(
        char=char, path=path, program=program, script=entry.get("script") or "",
        entry=entry_line(entry), state=ENTRY_STATES.get(verdict.detail, ENTRY_STATE_GENERIC))


def allowed_command(tool: str, tool_input: dict, cwd, rev, **fields) -> str:
    """A `Bash` call in a turn with no shell (trinity-enterprise#1637).

    Allows it when it is exactly one command the owner allows for every turn,
    a plain call, and this container's list is the platform's (`rev`). Refuses
    with the fix when the line is about an allowed command and is not one.
    Otherwise returns the sentence that names the allowed commands (empty with
    no list), for the caller's own refusal."""
    acl, held = held_commands()
    entries = held["entries"]
    if not entries:
        return ""
    command = tool_input.get("command")
    command = command if isinstance(command, str) else ""
    verdict = acl.check(command, entries, cwd=cwd, home=HOME)
    about = verdict.allowed or verdict.entry is not None
    if not rev:
        # The platform names no list for this turn (none stored, or the setting
        # is not offered): what this container still holds runs nothing and is
        # not mentioned.
        return ""
    if held["rev"] != rev:
        if about:
            deny(LIST_OUT_OF_DATE, tool=tool, verb="exec", code="allowed_commands_out_of_date", **fields)
        return ""
    if verdict.allowed:
        extra = acl.call_refusal(tool_input)
        if extra is None:
            # The entry, never the line: its arguments are a person's question,
            # and this log is readable in other people's turns.
            log_event("allowed_command", tool=tool, rule=entry_line(verdict.entry)[:80], **fields)
            allow()
        deny(COMMAND_BACKGROUND if extra.code == "background" else COMMAND_TOOL_OPTION.format(char=extra.char),
             tool=tool, verb="exec", code="allowed_command_" + extra.code,
             rule=entry_line(verdict.entry)[:80], **fields)
    if about:
        deny(command_refusal(verdict), tool=tool, verb="exec", code="allowed_command_" + verdict.code,
             rule=entry_line(verdict.entry)[:80], **fields)
    listed = "; ".join(f"`{entry_line(entry)[:LISTED_ENTRY_MAX]}`" for entry in entries[:LISTED_MAX])
    if len(entries) > LISTED_MAX:
        listed += f" and {len(entries) - LISTED_MAX} more"
    return ALLOWED_COMMANDS_FOLLOW.format(listed=listed)


def owner_keeps(rules, held: dict, tool: str, tool_input: dict, data: dict):
    """How this call meets the list of what only the owner may use (a key of
    DENIED_REFUSALS), or None."""
    paths, listed = held["paths"], held["tools"]
    if rules.tool_listed(listed, tool):
        return "tool"
    if tool in MCP_RESOURCE_TOOLS:
        server = tool_input.get("server")
        if isinstance(server, str) and server:
            if rules.tool_listed(listed, f"{MCP_PREFIX}{server}__any"):
                return "tool"
        elif any(name.startswith(MCP_PREFIX) for name in listed):
            return "tool"                    # a listing across every server
    cwd = data.get("cwd")
    transcript = data.get("transcript_path")
    own = transcript[:-len(".jsonl")] if isinstance(transcript, str) and transcript.endswith(".jsonl") else ""
    if tool in SHELL_TOOLS:
        command = tool_input.get("command")
        if (rules.shell_names(command, paths, cwd=cwd, home=HOME, own_session=own)
                or rules.shell_names_tool(command, listed)):
            return "command"
        return "above" if rules.shell_takes_above(command, paths, cwd=cwd, home=HOME) else None
    if tool.startswith(MCP_PREFIX) or tool in MCP_RESOURCE_TOOLS:
        # The platform's own tools are held by the backend's routes.
        if is_platform_mcp_tool(tool) or tool_input.get("server") == PLATFORM_MCP_SERVER:
            return None
        return "argument" if rules.value_names(tool_input, paths, home=HOME, own_session=own) else None
    places = rules.roots(paths, HOME) + (DENIED_LIST_PATH,)   # nor the list itself
    if tool in SEARCH_TOOLS:
        raw = tool_input.get("path")
        raw = raw if isinstance(raw, str) and raw.strip(CLI_TRIM) else ""
        name_filter = tool_input.get("pattern" if tool == "Glob" else "glob")
        if isinstance(name_filter, str) and _escapes_root(name_filter):
            return "search"
        for root in spellings(raw, cwd) if raw else dict.fromkeys((HOME, cwd if isinstance(cwd, str) else HOME)):
            if (rules.held(places, root, above=True) or rules.history(root, HOME, own, above=True)
                    or rules.second_name(places, root) or rules.tree_reaches(places, root)):
                return "search"
        return None
    for _verb, raw in targets(tool, tool_input):
        for path in spellings(raw, cwd):
            if rules.held(places, path) or rules.history(path, HOME, own) or rules.second_name(places, path):
                return "path"
    return None


def hold_to_the_owners_list(tool: str, tool_input: dict, data: dict):
    """Refuse a call that meets what the owner keeps for themselves, unless the
    turn is the owner's own (trinity-enterprise#1636). Answers `(turn, rev)`:
    the platform's answer when it was asked for, so nobody asks twice, and the
    revision of the list this container holds."""
    import denied_access as rules
    held = rules.load(DENIED_LIST_PATH)
    if held["error"] == "unreadable":
        log_event("config_load_error", path=DENIED_LIST_PATH, error="unreadable")
    if not held["paths"] and not held["tools"]:
        return None, held["rev"]
    met = within_deadline(lambda: owner_keeps(rules, held, tool, tool_input, data), lambda: "not_checked")
    if met is None:
        return None, held["rev"]
    agent, run, container = turn_context()
    if not run:
        return None, held["rev"]   # no platform turn: a terminal or manual shell
    turn = ask_turn(container, agent, run)
    tier = turn[0]
    bound, rev = getattr(turn, "bound", True), getattr(turn, "denied_rev", None)
    if tier == "unreachable" or getattr(turn, "reused", False):
        deny({"path": COULD_NOT_CHECK, "search": COULD_NOT_CHECK, "command": COULD_NOT_CHECK_COMMAND,
              "above": COULD_NOT_CHECK_COMMAND}.get(
            met, COULD_NOT_CHECK_TOOL), tool=tool, tier=tier, code="tier_unreachable")
    if tier in ("owner", "share") and (not bound or rev is None):
        return turn, held["rev"]   # the owner's own, or a platform that holds no list
    if tier in ("owner", "share") and rev not in (held["rev"], REV_NOT_KNOWN):
        refuse_out_of_date(tool, tier)
    deny(DENIED_REFUSALS[met], tool=tool, tier=tier, rule=met, code="denied_access")


def refuse_out_of_date(tool: str, tier: str) -> None:
    deny(DENIED_LIST_OUT_OF_DATE, tool=tool, tier=tier, code="denied_access_out_of_date")


def guard_shell(tool: str, tool_input: dict = None, *, cwd=None, verb: str = "exec", turn=None,
                denied_rev=None) -> None:
    """The shell (and anything as strong): allow only a turn the platform says
    may use it, or one command the owner allows for every turn. `turn` is the
    platform's answer when it was already asked for, `denied_rev` the revision
    of the owner's own list this container holds."""
    agent, run, container = turn_context()
    if not run:
        allow()  # no platform turn: a terminal or manual shell
    turn = turn or ask_turn(container, agent, run)
    tier, shell, kind, schedule = turn
    wanted = getattr(turn, "denied_rev", None)
    if shell and wanted not in (None, denied_rev, REV_NOT_KNOWN):
        refuse_out_of_date(tool, tier)   # this container does not hold the list yet
    if shell:
        allow()
    if tier == "unreachable":
        deny(COULD_NOT_CHECK_TOOL if verb == "mcp" else COULD_NOT_CHECK_COMMAND,
             tool=tool, verb=verb, tier=tier, code="tier_unreachable")
    # Only a turn the platform rated: an unknown one runs nothing.
    listed = ""
    if verb == "exec" and tier == "share":
        listed = allowed_command(tool, tool_input or {}, cwd if isinstance(cwd, str) else None,
                                 getattr(turn, "commands_rev", None), tier=tier, turn_kind=kind)
    if schedule:
        deny_for_schedule(schedule, "mcp" if verb == "mcp" else "shell", tail=listed,
                          tool=tool, verb=verb, tier=tier, turn_kind=kind)
    if verb == "mcp":
        reason, code = {
            "visitor": (MCP_VISITOR_OFF, "mcp_visitor_off"),
            SEAT_REACH_OFF: (MCP_SEAT_REACH_OFF, "mcp_seat_reach_off"),
        }.get(kind, (MCP_OWNER_ONLY, "mcp_owner_only"))
    else:
        reason, code = {
            "visitor": (SHELL_VISITOR_OFF, "shell_visitor_off"),
            SEAT_REACH_OFF: (SHELL_SEAT_REACH_OFF, "shell_seat_reach_off"),
        }.get(kind, (SHELL_OWNER_ONLY, "shell_owner_only"))
    # `kind` is the spool record's own field (trinity-enterprise#165): the turn's
    # kind is `turn_kind`.
    deny(reason + listed, tool=tool, verb=verb, tier=tier, turn_kind=kind, code=code)


def is_platform_mcp_tool(tool: str) -> bool:
    """A tool of the platform's own `trinity` MCP server (a reserved name the
    owner cannot redefine). Claude Code names tools `mcp__<server>__<tool>`, so a
    server called `trinity_` or `trinity__x` shares the prefix; neither leaves a
    remainder that is one plain tool name."""
    rest = tool[len(PLATFORM_MCP_PREFIX):] if tool.startswith(PLATFORM_MCP_PREFIX) else ""
    return bool(rest) and not rest.startswith("_") and "__" not in rest


def main() -> None:
    data = read_stdin_json()
    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    turn, denied_rev = hold_to_the_owners_list(tool, tool_input, data)
    if tool in SHELL_TOOLS:
        guard_shell(tool, tool_input, cwd=data.get("cwd"), turn=turn, denied_rev=denied_rev)
    if tool.startswith(MCP_PREFIX):
        # The platform's server is fenced per route by the backend, which reads
        # this turn from the request header. Any other server is the owner's,
        # and a filesystem or exec server is the shell by another name.
        if is_platform_mcp_tool(tool):
            allow()
        guard_shell(tool, verb="mcp", turn=turn, denied_rev=denied_rev)
    if tool in MCP_RESOURCE_TOOLS:
        # Only the platform's own server is fenced elsewhere (per route, by the
        # backend); a resource read or a listing across every server is the
        # owner's server like any other `mcp__*` call.
        if (tool_input.get("server") or "") == PLATFORM_MCP_SERVER:
            allow()
        guard_shell(tool, verb="mcp", turn=turn, denied_rev=denied_rev)
    pairs = targets(tool, tool_input)
    if not pairs and tool not in SEARCH_TOOLS:
        allow()

    import file_path_policy as policy

    # trinity-enterprise#1637: while the owner allows commands for every turn,
    # the folders they run from are owner tier to change. Reads are untouched,
    # so only a write looks the list up.
    # trinity-enterprise#1579: so are the agent's `scripts` folder and the
    # folder a link of that name leads to, and the other folders the agent runs
    # scripts from, with or without a list. While a list or a `scripts` folder
    # exists, a file with a second name is not written; otherwise, not when
    # that name is held.
    local = {"runs": {}, "run_cause": None, "run_where": None, "acl": None, "scripts": ()}

    def decide() -> list:
        locks, lock_dirs, runs, acl, scripts, scripts_exist = {}, (), {}, None, (), False
        if tool in WRITE_TOOLS:
            acl, held = held_commands()
            local["acl"] = acl
            if held["entries"]:
                lock_dirs = acl.lock_dirs(held["entries"], HOME, resolve=True)
                locks = {"owner_dirs": lock_dirs, "lock_hidden": True}
            scripts = local["scripts"] = policy.run_folder_targets(HOME, os.path.realpath)
            scripts_exist = any(os.path.lexists(os.path.join(HOME, name)) for name in policy.RUN_FOLDERS)
            folders, local["run_cause"], local["run_where"] = run_folders()
            if folders:
                runs = local["runs"] = {"run_dirs": folders}

        refused = []
        for verb, path in [(verb, path) for verb, raw in pairs for path in spellings(raw, data.get("cwd"))]:
            # With the folder of any file there whose name a run folder holds.
            ran = {"run_dirs": acl.run_dirs_at(path, runs["run_dirs"])} if runs else {}
            decision = policy.decide(policy.SHARE, verb, path, HOME, **ran, **locks)
            in_scripts = tool in WRITE_TOOLS and policy.in_run_folder(path, HOME, verb=verb, linked=scripts)
            if not decision.allowed:
                rule = decision.code
                bare = policy.decide(policy.SHARE, verb, path, HOME).allowed
                if locks and bare and not policy.decide(policy.SHARE, verb, path, HOME, **locks).allowed:
                    # Held by the allowed commands (a run folder may hold it
                    # too): name which of their locks.
                    rule = policy.lock_rule(verb, path, HOME, **locks) or COMMAND_LOCK
                elif (ran and bare) or (in_scripts and rule == policy.OWNER_TIER):
                    rule = RUN_FOLDER   # held because the agent runs it
                refused.append((verb, path, rule))
            elif in_scripts:
                refused.append((verb, path, RUN_FOLDER))
            elif tool in WRITE_TOOLS and hard_linked(path) and (
                    locks or scripts_exist or second_name_held(policy, acl, path, runs)):
                # A second name for a file in a locked folder (package caches link
                # into environments): writing it here would change it there.
                # While a list or a `scripts` folder exists, every such file;
                # otherwise one whose other name is held, by name or as a run folder.
                refused.append((verb, path, HARD_LINKED))
            elif tool in WRITE_TOOLS and tool_loaded(path):
                # What only the disk shows: one walk of the home per call,
                # shared with the agent server; a walk that cannot be done holds.
                refused.append((verb, path, TOOL_LOADED))
        return refused

    def tool_loaded(path: str) -> bool:
        walker = local["acl"]
        if "tool_targets" not in local:
            local["tool_targets"] = walker.held_link_targets(os.path.realpath(HOME), policy.is_code_loader)
        rule = walker.tool_loaded_rule(path, local["tool_targets"])
        if rule == walker.TOOL_NOT_CHECKED:
            log_event("tool_loaded_unknown", path=path)
        return rule is not None

    def held_whole() -> list:
        # Out of time: every path of this call is held, as in a home whose
        # folders could not be worked out.
        import command_allow_list as acl
        local["acl"] = acl
        log_event("run_folders_unknown", error="deadline")
        local["runs"] = {"run_dirs": acl.run_every_file(os.path.realpath(HOME))}
        local["run_cause"] = acl.RUN_OVER_LIMIT
        return [(verb, raw, RUN_FOLDER) for verb, raw in pairs] or [("read", HOME, RUN_FOLDER)]

    refused = within_deadline(decide, held_whole)
    runs, run_cause, acl, scripts = local["runs"], local["run_cause"], local["acl"], local["scripts"]
    if tool in SEARCH_TOOLS and not refused:
        searched = search_refusal(policy, tool, tool_input, data.get("cwd"))
        if searched:
            refused.append(searched)
    if not refused:
        allow()

    agent, run, container = turn_context()
    if not run:
        allow()  # no platform turn: a terminal or manual shell
    tier, _, kind, schedule = turn or ask_turn(container, agent, run)
    verb, path, code = refused[0]
    if tier == "owner":
        log_event("turn_tier_owner", tool=tool, verb=verb, path=path)
        allow()
    if tier == "unreachable":
        deny(COULD_NOT_CHECK, tool=tool, verb=verb, path=path, tier=tier, code="tier_unreachable")
    search = code == SEARCH_OWNER_TIER
    if schedule:
        deny_for_schedule(schedule, "search" if search else "path",
                          tool=tool, verb=verb, path=path, tier=tier, rule=code, turn_kind=kind)
    if code == RUN_FOLDER:
        if policy.in_run_folder(path, HOME, verb=verb, linked=scripts):
            deny(RUN_FOLDER_OWNER_ONLY, tool=tool, verb=verb, path=path, tier=tier, rule=code,
                 code="owner_only_run_folder")
        held = acl.run_dirs_at(path, runs["run_dirs"]) if runs else ()
        cause = run_cause_for(policy, verb, path, held, run_cause)
        if cause:
            deny(OWNER_ONLY.rstrip() + " " + acl.run_cause_text(cause, local["run_where"]), tool=tool, verb=verb, path=path, tier=tier,
                 rule=code, cause=cause, code="owner_only_run_folder")
        deny(RUN_FILES_OWNER_ONLY, tool=tool, verb=verb, path=path, tier=tier, rule=code,
             code="owner_only_run_folder")
    if code == COMMAND_LOCK:
        deny(COMMAND_FOLDER_OWNER_ONLY, tool=tool, verb=verb, path=path, tier=tier, rule=code,
             code="owner_only_command_folder")
    if code == HIDDEN_LOCK:
        deny(HIDDEN_PATH_OWNER_ONLY, tool=tool, verb=verb, path=path, tier=tier, rule=code,
             code="owner_only_hidden_path")
    deny(SEARCH_OWNER_ONLY if search else OWNER_ONLY,
         tool=tool, verb=verb, path=path, tier=tier, rule=code,
         code="owner_only_search" if search else "owner_only_path")


def entry() -> None:
    """Run the hook and leave with exactly 0 or 2 (trinity#5173). `os._exit`
    because a lookup thread still blocked at exit could hold stdio and turn
    `sys.exit(2)` into an abort, and Claude Code lets the tool run on any code
    but 2."""
    try:
        run_hook(main)
        code = 0
    except SystemExit as exc:
        code = 0 if exc.code in (0, None) else 2
    except BaseException:  # noqa: BLE001 - fail closed, whatever happened
        code = 2
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)


if __name__ == "__main__":
    entry()
