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
opposite case and is left to Git.

By STATE, not by name: whatever the platform, a Push or the agent untracked is
covered, also under an ignore rule added tomorrow.

Fails CLOSED. A file that cannot be held stops the operation (`HoldError`)
before Git runs. A file that cannot be put back stays in the hold, the caller
reports it, and the next operation puts it back first.
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Set

from .registered_run import run_registered

logger = logging.getLogger(__name__)

HOLD_DIR_NAME = "trinity-held-files"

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
    return run_registered(
        ["git", *args], cwd=str(home_dir), timeout=_TIMEOUT_SECONDS,
        errors="surrogateescape",
    )


def _paths(home_dir: Path, *args: str) -> List[str]:
    result = _git(home_dir, *args)
    if result.returncode != 0:
        raise HoldError(f"git {args[0].lstrip('-')} exited {result.returncode}")
    return [path for path in result.stdout.split("\0") if path]


def _among(home_dir: Path, flags: Iterable[str], paths: List[str]) -> List[str]:
    """`git ls-files <flags>` restricted to exactly these paths."""
    found: List[str] = []
    for start in range(0, len(paths), _BATCH):
        found += _paths(
            home_dir, "--literal-pathspecs", "ls-files", *flags,
            "--exclude-standard", "-z", "--", *paths[start:start + _BATCH],
        )
    return found


def _git_path(home_dir: Path, name: str) -> Path:
    plain = home_dir / ".git"
    if plain.is_dir():
        return plain / name
    result = _git(home_dir, "rev-parse", "--git-path", name)
    if result.returncode != 0:
        raise HoldError("the git directory could not be read")
    return home_dir / result.stdout.strip()


def _is_file(path: Path) -> bool:
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) or stat.S_ISLNK(mode)


def _commits(home_dir: Path, refs: Iterable[str]) -> List[str]:
    """The refs that exist. One that does not cannot overwrite anything, and the
    operation itself reports it."""
    return [
        ref for ref in refs
        if _git(home_dir, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}").returncode == 0
    ]


def _hold(home_dir: Path, root: Path, refs: Iterable[str]) -> Set[str]:
    """Link the files at risk into `root`. Returns those that were taken out of
    Git HERE, as opposed to files only the other side has."""
    targets = _commits(home_dir, refs)
    in_targets: Set[str] = set()
    ours: Set[str] = set()
    if _commits(home_dir, ["HEAD"]):
        ours.update(_paths(home_dir, "ls-tree", "-r", "-z", "--name-only", "HEAD"))
    for ref in targets:
        in_targets.update(_paths(home_dir, "ls-tree", "-r", "-z", "--name-only", ref))
        base = _git(home_dir, "merge-base", "HEAD", ref)
        if base.returncode == 0:
            ours.update(_paths(home_dir, "ls-tree", "-r", "-z", "--name-only",
                               base.stdout.strip()))
            ours.update(_paths(home_dir, "log", "--no-renames", "--name-only",
                               "--format=", "-z", f"{ref}..HEAD"))
    on_disk = sorted(p for p in in_targets | ours if _is_file(home_dir / p))
    # `-o -i`: on disk, not in the index, and ignored.
    wanted = _among(home_dir, ("-o", "-i"), on_disk)
    for rel in wanted:
        source, held = home_dir / rel, root / rel
        try:
            held.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                os.symlink(os.readlink(source), held)
            else:
                os.link(source, held)
        except OSError as exc:
            raise HoldError(f"{rel!a}: {_reason(exc)}") from exc
    # A local commit that ADDED the file is replayed onto a tree without it, and
    # Git refuses to write over an existing file there. The hold has it by now.
    for rel in wanted:
        if rel not in in_targets:
            (home_dir / rel).unlink()
    return ours.intersection(wanted)


def _git_wrote(home_dir: Path, rel: str) -> bool:
    """Is the file now on disk a version Git has stored?"""
    blob = _git(home_dir, "hash-object", "--", rel)
    if blob.returncode != 0:
        return True
    return _git(home_dir, "cat-file", "-e", blob.stdout.strip()).returncode == 0


def _held_copy_wins(home_dir: Path, rel: str, held: Path) -> bool:
    current = home_dir / rel
    if not os.path.lexists(current) or held.is_symlink() or current.is_symlink():
        return True
    if _git_wrote(home_dir, rel):
        return True
    # A program wrote it while Git ran. Its version is the newer one, except for
    # an append-only log whose file had vanished: there it holds one line, and
    # the held copy holds the conversation.
    return rel.endswith(".jsonl") and held.stat().st_size > current.stat().st_size


