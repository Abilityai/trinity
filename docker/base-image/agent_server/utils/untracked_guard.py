"""Keep the live copy of a file that was taken out of Git
(abilityai/trinity-enterprise#1845).

An agent's home is its repository, and the platform takes files out of the index
when a new ignore rule covers them: stored conversations, uploaded documents,
credentials. The live file stays on disk, but Git no longer protects it, because
an ignored file is one Git may overwrite:

- a rebase or a pull onto a remote that still tracks the file checks the old
  copy out over the live one, then replays the removal and deletes it. Exit 0;
- `git stash push` puts the committed copy back over the live file, and
  `git stash pop` leaves it tracked again, so the next `git add -A` commits it;
- a hard reset overwrites it.

`keep_untracked_files` is the one answer. Before the operation, every file that
is on disk, ignored, not in the index, and tracked by a commit involved is
hard-linked into the git directory. Afterwards it is put back where it is
missing or where Git wrote its own copy, and taken out of the index again.

What was taken out here stays out. A hard reset also brings back the old ignore
list, under which the next `git add -A` would commit the live file, new turns
included; such a path gets a line in `.git/info/exclude`, which is local and
weaker than any `.gitignore` rule. A file the repository started to ship is the
opposite case and is left to Git; a local copy it would have replaced is set
aside in the agent's backup folder (not so for `CODEX_LOGIN_FILES`, below). A
hard reset also gets the paths that are ignored before it, so files no commit
ever held do not become untracked ones.

By STATE, not by name: whatever the platform, a Push or the agent untracked is
covered, also under an ignore rule added tomorrow. One exception, by name: the
files in `CODEX_LOGIN_FILES`, which the agent server never commits whatever the
ignore rules say, are kept also where no rule ignores them, and where the
repository gains one of its own (abilityai/trinity-enterprise#1901). A file that
is still in the index is not held, a login file included: Git treats it as any
tracked file. Nor is an ignored file whose own path becomes a folder, or whose
folder becomes a file or a link, in the repository.

Fails CLOSED. A file that cannot be held stops the operation (`HoldError`)
before Git runs. A file that cannot be put back stays in the hold, the caller
reports it, and the next operation puts it back first.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Set

from .registered_run import run_registered

logger = logging.getLogger(__name__)

# Codex's login files in the CLI's default folder. `routers/git.py` takes them out
# of the index after it stages. Equal to the backend's
# `personal_files._CODEX_LOGIN_FILES` (parity-tested).
CODEX_LOGIN_FILES = (".codex/auth.json", ".codex/.credentials.json")

HOLD_DIR_NAME = "trinity-held-files"
# Inside it: the files, and what to do with them. The list is written first and
# removed last, so an operation cut short anywhere is finished by the next one.
_FILES = "files"
_LIST = "list.json"

# Where a file goes that cannot have its own place back: never synced, and the
# Files tab shows it to the owner only (`file_path_policy.py`), which a changed
# name beside the original would not.
KEPT_DIR = ".trinity/backup/kept-files"
# Used when the repository brought a file or a link in that folder's place.
_KEPT_IN_GIT = ".git/trinity-kept-files"

_TIMEOUT_SECONDS = 60
# Paths per `git ls-files` call; far below the kernel's argument limit.
_BATCH = 200

# Homes with a hold open. An operation that calls another guarded one (a stash
# around a rebase) holds once, at the outermost level. Every caller runs under
# the router's `_REPO_LOCK`, so this is never touched by two threads.
_ACTIVE: Set[str] = set()


class HoldError(RuntimeError):
    """A file could not be held, or not be put back. The text is the platform's
    own (never git output), so it is safe to show to the owner."""


def _reason(exc: BaseException) -> str:
    return (getattr(exc, "strerror", None) or type(exc).__name__)


def _git(home_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return run_registered(["git", *args], cwd=str(home_dir), timeout=_TIMEOUT_SECONDS,
                          raw=True)


def _out(result: subprocess.CompletedProcess) -> str:
    return os.fsdecode(result.stdout).strip()


def _paths(home_dir: Path, *args: str) -> List[str]:
    result = _git(home_dir, *args)
    if result.returncode != 0:
        raise HoldError(f"git {args[0].lstrip('-')} exited {result.returncode}")
    return [path for path in os.fsdecode(result.stdout).split("\0") if path]


def _among(home_dir: Path, flags: Iterable[str], paths: List[str]) -> List[str]:
    """`git ls-files <flags>` restricted to exactly these paths. Exactly: a path
    that is a directory by now would answer with everything below it."""
    found: List[str] = []
    for start in range(0, len(paths), _BATCH):
        found += _paths(
            home_dir, "--literal-pathspecs", "ls-files", *flags,
            "--exclude-standard", "-z", "--", *paths[start:start + _BATCH],
        )
    asked = set(paths)
    return [path for path in found if path in asked]


def _git_path(home_dir: Path, name: str) -> Path:
    plain = home_dir / ".git"
    if plain.is_dir():
        return plain / name
    result = _git(home_dir, "rev-parse", "--git-path", name)
    if result.returncode != 0:
        raise HoldError("the git directory could not be read")
    return home_dir / _out(result)


def _is_file(path: Path) -> bool:
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) or stat.S_ISLNK(mode)


def _exists(home_dir: Path, ref: str) -> bool:
    return _git(home_dir, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}").returncode == 0


def _copy(source: Path, target: Path) -> None:
    """In a new folder of our own first: in a folder others can write to, a known
    name could be a link they put there."""
    part = Path(tempfile.mkdtemp(prefix=".trinity-", dir=target.parent))
    try:
        shutil.copy2(source, part / "file", follow_symlinks=False)
        os.replace(part / "file", target)
    finally:
        shutil.rmtree(part, ignore_errors=True)


def _link(source: Path, held: Path) -> None:
    """A hard link: a program that has the file open goes on writing into the
    held one. A mounted folder inside the home is another file system, where
    only a copy is possible. Any other refusal is one."""
    if source.is_symlink():
        os.symlink(os.readlink(source), held)
        return
    try:
        os.link(source, held)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _copy(source, held)


def _move(held: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(held, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _copy(held, target)
        held.unlink()


def _write_list(root: Path, todo: Dict[str, Any]) -> None:
    part = root / (_LIST + ".part")
    part.write_text(json.dumps(todo), encoding="ascii")
    os.replace(part, root / _LIST)


def _hold(home_dir: Path, root: Path, refs: Iterable[str], reset: bool) -> None:
    """Link the files at risk into `root`. `ours` are those that were taken out
    of Git HERE, as opposed to files only the other side has."""
    in_targets: Set[str] = set()
    ours: Set[str] = set()
    if _exists(home_dir, "HEAD"):
        ours.update(_paths(home_dir, "ls-tree", "-r", "-z", "--name-only", "HEAD"))
    for ref in refs:
        if not _exists(home_dir, ref):
            raise HoldError(f"{ref} is not known here")
        in_targets.update(_paths(home_dir, "ls-tree", "-r", "-z", "--name-only", ref))
        base = _git(home_dir, "merge-base", "HEAD", ref)
        if base.returncode == 0:
            ours.update(_paths(home_dir, "ls-tree", "-r", "-z", "--name-only", _out(base)))
            ours.update(_paths(home_dir, "log", "--no-renames", "--name-only",
                               "--format=", "-z", f"{ref}..HEAD"))
    # A login file is the agent's own, never one the repository ships. The place
    # keeps the live copy; the repository's stays readable in its history.
    ours.update(in_targets.intersection(CODEX_LOGIN_FILES))
    on_disk = sorted(p for p in in_targets | ours if _is_file(home_dir / p))
    # `-o -i`: on disk, not in the index, and ignored.
    wanted = _among(home_dir, ("-o", "-i"), on_disk)
    # A login file no rule ignores: Git refuses to write over one, and the
    # `git clean` after a reset deletes one.
    wanted += _among(home_dir, ("-o",), [
        p for p in CODEX_LOGIN_FILES
        if _is_file(home_dir / p) and (reset or p in in_targets | ours)])
    # `!! path`, a directory once and with a trailing slash when a rule covers it.
    ignored = [entry[3:] for entry in _paths(
        home_dir, "status", "--porcelain", "-z", "--no-renames", "--ignored=matching",
        "--untracked-files=all") if entry.startswith("!! ")] if reset else []
    if not wanted and not ignored:
        return
    (root / _FILES).mkdir(parents=True)
    _write_list(root, {"paths": wanted, "ours": sorted(ours.intersection(wanted)),
                       "ignored": ignored})
    for rel in wanted:
        held = root / _FILES / rel
        try:
            held.parent.mkdir(parents=True, exist_ok=True)
            _link(home_dir / rel, held)
        except OSError as exc:
            raise HoldError(f"{rel!a}: {_reason(exc)}") from exc
    # A local commit that ADDED the file is replayed onto a tree without it, and
    # Git refuses to write over an existing file there. The hold has it by now.
    # So too for a login file: the rule that ignores it may be an uncommitted
    # one, which a stash takes away before Git gets there.
    for rel in wanted:
        if rel not in in_targets or rel in CODEX_LOGIN_FILES:
            (home_dir / rel).unlink()


def _read_list(root: Path) -> Dict[str, Any]:
    """The work list. One that cannot be used is made again from the held files,
    all counted as taken out here."""
    try:
        todo = json.loads((root / _LIST).read_text(encoding="ascii"))
        if all(isinstance(todo[key], list) and all(isinstance(rel, str) for rel in todo[key])
               for key in ("paths", "ours", "ignored")):
            return todo
    except (OSError, ValueError, KeyError, TypeError):
        pass
    held: List[str] = []
    for folder, folders, names in os.walk(root / _FILES):
        links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
        held += [os.path.relpath(os.path.join(folder, name), root / _FILES)
                 for name in names + links]
    return {"paths": sorted(held), "ours": sorted(held), "ignored": []}


def _git_wrote(home_dir: Path, path: Path) -> bool:
    """Is this file's content a version Git has stored? Asked as it is and as Git
    would store it: a checkout may have changed the line ends."""
    for flags in ((), ("--no-filters",)):
        blob = _git(home_dir, "hash-object", *flags, "--", str(path))
        if blob.returncode != 0 or _git(
                home_dir, "cat-file", "-e", _out(blob)).returncode == 0:
            return True
    return False


def _held_copy_wins(home_dir: Path, rel: str, held: Path) -> bool:
    current = home_dir / rel
    if not os.path.lexists(current) or held.is_symlink() or current.is_symlink():
        return True
    if _git_wrote(home_dir, current):
        return True
    # A program wrote it while Git ran. Its version is the newer one, except for
    # an append-only log whose file had vanished: there it holds one line, and
    # the held copy holds the conversation.
    return rel.endswith(".jsonl") and held.stat().st_size > current.stat().st_size


def _taken(home_dir: Path, rel: str) -> bool:
    """Does the place lead somewhere else now: a folder where the file was, or a
    file or a symlink where one of its folders was? Writing through a symlink
    the repository brought would put the file wherever it points."""
    parts = Path(rel).parts
    for count in range(1, len(parts) + 1):
        path = home_dir.joinpath(*parts[:count])
        if not os.path.lexists(path):
            return False
        folder = path.is_dir() and not path.is_symlink()
        if folder == (count == len(parts)):
            return True
    return False


def _kept_place(home_dir: Path, rel: str, todo: Dict[str, Any]) -> str:
    """Where `rel` is set aside: one new folder per operation."""
    if not todo.get("kept"):
        stamp, number = time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime()), 1
        base = _KEPT_IN_GIT if _taken(home_dir, f"{KEPT_DIR}/{stamp}/x") else KEPT_DIR
        todo["kept"] = f"{base}/{stamp}"
        while os.path.lexists(home_dir / todo["kept"]):
            number += 1
            todo["kept"] = f"{base}/{stamp}-{number}"
    return f"{todo['kept']}/{rel}"


def _exclude_line(rel: str) -> str:
    """One path as a literal ignore rule. A line break cannot be written there;
    `?` matches it. A folder is written as its entries: Git never looks below an
    excluded folder, so a `!rule` for something in it would be dead."""
    text = "".join("\\" + c if c in "\\*?[ " else c for c in rel)
    return "/" + text.replace("\n", "?").replace("\r", "?") + "*" * rel.endswith("/")


def _exclude(home_dir: Path, lines: List[str]) -> None:
    exclude = _git_path(home_dir, "info/exclude")
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        if exclude.exists():
            known = set(exclude.read_text("utf-8", "surrogateescape").splitlines())
            lines = [line for line in lines if line not in known]
        if not lines:
            return
        with open(exclude, "a", encoding="utf-8", errors="surrogateescape") as handle:
            handle.write("\n# Kept out of Git by Trinity\n")
            handle.writelines(f"{line}\n" for line in lines)
    except OSError as exc:
        raise HoldError(f"{lines[0]!a} is no longer ignored: {_reason(exc)}") from exc


def _keep_out(home_dir: Path, paths: List[str]) -> None:
    """Out of the index again, and ignored: a stash re-apply tracks the file, a
    reset does and drops the rule too."""
    tracked = _among(home_dir, ("-c",), paths)
    for start in range(0, len(tracked), _BATCH):
        result = _git(home_dir, "--literal-pathspecs", "rm", "-q", "-f", "--cached",
                      "--ignore-unmatch", "--", *tracked[start:start + _BATCH])
        if result.returncode != 0:
            raise HoldError(
                f"{tracked[start]!a} was taken out of Git and is tracked again; the next "
                "Git operation takes it out first")
    _exclude(home_dir, [_exclude_line(rel) for rel in _among(home_dir, ("-o",), paths)])


def _exposed(home_dir: Path, ignored: Iterable[str]) -> Dict[str, str]:
    """Which of these entries hold a file that is untracked and not ignored now,
    each with its ignore rule. A folder that is a repository of its own is
    listed as itself, and only a rule for the folder hides it."""
    entries, exposed = set(ignored), {}
    for rel in _paths(home_dir, "ls-files", "-o", "--exclude-standard", "-z"):
        if rel in entries:
            exposed[rel] = _exclude_line(rel).rstrip("*") if rel.endswith("/") else (
                _exclude_line(rel))
        parts = rel.rstrip("/").split("/")
        for count in range(1, len(parts)):
            above = "/".join(parts[:count]) + "/"
            if above in entries:
                exposed.setdefault(above, _exclude_line(above))
    return exposed


def _stay_ignored(home_dir: Path, ignored: List[str]) -> List[str]:
    """What was ignored before a reset is ignored after it, whatever the ignore
    list the reset brought leaves out. Returns the rules for what that list
    explicitly allows: it may sync, and a `git clean` must spare it."""
    exposed = _exposed(home_dir, ignored) if ignored else {}
    if not exposed:
        return []
    _exclude(home_dir, sorted(exposed.values()))
    return sorted(_exposed(home_dir, exposed).values())


def _put_back(home_dir: Path, root: Path) -> None:
    """Empty the hold: every file back in its place, or dropped when the one in
    its place is right. Safe to repeat: a file that is out of the hold is never
    put back again, and the index is checked until it is right."""
    if root.is_symlink():
        root.unlink()
    if not root.exists():
        return
    todo = _read_list(root)
    paths, ours = todo["paths"], set(todo["ours"])
    _stay_ignored(home_dir, todo["ignored"])
    # Tracked, and not by us: the repository ships it. Git's file stands.
    shipped = set(_among(home_dir, ("-c",), [rel for rel in paths if rel not in ours]))
    failed: List[str] = []
    for rel in list(paths):
        held, current = root / _FILES / rel, home_dir / rel
        try:
            if not os.path.lexists(held):
                continue
            taken = _taken(home_dir, rel)
            there = not taken and os.path.lexists(current)
            if there and not held.is_symlink() and os.path.samestat(
                    os.lstat(held), os.lstat(current)):
                held.unlink()
            elif taken or (there and rel in shipped):
                if rel in shipped and not held.is_symlink() and _git_wrote(home_dir, held):
                    held.unlink()
                    continue
                kept = _kept_place(home_dir, rel, todo)
                todo["paths"].append(kept)
                todo["ours"].append(kept)
                ours.add(kept)
                _write_list(root, todo)
                _move(held, home_dir / kept)
                logger.warning("the repository has its own %a; the agent's copy is %a",
                               rel, kept)
            elif _held_copy_wins(home_dir, rel, held):
                _move(held, current)
            else:
                held.unlink()
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("held file could not be put back: %s", _reason(exc))
            failed.append(rel)
    if failed:
        raise HoldError(
            f"{len(failed)} file(s) could not be put back after a Git operation, "
            f"first: {failed[0]!a}. They are safe in .git/{HOLD_DIR_NAME} and the next "
            "Git operation tries again.")
    _keep_out(home_dir, [rel for rel in todo["paths"] if rel not in shipped])
    shutil.rmtree(root)


def recover_held_files(home_dir: Path) -> None:
    """Finish what a killed or failed operation left. No-op without a hold."""
    if str(home_dir) in _ACTIVE or not (home_dir / ".git").exists():
        return
    root = _git_path(home_dir, HOLD_DIR_NAME)
    if os.path.lexists(root):
        logger.warning("restoring files held by a Git operation that did not finish")
        _finish(home_dir, root)


def _finish(home_dir: Path, root: Path) -> None:
    try:
        _put_back(home_dir, root)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HoldError(f"held files could not be put back: {_reason(exc)}") from exc


@contextmanager
def keep_untracked_files(home_dir: Path, *refs: str,
                         reset: bool = False) -> Iterator[Callable[[], List[str]]]:
    """Run a Git operation that rewrites the working tree towards `refs`.

    Raises `HoldError` before the operation when a file cannot be held, and
    after it when one cannot be put back.

    `reset`: the operation is a hard reset, which also swaps the ignore list.
    Call what this yields right after it, before anything that acts on untracked
    files (`git clean`, `git add -A`), and give a clean the rules it returns.
    """
    key = str(home_dir)
    if key in _ACTIVE:
        yield lambda: []
        return
    _ACTIVE.add(key)
    try:
        root = _git_path(home_dir, HOLD_DIR_NAME)
        _finish(home_dir, root)
        try:
            _hold(home_dir, root, refs, reset)
        except (OSError, subprocess.SubprocessError, HoldError) as exc:
            _finish(home_dir, root)
            raise HoldError(
                "files that are no longer tracked by Git could not be protected "
                f"({exc if isinstance(exc, HoldError) else _reason(exc)}), so nothing was run"
            ) from exc

        def stay_ignored() -> List[str]:
            return _stay_ignored(home_dir, _read_list(root)["ignored"])

        try:
            yield stay_ignored
        finally:
            _finish(home_dir, root)
    finally:
        _ACTIVE.discard(key)
