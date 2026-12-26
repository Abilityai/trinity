"""Remove stored Gemini CLI and Codex conversations nobody can continue (trinity-enterprise#1845).

Run by the backend's session sweep (``services/runtime_conversation_sweep.py``)
over docker exec, as ``developer``::

    python3 -I conversation_prune.py --store=gemini|codex --keep=<id>,<id> ...

The backend decides which store is this agent's and what is kept: every
conversation a person, a Workspace thread, a room or the agent's own chat can
continue, and for Codex the threads an execution row names. This script knows the
two file formats and nothing else. It lives in the image on purpose: an image
that has it also publishes the agent's own conversation id for these runtimes
(``chat_session_marker``), so a missing script means "remove nothing".

It removes only what it recognises in full and what has been idle for 24 hours,
longer than any turn. Anything else stays and is counted. It prints counts, never
a name or a text. Standalone: stdlib only, no import from ``agent_server``.
"""

import argparse
import json
import os
import re
import shutil
import stat
import sys
import time

HOME = "/home/developer"
MIN_IDLE_SECONDS = 24 * 3600

_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_UUID_RE = re.compile(_ID)
_GEMINI_FILE_RE = re.compile(r"session-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-([0-9a-f]{8})\.jsonl?")
_CODEX_FILE_RE = re.compile(rf"rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-({_ID})\.jsonl")

# Read bounds. A file past them is not recognised, so it stays.
_MAX_FIRST_LINE = 1024 * 1024
_MAX_LEFTOVER = 256 * 1024
_MAX_JSON_FILE = 64 * 1024 * 1024

_META_KEYS = {"sessionId", "projectHash", "startTime", "lastUpdated", "kind"}


def _counts() -> dict:
    return {"removed": 0, "kept": 0, "young": 0, "unknown": 0, "errors": 0}