def _exclude_line(rel: str) -> str:
    """One path as a literal ignore rule. A line break cannot be written there;
    `?` matches it."""
    text = "".join("\\" + c if c in "\\*?[ " else c for c in rel)
    return "/" + text.replace("\n", "?").replace("\r", "?")


def _put_back(home_dir: Path, root: Path, ours: Optional[Set[str]] = None) -> None:
    """Empty the hold: every file back in its place, or dropped when the one in
    its place is right. Entry by entry, so a second run after a crash only sees
    what is left. `ours` is `_hold`'s answer; after a crash it is not known, and
    every file counts as taken out here."""
    if not root.exists():
        return
    paths: List[str] = []
    for folder, folders, names in os.walk(root):
        links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
        paths += [os.path.relpath(os.path.join(folder, name), root) for name in names + links]
    paths.sort()
    # Shipped by the repository now, and no longer ignored: Git's file stands.
    shipped: Set[str] = set()
    if ours is not None:
        others = [rel for rel in paths if rel not in ours]
        shipped = set(_among(home_dir, ("-c",), others)) - set(
            _among(home_dir, ("-c", "-i"), others))
    failed: List[str] = []
    for rel in paths:
        held, current = root / rel, home_dir / rel
        try:
            if not held.is_symlink() and os.path.lexists(current) and os.path.samestat(
                    os.lstat(held), os.lstat(current)):
                held.unlink()
            elif rel in shipped and os.path.lexists(current):
                held.unlink()
            elif _held_copy_wins(home_dir, rel, held):
                current.parent.mkdir(parents=True, exist_ok=True)
                os.replace(held, current)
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
    _keep_out(home_dir, [rel for rel in paths if rel not in shipped])
    shutil.rmtree(root)


def _keep_out(home_dir: Path, paths: List[str]) -> None:
    """Out of the index again, and ignored: a stash re-apply tracks the file, a
    reset does and drops the rule too."""
    tracked = _among(home_dir, ("-c",), paths)
    for start in range(0, len(tracked), _BATCH):
        result = _git(home_dir, "--literal-pathspecs", "rm", "-q", "-f", "--cached",
                      "--ignore-unmatch", "--", *tracked[start:start + _BATCH])
        if result.returncode != 0:
            raise HoldError("a file that was taken out of Git is tracked again")
    exposed = _among(home_dir, ("-o",), paths)
    if not exposed:
        return
    exclude = _git_path(home_dir, "info/exclude")
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a", encoding="utf-8", errors="surrogateescape") as handle:
            handle.write("\n# Taken out of Git before a reset (Trinity)\n")
            handle.writelines(f"{_exclude_line(rel)}\n" for rel in exposed)
    except OSError as exc:
        raise HoldError(
            f"{exposed[0]!a} is no longer ignored: {_reason(exc)}") from exc


def recover_held_files(home_dir: Path) -> None:
    """Put back what a killed operation left in the hold. No-op without one."""
    if str(home_dir) in _ACTIVE or not (home_dir / ".git").exists():
        return
    root = _git_path(home_dir, HOLD_DIR_NAME)
    if root.exists():
        logger.warning("restoring files held by a Git operation that did not finish")
        _put_back(home_dir, root)


@contextmanager
def keep_untracked_files(home_dir: Path, *refs: str) -> Iterator[None]:
    """Run a Git operation that rewrites the working tree towards `refs`.

    Raises `HoldError` before the operation when a file cannot be held, and
    after it when one cannot be put back.
    """
    key = str(home_dir)
    if key in _ACTIVE:
        yield
        return
    _ACTIVE.add(key)
    try:
        root = _git_path(home_dir, HOLD_DIR_NAME)
        _put_back(home_dir, root)
        try:
            ours = _hold(home_dir, root, refs)
        except (OSError, subprocess.SubprocessError, HoldError) as exc:
            _put_back(home_dir, root)
            raise HoldError(
                "files that are no longer tracked by Git could not be protected "
                f"({exc if isinstance(exc, HoldError) else _reason(exc)}), so nothing was run"
            ) from exc
        try:
            yield
        finally:
            _put_back(home_dir, root, ours)
    finally:
        _ACTIVE.discard(key)