def _is_dir(path: str) -> bool:
    """A real directory. A link is never followed."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _real_dir_under(home: str, *parts: str):
    """``home/parts`` when every step is a real directory, else None."""
    path = home
    for part in parts:
        path = os.path.join(path, part)
        if not _is_dir(path):
            return None
    return path


def _names(path: str) -> list:
    try:
        return sorted(os.listdir(path))
    except FileNotFoundError:
        return []


def _newest(path: str) -> float:
    """The latest change in ``path``, contents included."""
    newest = os.lstat(path).st_mtime
    if _is_dir(path):
        for folder, dirs, files in os.walk(path):
            for name in dirs + files:
                newest = max(newest, os.lstat(os.path.join(folder, name)).st_mtime)
    return newest


def _remove(path: str) -> None:
    try:
        if _is_dir(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except FileNotFoundError:
        pass


def _json(line):
    try:
        return json.loads(line)
    except (ValueError, RecursionError):
        return None


def _first_line(path: str):
    with open(path, "rb") as fh:
        line = fh.readline(_MAX_FIRST_LINE)
    return line if line.endswith(b"\n") else None


# --- Gemini CLI ---------------------------------------------------------------

def _gemini_id(path: str):
    """The full conversation id a session file states, or None."""
    if path.endswith(".json"):
        if os.path.getsize(path) > _MAX_JSON_FILE:
            return None
        with open(path, "rb") as fh:
            record = _json(fh.read())
    else:
        record = _json(_first_line(path) or b"")
    session_id = record.get("sessionId") if isinstance(record, dict) else None
    if isinstance(session_id, str) and _UUID_RE.fullmatch(session_id):
        return session_id
    return None


def _is_leftover(path: str) -> bool:
    """The file a continued turn leaves behind: the metadata line and one
    ``$set`` whose only message is the CLI's own context text. Exact, so a file
    with one word of a person or the agent in it is never one."""
    if not path.endswith(".jsonl") or os.path.getsize(path) > _MAX_LEFTOVER:
        return False
    with open(path, "rb") as fh:
        lines = fh.read().split(b"\n")
    if len(lines) != 3 or lines[2]:
        return False
    meta, update = _json(lines[0]), _json(lines[1])
    if not isinstance(meta, dict) or set(meta) != _META_KEYS or meta["kind"] != "main":
        return False
    if not isinstance(update, dict) or set(update) != {"$set"}:
        return False
    change = update["$set"]
    if not isinstance(change, dict) or set(change) != {"messages", "lastUpdated"}:
        return False
    messages = change["messages"]
    if not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict):
        return False
    message = messages[0]
    content = message.get("content")
    if set(message) != {"id", "timestamp", "type", "content"} or message["type"] != "user":
        return False
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return False
    text = content[0].get("text")
    return (
        set(content[0]) == {"text"}
        and isinstance(text, str)
        and text.startswith("<session_context>")
        and text.endswith("</session_context>")
        and text.count("</session_context>") == 1
    )


def _holds_messages(path: str) -> bool:
    """A file with at least one recorded message of its own."""
    with open(path, "rb") as fh:
        for line in fh:
            record = _json(line)
            if isinstance(record, dict) and record.get("type") in ("user", "gemini"):
                return True
    return False


def _gemini_artifacts(project: str, session_id: str) -> list:
    """What the CLI stores beside one conversation: saved tool outputs, its log,
    its plans, and the same for each of its subagents."""
    children = os.path.join(project, "chats", session_id)
    ids = [session_id]
    if _is_dir(children):
        ids += [
            stem for stem, ext in map(os.path.splitext, _names(children))
            if ext in (".json", ".jsonl") and _UUID_RE.fullmatch(stem)
        ]
    paths = []
    for one in ids:
        if _is_dir(os.path.join(project, "tool-outputs")):
            paths.append(os.path.join(project, "tool-outputs", f"session-{one}"))
        if _is_dir(os.path.join(project, "logs")):
            paths.append(os.path.join(project, "logs", f"session-{one}.jsonl"))
        paths.append(os.path.join(project, one))
    paths.append(children)
    return [p for p in paths if os.path.lexists(p)]


def _prune_gemini_project(project: str, keep: set, cutoff: float, out: dict) -> None:
    chats = os.path.join(project, "chats")
    kept_short = {i[:8] for i in keep}
    by_id = {}
    for name in _names(chats):
        path = os.path.join(chats, name)
        if _UUID_RE.fullmatch(name) and _is_dir(path):
            continue  # a conversation's subagents; they go with it
        match = _GEMINI_FILE_RE.fullmatch(name)
        try:
            session_id = _gemini_id(path) if match and _is_file(path) else None
        except OSError:
            session_id = None
        if session_id is None or session_id[:8] != match.group(1):
            out["unknown"] += 1
            continue
        by_id.setdefault(session_id, []).append(path)

    for session_id, paths in by_id.items():
        try:
            if session_id[:8] in kept_short:
                _prune_leftovers(paths, session_id in keep, cutoff, out)
                continue
            artifacts = _gemini_artifacts(project, session_id)
            if max(map(_newest, artifacts + paths)) > cutoff:
                out["young"] += len(paths)
                continue
            # The conversation file goes last: a run that dies halfway finds it
            # again and finishes.
            for path in artifacts + paths:
                _remove(path)
            out["removed"] += len(paths)
        except OSError:
            out["errors"] += 1


def _prune_leftovers(paths: list, is_kept: bool, cutoff: float, out: dict) -> None:
    leftovers = [p for p in paths if _is_leftover(p)] if is_kept else []
    if not any(_holds_messages(p) for p in paths if p not in leftovers):
        leftovers = []
    out["kept"] += len(paths) - len(leftovers)
    for path in leftovers:
        if _newest(path) > cutoff:
            out["young"] += 1
        else:
            _remove(path)
            out["removed"] += 1


def prune_gemini(home: str, keep: set, cutoff: float) -> dict:
    out = _counts()
    root = _real_dir_under(home, ".gemini", "tmp")
    for name in _names(root) if root else []:
        project = os.path.join(root, name)
        if not _is_dir(project) or not _is_dir(os.path.join(project, "chats")):
            continue
        # By the folder's own statement, not its name: the CLI calls the home's
        # folder `developer`, `developer-1`, ...
        marker = os.path.join(project, ".project_root")
        try:
            if not _is_file(marker):
                continue
            with open(marker, encoding="utf-8") as fh:
                if fh.read(4096).strip() != home:
                    continue
            _prune_gemini_project(project, keep, cutoff, out)
        except (OSError, UnicodeDecodeError):
            out["errors"] += 1
    return out


# --- Codex --------------------------------------------------------------------

def _raise(error: OSError) -> None:
    raise error


def prune_codex(home: str, keep: set, cutoff: float) -> dict:
    out = _counts()
    root = _real_dir_under(home, ".tmp", "codex", "sessions")
    if root is None:
        return out
    threads, links, unread = {}, {}, set()
    try:
        for folder, _dirs, files in os.walk(root, onerror=_raise):
            for name in files:
                path = os.path.join(folder, name)
                match = _CODEX_FILE_RE.fullmatch(name)
                line = _first_line(path) if match and _is_file(path) else None
                meta = _json(line or b"")
                payload = meta.get("payload") if isinstance(meta, dict) else None
                if not isinstance(payload, dict) or payload.get("id") != match.group(1):
                    # Compressed (`.jsonl.zst`), renamed or damaged.
                    out["unknown"] += 1
                    unread.update(_UUID_RE.findall(name)[-1:] or [None])
                    continue
                thread = match.group(1)
                threads.setdefault(thread, []).append(path)
                # A fork or a subagent names the thread it came from in its
                # first line. The instructions text is dropped first: it is prose.
                payload.pop("base_instructions", None)
                for other in set(_UUID_RE.findall(json.dumps(payload))) - {thread}:
                    links.setdefault(thread, set()).add(other)
                    links.setdefault(other, set()).add(thread)
    except OSError:
        # Half a picture of who refers to whom removes nothing.
        out["errors"] += 1
        return out

    kept, queue = set(), list(keep)
    while queue:
        one = queue.pop()
        if one not in kept:
            kept.add(one)
            queue.extend(links.get(one, ()))

    if None in unread or unread & kept:
        # A kept thread may name another one in a file that cannot be read.
        out["kept"] += sum(map(len, threads.values()))
        return out

    for thread, paths in threads.items():
        try:
            if thread in kept:
                out["kept"] += len(paths)
            elif max(map(_newest, paths)) > cutoff:
                out["young"] += len(paths)
            else:
                for path in paths:
                    _remove(path)
                out["removed"] += len(paths)
        except OSError:
            out["errors"] += 1
    return out


def _conversation_ids(value: str) -> list:
    ids = value.split(",")
    if not all(map(_UUID_RE.fullmatch, ids)):
        raise argparse.ArgumentTypeError("not a conversation id")
    return ids


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--home", default=HOME)
    parser.add_argument("--store", required=True, choices=["gemini", "codex"])
    parser.add_argument("--keep", action="append", default=[], type=_conversation_ids)
    args = parser.parse_args(argv)
    prune = prune_gemini if args.store == "gemini" else prune_codex
    keep = {one for ids in args.keep for one in ids}
    print(json.dumps(prune(args.home, keep, time.time() - MIN_IDLE_SECONDS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
