"""
File browser endpoints.
"""
import hashlib
import logging
import errno
import mimetypes
import os
import re
import secrets
import shutil
import stat as stat_mod
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel


class FileUpdateRequest(BaseModel):
    """Request body for file updates."""
    content: str

logger = logging.getLogger(__name__)
router = APIRouter()

# The agent's home: the only tree these routes serve. A module constant so the
# handlers can be driven over a temporary home in tests.
_HOME = Path("/home/developer")


def _load_path_policy():
    """The vendored path policy (trinity-enterprise#820), loaded ONCE from its
    file beside the agent_server package. By file path, not a relative import:
    this router must stay loadable with no package context (#1795)."""
    import importlib.util
    import sys
    name = "trinity_file_path_policy"
    if name not in sys.modules:
        source = Path(__file__).resolve().parent.parent / "file_path_policy.py"
        spec = importlib.util.spec_from_file_location(name, str(source))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


_policy = _load_path_policy()


def _load_allow_list():
    """The vendored allow-list policy (trinity-enterprise#1637), loaded the
    same way and for the same reason."""
    import importlib.util
    import sys
    name = "trinity_command_allow_list"
    if name not in sys.modules:
        source = Path(__file__).resolve().parent.parent / "command_allow_list.py"
        spec = importlib.util.spec_from_file_location(name, str(source))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


_allow_list = _load_allow_list()
# The owner's allowed commands as this container holds them (root-owned).
_ALLOW_LIST_PATH = _allow_list.LIST_PATH


def _load_denied_access():
    """The vendored rules for what the owner keeps for themselves
    (trinity-enterprise#1636), loaded the same way and for the same reason."""
    import importlib.util
    import sys
    name = "trinity_denied_access"
    if name not in sys.modules:
        source = Path(__file__).resolve().parent.parent / "denied_access.py"
        spec = importlib.util.spec_from_file_location(name, str(source))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


_denied = _load_denied_access()
# The paths the backend says this caller may not open. No header is the owner,
# an admin or the platform's own call.
DeniedPaths = Annotated[Optional[str], Header(alias=_denied.HEADER)]
_DENIED_REFUSAL = {
    "code": "denied_access",
    "message": "Only the agent's owner or an admin may open this here.",
}


def _denied_places(header: Optional[str]) -> tuple:
    """The listed places as they lie on this disk. A header that cannot be read
    refuses the call."""
    if header is None:
        return ()
    try:
        return _denied.roots(_denied.from_header(header), _home_str())
    except ValueError:
        raise HTTPException(status_code=403, detail=dict(_DENIED_REFUSAL)) from None


def _is_denied(places: tuple, path: str, *, above: bool = False, linked=False) -> bool:
    return bool(places) and (_denied.held(places, path, above=above) or _denied.second_name(places, path, linked))


def _refuse_denied(places: tuple, path: str, *, above: bool = False) -> None:
    """403 when `path`, as named or as its links resolve, is a listed one, is
    another name of one, or (with `above`) is a folder that holds one."""
    if _is_denied(places, path, above=above):
        raise HTTPException(status_code=403, detail=dict(_DENIED_REFUSAL))


_COMMAND_FOLDER_REFUSAL = {
    "code": "allowed_command_folder",
    "message": "A command the owner allows for everyone depends on this, so only the owner or "
               "an admin changes it.",
}
_HIDDEN_PATH_REFUSAL = {
    "code": "allowed_command_hidden_path",
    "message": "While the owner allows commands for everyone, only the owner or an admin changes "
               "hidden files at the top of the agent's home.",
}
# trinity-enterprise#1579: the agent's `scripts` folder holds the scripts its
# skills run, so a caller below the owner tier does not change it.
_RUN_FOLDER_RULE = "run_folder"
_RUN_FOLDER_REFUSAL = {
    "code": _RUN_FOLDER_RULE,
    "message": "Only the agent's owner or an admin can change the agent's scripts folder, and this "
               "path is in it or leads into it. A share covers the agent's other files.",
}
_HARD_LINK_REFUSAL = {
    "code": "hard_linked_file",
    "message": "This file has a second name, which may be inside a folder only the owner changes, "
               "so only the owner or an admin changes it.",
}


def _second_name_held(path: str, home: str, *, run_dirs=()) -> bool:
    """Is another name of the file at `path` one a share holder may not write,
    as `run_dirs` hold the home (or could its other names not all be found)?
    A change made in place through one name is seen under every name. Rated at the
    share tier for every caller below the owner, so a held name means the same
    for a key."""
    others = _allow_list.run_second_names(path, home)
    if others is None:
        return True
    linked = _policy.run_folder_targets(home, os.path.realpath)
    for other in others:
        held = {"run_dirs": _allow_list.run_dirs_at(other, run_dirs)} if run_dirs else {}
        if (not _policy.decide(_policy.SHARE, _policy.WRITE, other, home, **held).allowed
                or _policy.in_run_folder(other, home, linked=linked)):
            return True
    return False


def _refuse_command_folder(target: Path, verb: str, tier: Optional[str]) -> None:
    """While the agent holds commands its owner allows for every turn, a
    caller below the owner tier does not change the folders they run from
    (trinity-enterprise#1637).

    The backend refuses by the path as NAMED, from the stored list. Only here
    is it known where a link leads, so the same rule runs on the resolved
    target with the folders as they really lie, and a file with a second name
    is not written (a package cache links into an environment). `tier` is the
    backend's rating of the caller; no tier is the platform's own writer or
    the owner, and any value this image does not know is held like a key."""
    if tier is None or tier == _policy.OWNER:
        return
    home = _home_str()
    entries = _allow_list.load(_ALLOW_LIST_PATH, home)["entries"]
    if not entries:
        return
    rated = tier if tier in (_policy.SHARE, _policy.KEY) else _policy.KEY
    folders = _allow_list.lock_dirs(entries, home, resolve=True)
    if not _policy.decide(rated, verb, str(target), home, owner_dirs=folders, lock_hidden=True).allowed:
        hidden = _policy.lock_rule(verb, str(target), home, owner_dirs=folders,
                                   lock_hidden=True) == _policy.HIDDEN_PATH_LOCK
        raise HTTPException(status_code=403, detail=dict(_HIDDEN_PATH_REFUSAL if hidden else _COMMAND_FOLDER_REFUSAL))
    if verb == _policy.WRITE:
        try:
            found = os.lstat(target)
        except OSError:
            return
        if stat_mod.S_ISREG(found.st_mode) and found.st_nlink > 1:
            raise HTTPException(status_code=403, detail=dict(_HARD_LINK_REFUSAL))


# trinity-enterprise#1579: and the other folders the agent runs scripts from.
# The message is the backend's own share sentence (a test holds the two
# together). The backend's image probe greps this file for the line in
# `_mutation_target` that applies `_refuse_run_folder`, whole.
_RUN_FILES_REFUSAL = {
    "code": _RUN_FOLDER_RULE,
    "message": "Only the agent's owner or an admin can change this. A share covers the agent's files "
               "except credentials, runtime config, its instructions, its scripts folder and the other "
               "files it runs.",
}
_RUN_FOLDER_NOTES: set = set()


def _run_folders() -> tuple:
    """(folders, cause, where): the folders this agent runs scripts from, as
    named and as the files really lie (`command_allow_list.run_hold`), why the
    home itself is among them when it is, and, for a `git_config` cause, the
    file and the setting the git reading stopped at (the scan's `git_where`,
    abilityai/trinity-enterprise#1770; None otherwise). A cause that says the
    folders could not be worked out comes with every file held, and is logged
    once."""
    home = _home_str()
    where = None
    try:
        scan = _allow_list.run_scan(home)
        where = scan.get("git_where")
        named, cause = _allow_list.run_hold(home, scan=scan)
        real, real_cause = _allow_list.run_hold(home, resolve=True, scan=scan)
        folders = set(named) | set(real)
        cause = next((c for c in (real_cause, cause) if c in _allow_list.RUN_NOT_KNOWN), cause or real_cause)
        note = cause
    except Exception as e:  # noqa: BLE001 - not known is held, never open
        folders = set(_allow_list.run_every_file(home)) | set(_allow_list.run_every_file(os.path.realpath(home)))
        cause, note = _allow_list.RUN_UNREADABLE, type(e).__name__
    if note and note not in _RUN_FOLDER_NOTES:
        _RUN_FOLDER_NOTES.add(note)
        logger.warning("Below the owner tier this agent's home is held (%s)", note)
    return tuple(sorted(folders)), cause, (where if cause == _allow_list.RUN_GIT_CONFIG else None)


def _run_refusal(rated: str, verb: str, path: str, home: str, folders: tuple, cause, where=None) -> dict:
    """The refusal for `path`, with the cause when it is the home's being held
    that refuses it and not a folder the agent's text or template names."""
    detail = dict(_RUN_FILES_REFUSAL)
    homes = {home.rstrip("/"), os.path.realpath(home)}
    named = [folder for folder in folders if folder.rstrip("/") not in homes]
    if cause and (cause in _allow_list.RUN_NOT_KNOWN
                  or _policy.decide(rated, verb, path, home, run_dirs=named).allowed):
        detail["cause"] = cause
        detail["message"] += " " + _allow_list.run_cause_text(cause, where)
    return detail


def _refuse_scripts_folder(target: Path, verb: str, tier: Optional[str]) -> None:
    """A caller the backend rates below the owner tier does not change the
    agent's `scripts` folder (trinity-enterprise#1579). The backend refused the
    path as named; here it is judged as resolved, so a link into the folder
    and the folder a `scripts` link leads to are held too, which only this
    side of the platform can see. No tier is the platform's own writer or the
    owner; any value this image does not know is held like a key."""
    if tier is None or tier == _policy.OWNER:
        return
    home = _home_str()
    linked = _policy.run_folder_targets(home, os.path.realpath)
    if _policy.in_run_folder(str(target), home, verb=verb, linked=linked):
        raise HTTPException(status_code=403, detail=dict(_RUN_FOLDER_REFUSAL))


def _refuse_run_folder(named: str, target: Path, verb: str, tier: Optional[str]) -> None:
    """A caller the backend rates below the owner tier does not change the
    other files the agent runs (trinity-enterprise#1579): the folders it runs
    scripts from, not by the path as named, nor by where a link leads; not a
    folder with a `.claude` folder below it; and not a file whose other name
    is one a share holder may not write (it may be a script's or a cache's)
    or lies outside the home. Applied
    after the checks above it in `_mutation_target`, so a path they refuse
    keeps their reason. No tier is the platform's own writer or the owner;
    any value this image does not know is held like a key."""
    if tier is None or tier == _policy.OWNER:
        return
    home = _home_str()
    folders, cause, where = _run_folders()
    rated = tier if tier in (_policy.SHARE, _policy.KEY) else _policy.KEY
    if folders:
        for path in (named, str(target)):
            held = _allow_list.run_dirs_at(path, folders)
            if not _policy.decide(rated, verb, path, home, run_dirs=held).allowed:
                raise HTTPException(status_code=403, detail=_run_refusal(rated, verb, path, home, held, cause, where))
    if verb == _policy.DELETE:
        _refuse_held_below(target, rated, home, folders, cause, where)
    if verb == _policy.WRITE:
        try:
            found = os.lstat(target)
        except OSError:
            return
        if (stat_mod.S_ISREG(found.st_mode) and found.st_nlink > 1
                and _second_name_held(str(target), home, run_dirs=folders)):
            # `rule` says on whose account: the backend's audit row names it.
            raise HTTPException(status_code=403, detail=dict(_HARD_LINK_REFUSAL, rule=_RUN_FOLDER_RULE))


# How many entries a folder's delete looks at under it before it is refused.
_RUN_DELETE_LOOK_MAX = 20000


def _refuse_held_below(target: Path, rated: str, home: str, folders: tuple, cause, where=None) -> None:
    """A folder's delete removes everything under it. Two things under it are
    known only by looking: a `.claude` folder (instructions at any depth, which
    the path of the folder above it does not show), and which folders a
    pattern holds (a script whose folder the agent's text does not fix). So
    this one is looked inside: refused when a `.claude` lies under it, when
    anything under it is held by a pattern (a name held anywhere is one), and
    when there is more under it than is looked at."""
    patterns = tuple(f for f in folders if _allow_list.RUN_ANYWHERE in f or _allow_list.RUN_AT_TOP in f)
    try:
        if not stat_mod.S_ISDIR(os.lstat(target).st_mode):
            return
    except OSError:
        return
    seen = 0
    for dirpath, dirnames, filenames in os.walk(target):
        for name in dirnames + filenames:
            seen += 1
            path = os.path.join(dirpath, name)
            if name in _policy.INSTRUCTION_DIRS:
                raise HTTPException(status_code=403, detail=dict(_RUN_FILES_REFUSAL))
            if (seen > _RUN_DELETE_LOOK_MAX
                    or (patterns and not _policy.decide(rated, _policy.WRITE, path, home, run_dirs=patterns).allowed
                        and _policy.decide(rated, _policy.WRITE, path, home).allowed)):
                raise HTTPException(status_code=403,
                                    detail=_run_refusal(rated, _policy.DELETE, str(target), home, folders, cause, where))


# The most folders the list answer carries: what the backend takes before it
# reads the answer as unusable (`agent_service/files._RUN_FOLDERS_MAX`).
_RUN_LIST_FOLDERS_MAX = 1000


def _with_held_names(tree: list, folders: tuple, base: Path) -> tuple:
    """`folders` and the folder of every listed file or folder whose name
    `command_allow_list.run_names` holds, so the Files tab marks it too, up to
    `_RUN_LIST_FOLDERS_MAX` (past that a mark is missing, never a refusal)."""
    names = [rx for _root, rx in _allow_list.run_names(folders)]
    if not names:
        return folders
    found, stack = set(folders), list(tree)
    while stack and len(found) < _RUN_LIST_FOLDERS_MAX:
        node = stack.pop()
        parent = os.path.dirname(node.get("path") or "")
        if parent and any(rx.match(node.get("name") or "") for rx in names):
            found.add(str(base / parent))
        stack.extend(node.get("children") or [])
    return tuple(sorted(found))


def _log_failure(what: str, exc: BaseException) -> None:
    """Log an unforeseen failure with its traceback, credential-scrubbed. Its
    text stays here: the answer names only the class (trinity#4284). The
    sanitizer comes through the package when there is one, by file path
    otherwise, so this router stays loadable with no package context (#1795)."""
    if __package__:
        from ..utils.credential_sanitizer import sanitize_text
    else:
        import importlib.util
        import sys
        name = "trinity_agent_credential_sanitizer"
        if name not in sys.modules:
            source = Path(__file__).resolve().parent.parent / "utils" / "credential_sanitizer.py"
            spec = importlib.util.spec_from_file_location(name, str(source))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[name] = module
        sanitize_text = sys.modules[name].sanitize_text
    logger.error(
        "%s (%s): %s", what, type(exc).__name__,
        sanitize_text("".join(traceback.format_exception(exc))),
    )


def _home_str() -> str:
    return str(_HOME.resolve())

# trinity-enterprise#819: download and preview never follow a link. The backend
# maps this code to its own refusal and an audit row; keep the code in sync with
# services/agent_service/files.py.
_LINK_REFUSAL = {
    "code": "resolved_path_mismatch",
    "message": "This path is a link. Links are not opened by the file routes; open the file it points to.",
}
_MAX_READ_BYTES = 100 * 1024 * 1024  # 100MB


def _open_for_read(path: str, base: Optional[Path] = None, denied: tuple = ()) -> tuple[int, os.stat_result]:
    """Open a regular file under `base` for reading without following any link.

    The path is walked one component at a time with O_NOFOLLOW, each step
    relative to the directory opened before it, and the caller serves the
    descriptor this returns: the file that was checked is the file that is
    read, and a path swapped for a link after the check cannot be read through.
    A path that is a link, or passes through one, is refused with 403
    `resolved_path_mismatch`, and one of the `denied` places with 403
    `denied_access`. Returns (fd, fstat); the caller owns fd.
    """
    base = _HOME if base is None else base
    raw = path if path.startswith("/") else str(base / path)
    # Leading slashes collapsed first: normpath keeps exactly two.
    lexical = Path("/" + os.path.normpath(raw).lstrip("/"))
    if not lexical.is_relative_to(base):
        raise HTTPException(status_code=403, detail="Access denied: only /home/developer accessible")
    _refuse_denied(denied, str(lexical))
    parts = lexical.relative_to(base).parts
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_NONBLOCK if last else os.O_DIRECTORY)
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as e:
                try:
                    is_link = stat_mod.S_ISLNK(os.lstat(part, dir_fd=fd).st_mode)
                except FileNotFoundError:
                    raise HTTPException(status_code=404, detail=f"File not found: {path}") from e
                if is_link:
                    raise HTTPException(status_code=403, detail=dict(_LINK_REFUSAL)) from e
                if e.errno in (errno.ENOTDIR, errno.ELOOP):
                    # a file used as a directory
                    raise HTTPException(status_code=400, detail=f"Not a file: {path}") from e
                raise HTTPException(status_code=500, detail=f"Failed to read file: {e}") from e
            os.close(fd)
            fd = nxt
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise HTTPException(status_code=400, detail=f"Not a file: {path}")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _iso_z_from_mtime(mtime: float) -> str:
    """Format an mtime (epoch seconds) as canonical ISO-Z UTC.

    Defined locally rather than imported from ``..utils.helpers`` so this router
    stays standalone-importable: tests/unit/test_ent183_skill_packages.py loads
    this file by path (no package context) to verify its protected-path logic,
    and a relative import would break that load (#1795).
    """
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")


# trinity-enterprise#820: the write verbs, and the list root, never act through
# a link that changes what a path is. The backend decides the tier on the path
# the caller NAMED; a link made by the agent (on request, in chat) could make
# that name reach a different class — `workspace/x/CLAUDE.md` with
# `x -> ../.claude`. The path is resolved once, refused unless the resolved
# path has the same class set as the named one, and then acted on by walking
# the resolved path one component at a time without following any link, so a
# link that appears after the check is refused rather than followed.
_MAX_LIST_NODES = 20_000


def _named_path(path: str) -> str:
    """The caller's path, normalised under the home, lexically."""
    return _policy.normalize(path, _home_str())


def _refuse_outside_home(target: Path) -> None:
    if not target.is_relative_to(_HOME.resolve()):
        raise HTTPException(status_code=403, detail="Access denied: only /home/developer accessible")


def _refuse_class_change(named: str, target: Path, verb: Optional[str] = None) -> None:
    """403 `resolved_path_mismatch` when a link changes the path's class, or
    (with `verb`) any tier's verdict for that verb."""
    if not _policy.same_class(named, str(target), _home_str(), verb=verb):
        raise HTTPException(status_code=403, detail=dict(_LINK_REFUSAL))


def _mutation_target(path: str, verb: str, tier: Optional[str] = None, denied: tuple = ()) -> tuple[Path, str]:
    """(target, named) for PUT, mkdir and DELETE: the parent resolved, the
    final component NOT followed (a final link is acted on, or refused, as
    itself). Contained in the home and class-checked, and, for a caller the
    backend rates below the owner (`tier`), not inside a folder an allowed
    command runs from nor one the agent runs scripts from. Never one of the
    `denied` places, nor, to delete, a folder that holds one."""
    named = _named_path(path)
    if not named:
        raise HTTPException(status_code=400, detail="Invalid path")
    lexical = Path(named)
    target = lexical.parent.resolve() / lexical.name
    _refuse_outside_home(target)
    _refuse_denied(denied, str(target), above=verb == _policy.DELETE)
    _refuse_scripts_folder(target, verb, tier)
    _refuse_class_change(named, target, verb)
    _refuse_command_folder(target, verb, tier)
    _refuse_run_folder(named, target, verb, tier)
    _refuse_tool_loaded(target, verb, tier)
    return target, named


def _refuse_tool_loaded(target: Path, verb: str, tier: Optional[str]) -> None:
    """Build and test files take the owner tier to change
    (abilityai/trinity-enterprise#1967). The path policy holds their names
    (`CODE_LOADERS`), here too as resolved; two more things only the disk shows are held here for a
    caller below the owner: an existing file with an execute bit (an overwrite
    keeps its mode, so it stays a program), and a file that a link with a held
    name, in its own folder or a folder above it in the home, leads to
    (`Makefile -> build/rules`). No tier is the platform's own writer or the
    owner."""
    if tier is None or tier == _policy.OWNER:
        return
    if verb in (_policy.WRITE, _policy.DELETE):
        try:
            rel = target.relative_to(Path(_home_str()).resolve()).as_posix()
        except ValueError:
            rel = target.name
        if _policy.is_code_loader_path(rel):
            raise HTTPException(status_code=403, detail=dict(_RUN_FILES_REFUSAL))
    if verb != _policy.WRITE:
        return
    try:
        found = os.lstat(target)
    except OSError:
        found = None
    if found is not None and stat_mod.S_ISREG(found.st_mode) and found.st_mode & 0o111:
        raise HTTPException(status_code=403, detail=dict(_RUN_FILES_REFUSAL))
    home = Path(_home_str()).resolve()
    real = os.path.realpath(target)
    folder = target.parent
    while True:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            entries = []
        for entry in entries:
            if (entry.is_symlink() and _policy.is_code_loader(entry.name)
                    and os.path.realpath(entry.path) == real):
                raise HTTPException(status_code=403, detail=dict(_RUN_FILES_REFUSAL))
        if folder == home or home not in folder.parents:
            return
        folder = folder.parent


def _walk_dir_nofollow(rel_parts, *, create: bool = False, base: Optional[Path] = None) -> int:
    """Open <base>/<rel_parts> (the home by default) as a directory, one
    component at a time, never following a link; with `create`, make missing
    components. Returns the fd (the caller closes it). A link → 403
    `resolved_path_mismatch`; a file used as a directory → 400."""
    fd = os.open((_HOME if base is None else base).resolve(), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in rel_parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError as e:
                    raise HTTPException(status_code=500, detail=f"Failed to create folder: {part}: {e.strerror}") from e
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as e:
                try:
                    mode = os.lstat(part, dir_fd=fd).st_mode
                except FileNotFoundError:
                    raise HTTPException(status_code=404, detail=f"Path not found: {part}") from e
                if stat_mod.S_ISLNK(mode):
                    raise HTTPException(status_code=403, detail=dict(_LINK_REFUSAL)) from e
                if e.errno == errno.ENOTDIR or not stat_mod.S_ISDIR(mode):
                    raise HTTPException(status_code=400, detail=f"Not a directory: {part}") from e
                raise HTTPException(status_code=500, detail=f"Failed to open {part}: {e.strerror}") from e
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _parent_parts(target: Path) -> list:
    return list(target.parent.relative_to(_HOME.resolve()).parts)


def _lstat_at(dir_fd: int, name: str) -> Optional[os.stat_result]:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


@router.get("/api/files")
async def list_files(path: str = "/home/developer", show_hidden: bool = False, denied_paths: DeniedPaths = None):
    """
    List files in the workspace directory recursively.
    Only allows access to /home/developer for security.

    Args:
        path: Directory path to list
        show_hidden: If True, include hidden files (starting with .)

    Returns a hierarchical tree structure with folders and files.
    """
    # Security: Only allow workspace access. Resolved-path containment
    # (#3032: a string prefix lets /home/developer2 through), and a link at the
    # root may not change what is listed (ent#820).
    allowed_base = _HOME.resolve()
    named = _named_path(path) or str(allowed_base)
    requested_path = Path(named).resolve()
    _refuse_outside_home(requested_path)
    denied = _denied_places(denied_paths)
    _refuse_denied(denied, str(requested_path))
    _refuse_class_change(named, requested_path, _policy.LIST)
    denied_links = _denied.second_names(denied) if denied else frozenset()

    if not requested_path.exists():
        raise HTTPException(status_code=404, detail=f"Path not found: {path}")

    budget = {"left": _MAX_LIST_NODES, "truncated": False}

    def build_tree(directory: Path, base_path: Path, include_hidden: bool) -> dict:
        """Build a hierarchical tree structure from a directory. A link is
        listed as a link and never descended (ent#820); the walk stops after
        _MAX_LIST_NODES nodes."""
        items = []
        total_files = 0

        try:
            # Get all items in directory; a link to a directory sorts as a file
            def _is_real_dir(item: Path) -> bool:
                try:
                    return stat_mod.S_ISDIR(item.lstat().st_mode)
                except OSError:
                    return False

            dir_items = sorted(directory.iterdir(), key=lambda x: (not _is_real_dir(x), x.name.lower()))

            for item in dir_items:
                # Skip hidden items unless show_hidden is True
                if item.name.startswith('.') and not include_hidden:
                    continue
                if _is_denied(denied, str(item), linked=denied_links):
                    continue
                if budget["left"] <= 0:
                    budget["truncated"] = True
                    break
                budget["left"] -= 1

                try:
                    stat = item.lstat()
                    relative_path = item.relative_to(base_path)

                    if stat_mod.S_ISLNK(stat.st_mode):
                        items.append({
                            "name": item.name,
                            "path": str(relative_path),
                            "type": "link",
                            "modified": _iso_z_from_mtime(stat.st_mtime)
                        })
                    elif stat_mod.S_ISDIR(stat.st_mode):
                        # Recursively build tree for subdirectory
                        subtree = build_tree(item, base_path, include_hidden)
                        items.append({
                            "name": item.name,
                            "path": str(relative_path),
                            "type": "directory",
                            "children": subtree["children"],
                            "file_count": subtree["file_count"],
                            "modified": _iso_z_from_mtime(stat.st_mtime)
                        })
                        total_files += subtree["file_count"]
                    else:
                        # It's a file
                        items.append({
                            "name": item.name,
                            "path": str(relative_path),
                            "type": "file",
                            "size": stat.st_size,
                            "modified": _iso_z_from_mtime(stat.st_mtime)
                        })
                        total_files += 1

                except Exception as e:
                    logger.warning(f"Failed to process item {item}: {e}")
                    continue

        except Exception as e:
            logger.error(f"Failed to read directory {directory}: {e}")

        return {"children": items, "file_count": total_files}

    try:
        tree_data = build_tree(requested_path, allowed_base, show_hidden)
        run_folders, run_cause, run_where = _run_folders()
        run_folders = _with_held_names(tree_data["children"], run_folders, allowed_base)
        # The folder a `scripts` link leads to is marked too, when it is in the home.
        roots = {_home_str().rstrip("/"), os.path.realpath(_home_str())}
        run_folders = tuple(sorted(set(run_folders) | {
            target for target in _policy.run_folder_targets(_home_str(), os.path.realpath)
            if any(target.startswith(root + "/") for root in roots)}))

        return {
            "base_path": str(allowed_base),
            "requested_path": str(requested_path.relative_to(allowed_base)) if requested_path != allowed_base else ".",
            "tree": tree_data["children"],
            "total_files": tree_data["file_count"],
            "show_hidden": show_hidden,
            "truncated": budget["truncated"],
            # trinity-enterprise#1579: the backend marks these for a caller
            # below the owner tier (it sees names only), and tells every
            # caller why the home is held when it is.
            "run_folders": list(run_folders),
            "run_hold": run_cause,
            # trinity-enterprise#1770: the file and the setting a `git_config`
            # cause names (never a value), None otherwise.
            "run_hold_where": run_where,
        }

    except Exception as e:
        _log_failure("File listing error", e)
        raise HTTPException(status_code=500, detail=f"Failed to list files: {type(e).__name__}") from e


@router.get("/api/files/download")
async def download_file(path: str, denied_paths: DeniedPaths = None):
    """
    Download a file from the workspace.
    Only allows access to /home/developer for security.
    Max file size: 100MB

    Returns file content as plain text. Never follows a link (ent#819): the
    file is opened without following any link and that descriptor is read.
    """
    fd, st = _open_for_read(path, denied=_denied_places(denied_paths))
    with os.fdopen(fd, "rb") as f:
        if st.st_size > _MAX_READ_BYTES:
            raise HTTPException(
                status_code=413, detail=f"File too large: {st.st_size} bytes (max {_MAX_READ_BYTES})"
            )
        try:
            # At most the size it had when opened: a file that grows is not read past it.
            content = f.read(st.st_size).decode("utf-8", errors="replace")
        except Exception as e:
            _log_failure("File download error", e)
            raise HTTPException(status_code=500, detail=f"Failed to read file: {type(e).__name__}") from e
    # ent#820: the backend refuses a file with more than one name below the
    # owner tier (a hard link to a credential); it needs the count to do so.
    return PlainTextResponse(content=content, headers={"X-File-Nlink": str(st.st_nlink)})


# Protected paths that cannot be deleted. By name on the path or any parent —
# the agent server's platform floor, from the vendored policy
# (trinity-enterprise#820; `.credentials.enc` joined it there).
PROTECTED_PATHS = list(_policy.AGENT_SERVER_DELETE_PROTECTED_NAMES)

# Paths that cannot be edited via the file-write endpoint.
#
# .mcp.json and .mcp.json.template were historically editable here because
# "users need to modify them" — but raw editing of either is RCE-by-config:
# tool `command:` fields run as the agent process. See #590 (AISEC-C2).
#
# The sanctioned path (#2008 — this comment previously named
# `/api/credentials/update`, which had no callers anywhere and was removed):
#   * `POST /api/agents/{name}/credentials/inject`, gated by
#     `validate_mcp_config` — Layer 2 of the #590 closure (#598).
#   * `.mcp.json.template` from the agent's repo, rendered from `.env` into
#     `.mcp.json` at every container start by `agent_server.mcp_template`
#     (#2007; run from `startup.sh`). It merges servers in and validates each
#     one; it is never written through this endpoint.
#
# CLAUDE.md is editable here: who may edit it is a TIER the backend decides
# (owner tier through the Files tab, ent#820); this server cannot tell callers
# apart. It is deletable by no one.
EDIT_PROTECTED_PATHS = list(_policy.AGENT_SERVER_EDIT_PROTECTED_NAMES)
# trinity-enterprise#823: runtime config these routes never write, matched on
# the RESOLVED path (relative to `_HOME`).
_RUNTIME_CONFIG_PATHS = _policy.AGENT_SERVER_RUNTIME_CONFIG_RELPATHS


def _touches_runtime_config(resolved: Path, *, include_ancestors: bool) -> bool:
    """True when `resolved` is a runtime config path or lies under one; with
    `include_ancestors` (DELETE), also when it is a directory above one."""
    home = _HOME.resolve()
    if resolved.is_relative_to(home):
        rel = resolved.relative_to(home).as_posix()
        return _policy.agent_server_touches_runtime_config(
            "" if rel == "." else rel, include_ancestors=include_ancestors)
    return include_ancestors and home.is_relative_to(resolved)


def _is_protected_path(path: Path) -> bool:
    """Check if path is a protected file/directory (for deletion)."""
    return _policy.agent_server_delete_protected(path.as_posix())


def _is_edit_protected_path(path: Path) -> bool:
    """Check if path is protected from editing."""
    return _policy.agent_server_edit_protected(path.as_posix())


# ---------------------------------------------------------------------------
# S4 — Persistent State Allowlist reader (abilityai/trinity#383)
#
# Reads the list of workspace paths that must survive a template-level reset
# from `.trinity/persistent-state.yaml`, falling back to the default list
# when the file is missing, empty, or malformed. The file is materialized at
# agent creation by backend `services.git_service.materialize_persistent_state`.
#
# This PR introduces the reader primitive only — it is INTENTIONALLY not
# wired into `PROTECTED_PATHS` / `EDIT_PROTECTED_PATHS`. Delete/edit
# protection semantics are unchanged. The reset-preserve-state operation
# (#384) is the PR that consumes this reader for protection decisions.
# ---------------------------------------------------------------------------

_PERSISTENT_STATE_PATH = Path("/home/developer/.trinity/persistent-state.yaml")

_DEFAULT_PERSISTENT_STATE = [
    "workspace/**",
    ".trinity/**",
    ".mcp.json",
    ".claude.json",
    ".claude/.credentials.json",
]


def _read_persistent_state() -> list[str]:
    """Read the persistent-state allowlist from disk, with defaults."""
    import yaml

    # #1965 + #1795: imported HERE, not at module scope. `files.py` must stay
    # loadable by `spec_from_file_location` with NO package context — a
    # module-level `from ..safe_yaml import …` raises `attempted relative import
    # with no known parent package` and breaks
    # `test_files_router_stays_standalone_importable` and the ent#183
    # protected-path test. That constraint is why this file duplicates
    # `_iso_z_from_mtime` instead of importing it, and why `yaml` is already
    # function-local above. In production the package context always exists, so
    # the deferred import is free.
    from ..safe_yaml import AliasPolicy, HardenedYamlError, load_hardened_yaml

    if not _PERSISTENT_STATE_PATH.exists():
        return list(_DEFAULT_PERSISTENT_STATE)
    try:
        # #1965: `~/.trinity/persistent-state.yaml` is written by the agent
        # itself (S4, #383) — the most agent-writable document of the set — and
        # the returned patterns drive what survives a reset. REJECT: no
        # legitimate allowlist needs an anchor.
        #
        # HardenedYamlError is a ValueError, NOT a YAMLError, so it is named in
        # the except tuple explicitly. Falling back to the defaults on a refused
        # document is the right failure here: this helper already treats an
        # unreadable file as "use the defaults", and a bomb is a species of
        # unreadable.
        data = load_hardened_yaml(
            _PERSISTENT_STATE_PATH.read_text(),
            kind="persistent_state",
            alias_policy=AliasPolicy.REJECT,
        ) or {}
    except (OSError, yaml.YAMLError, HardenedYamlError):
        return list(_DEFAULT_PERSISTENT_STATE)
    patterns = data.get("persistent_state")
    if not isinstance(patterns, list) or not patterns:
        return list(_DEFAULT_PERSISTENT_STATE)
    return [str(p) for p in patterns]


@router.delete("/api/files")
async def delete_file(path: str, tier: Optional[str] = None, denied_paths: DeniedPaths = None):
    """
    Delete a file or directory from the workspace.
    Only allows access to /home/developer for security.
    Cannot delete protected paths (CLAUDE.md, .trinity, .git, etc.)

    A link is deleted as itself, never its target; a link on the way there
    that changes the path's class is refused (ent#820). The directory removal
    is fd-based (`shutil.rmtree(dir_fd=...)`), so it does not follow a link
    swapped in mid-walk.
    """
    target, _named = _mutation_target(path, _policy.DELETE, tier, _denied_places(denied_paths))

    # Prevent deleting the base directory itself
    if target == _HOME.resolve():
        raise HTTPException(status_code=403, detail="Cannot delete home directory")

    # Check if it's a protected path, or a directory holding runtime config
    if _is_protected_path(target) or _touches_runtime_config(target, include_ancestors=True):
        raise HTTPException(
            status_code=403,
            detail=f"Cannot delete protected path: {target.name}"
        )

    parent_fd = _walk_dir_nofollow(_parent_parts(target))
    try:
        st = _lstat_at(parent_fd, target.name)
        if st is None:
            raise HTTPException(status_code=404, detail=f"File not found: {path}")
        try:
            if stat_mod.S_ISDIR(st.st_mode):
                file_type = "directory"
                file_count = sum(
                    len(dirs) + len(files)
                    for _root, dirs, files, _fd in os.fwalk(target.name, dir_fd=parent_fd)
                )
                shutil.rmtree(target.name, dir_fd=parent_fd)
            else:
                file_type = "link" if stat_mod.S_ISLNK(st.st_mode) else "file"
                file_count = 1
                os.unlink(target.name, dir_fd=parent_fd)
        except HTTPException:
            raise
        except Exception as e:
            _log_failure("File delete error", e)
            raise HTTPException(status_code=500, detail=f"Failed to delete: {type(e).__name__}") from e
    finally:
        os.close(parent_fd)

    logger.info(f"Deleted {file_type}: {target}")
    return {
        "success": True,
        "deleted": path,
        "type": file_type,
        "file_count": file_count
    }


def _inline_disposition(name: str) -> str:
    """An inline Content-Disposition for any file name (#5148).

    A header value is encoded as Latin-1, so the raw name cannot go in it.
    RFC 6266: an ASCII `filename=` plus the full name in `filename*=`. The same
    rule as the backend's `_format_disposition`, which cannot be imported here.
    """
    ascii_name = re.sub(r"[^ -~]", "?", name).replace('"', "").replace("\\", "")
    return f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/api/files/preview")
async def preview_file(path: str, denied_paths: DeniedPaths = None):
    """
    Get file with proper MIME type for preview.
    Supports images, videos, audio, PDFs, and text files.
    Only allows access to /home/developer for security.
    Max file size: 100MB

    Never follows a link (ent#819): the file is opened without following any
    link and that descriptor is streamed, then closed.
    """
    fd, st = _open_for_read(path, denied=_denied_places(denied_paths))
    f = os.fdopen(fd, "rb")
    if st.st_size > _MAX_READ_BYTES:
        f.close()
        raise HTTPException(
            status_code=413, detail=f"File too large: {st.st_size} bytes (max {_MAX_READ_BYTES})"
        )

    name = Path(os.path.normpath(path)).name
    # Detect MIME type; default to binary for unknown types
    mime_type, _ = mimetypes.guess_type(name)
    if mime_type is None:
        mime_type = "application/octet-stream"

    def _chunks():
        # At most the declared Content-Length: a file that grows is not read past it.
        remaining = st.st_size
        try:
            while remaining > 0:
                chunk = f.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            f.close()

    # Inline disposition so text/media files render in the preview panel
    # rather than triggering a download.
    return StreamingResponse(
        _chunks(),
        media_type=mime_type,
        headers={
            "Content-Disposition": _inline_disposition(name),
            "Content-Length": str(st.st_size),
            "X-File-Nlink": str(st.st_nlink),
        },
    )


def content_sha256(text: str) -> str:
    """The hash both sides of the compare-and-swap agree on (#2915): sha256 of
    the UTF-8 text — what the download endpoint hands out as `response.text`."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_text_at(dir_fd: int, name: str) -> Optional[str]:
    """The file's text as the download endpoint serves it, opened without
    following a link; None when it does not exist."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read().decode("utf-8", errors="replace")


def _if_match_holds_at(dir_fd: int, name: str, if_match: Optional[str]) -> bool:
    if if_match is None:
        return True
    try:
        text = _read_text_at(dir_fd, name)
    except OSError:
        return False
    return text is None or content_sha256(text) == if_match


def if_match_holds(path: Path, if_match: Optional[str]) -> bool:
    """True when the caller's `if_match` still describes the file on disk.

    No `if_match` → always holds (a plain write). A file that does not exist
    holds too (there is nothing to clobber). The bytes are decoded exactly as
    the download endpoint serves them (`errors="replace"`), so both sides hash
    the same text and a stray non-UTF-8 byte cannot wedge delivery behind an
    endless 412 (#2989 review). An unreadable file never matches; the file is
    opened without following a link (ent#820).
    """
    if if_match is None:
        return True
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        return _if_match_holds_at(dir_fd, path.name, if_match)
    finally:
        os.close(dir_fd)


def _write_bytes_atomic_at(dir_fd: int, name: str, data: bytes, mode: Optional[int] = None) -> None:
    """tmp + os.replace inside the opened directory. The tmp name is random and
    created O_EXCL|O_NOFOLLOW, so neither a crash leftover nor a planted link
    blocks or redirects the write. `mode` sets the file's permissions (created
    with it, so the content is never briefly wider); None keeps an existing
    file's mode (ent#820)."""
    old = _lstat_at(dir_fd, name)
    tmp_name = f".{name}.tmp-{secrets.token_hex(6)}"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o644 if mode is None else mode, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            elif old is not None and stat_mod.S_ISREG(old.st_mode):
                os.fchmod(f.fileno(), stat_mod.S_IMODE(old.st_mode))
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


def _write_text_atomic_at(dir_fd: int, name: str, content: str) -> None:
    _write_bytes_atomic_at(dir_fd, name, content.encode("utf-8"))


def write_bytes_nofollow(rel: str, data: bytes, *, mode: Optional[int] = None,
                         base: Optional[Path] = None) -> None:
    """Write `data` to <base>/<rel> (the home by default) without following a
    link anywhere on the way (ent#822): the parents are walked — and created —
    one component at a time with O_NOFOLLOW, a final component that is a link
    is refused rather than replaced, and the file goes in by tmp + os.replace.
    A link at any level is a 403 `resolved_path_mismatch`, never a write that
    lands somewhere else. For the agent server's own writers (credential
    injection, snapshot restore); `rel` is a home-relative path they have
    already validated."""
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute() or ".." in parts:
        raise HTTPException(status_code=400, detail="Invalid path")
    dir_fd = _walk_dir_nofollow(parts[:-1], create=True, base=base)
    try:
        st = _lstat_at(dir_fd, parts[-1])
        if st is not None and stat_mod.S_ISLNK(st.st_mode):
            raise HTTPException(status_code=403, detail=dict(_LINK_REFUSAL))
        _write_bytes_atomic_at(dir_fd, parts[-1], data, mode)
    finally:
        os.close(dir_fd)


def write_text_atomic(path: Path, content: str) -> None:
    """tmp + os.replace in the same directory: a reader never sees a torn file,
    and a concurrent writer's own read is of a whole file (#2915)."""
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _write_text_atomic_at(dir_fd, path.name, content)
    finally:
        os.close(dir_fd)


@router.put("/api/files")
async def update_file(
    path: str,
    request: FileUpdateRequest,
    platform: bool = False,
    if_match: Optional[str] = None,
    tier: Optional[str] = None,
    denied_paths: DeniedPaths = None,
):
    """
    Update or create a file's content in the workspace.
    Only allows access to /home/developer for security.
    Cannot modify protected paths (.trinity, .git, etc.) unless platform=true.
    Creates parent directories if they don't exist.

    #2915 — the write is ATOMIC (tmp + os.replace) and optionally a
    compare-and-swap: `if_match` is the sha256 hex of the UTF-8 text the caller
    last read; when the file exists and no longer matches, the write is refused
    with 412 and nothing is touched. The platform's operator-queue write-back
    uses this so it can never clobber an entry the agent appended between the
    platform's read and its write — both writers used to be plain overwrites.

    Args:
        path: File path to update/create (query parameter)
        request: Request body with content
        platform: If true, allows writes to .trinity directory (platform-initiated)
        if_match: sha256 hex of the content the caller last read (see above)
        tier: the backend's rating of the caller (owner, share, key); below the
            owner, the folders an allowed command runs from are not written
            (trinity-enterprise#1637)

    Returns:
        Success status and file info
    """
    # Security: Only allow workspace access, by resolved-path containment
    # (#2915), and never through a link that changes the path's class
    # (ent#820). The final component is not followed: a link there is refused.
    requested_path, _named = _mutation_target(path, _policy.WRITE, tier, _denied_places(denied_paths))

    # The home itself is a directory, not a file to write: a named 400, as
    # mkdir and DELETE answer, not the 500 its missing parent raised (ent#949).
    if requested_path == _HOME.resolve():
        raise HTTPException(status_code=400, detail="Not a file: /home/developer")

    # Check if it's a protected path (for editing)
    # Platform writes can bypass .trinity protection (but not .git, .env, etc.)
    if _is_edit_protected_path(requested_path):
        # Allow platform writes to .trinity directory only
        is_trinity_path = any(p.name == ".trinity" for p in [requested_path] + list(requested_path.parents))
        if not (platform and is_trinity_path):
            raise HTTPException(
                status_code=403,
                detail=f"Cannot edit protected path: {requested_path.name}"
            )

    # ent#823: runtime config is never written here, platform or not.
    if _touches_runtime_config(requested_path, include_ancestors=False):
        raise HTTPException(
            status_code=403,
            detail=f"Cannot edit protected path: {requested_path.name}"
        )

    # Create parent directories if they don't exist, never through a link.
    parent_fd = _walk_dir_nofollow(_parent_parts(requested_path), create=True)
    try:
        existing = _lstat_at(parent_fd, requested_path.name)
        if existing is not None and stat_mod.S_ISLNK(existing.st_mode):
            raise HTTPException(status_code=403, detail=dict(_LINK_REFUSAL))
        if existing is not None and not stat_mod.S_ISREG(existing.st_mode):
            raise HTTPException(status_code=400, detail=f"Not a file: {path}")

        # #2915: compare-and-swap. Hash the same bytes the download endpoint
        # hands out (the UTF-8 text), so the platform's sha over
        # `response.text` and this one agree; a file that cannot be read never
        # matches, which fails closed (412) rather than open.
        if not _if_match_holds_at(parent_fd, requested_path.name, if_match):
            raise HTTPException(
                status_code=412,
                detail="if_match mismatch: the file changed since it was read",
            )

        try:
            # Write the new content ATOMICALLY: a reader (or a concurrent
            # writer's own read) never sees a half-written file.
            _write_text_atomic_at(parent_fd, requested_path.name, request.content)
            stat = os.stat(requested_path.name, dir_fd=parent_fd, follow_symlinks=False)
        except Exception as e:
            _log_failure("File update error", e)
            raise HTTPException(status_code=500, detail=f"Failed to update file: {type(e).__name__}") from e
    finally:
        os.close(parent_fd)

    logger.info(f"Updated file: {requested_path}")
    return {
        "success": True,
        "path": path,
        "size": stat.st_size,
        "modified": _iso_z_from_mtime(stat.st_mtime)
    }


@router.post("/api/files/mkdir")
async def create_folder(path: str, tier: Optional[str] = None, denied_paths: DeniedPaths = None):
    """
    Create a new directory in the workspace.
    Only allows access to /home/developer for security.
    Cannot create inside protected paths (.trinity, .git, etc.).
    Creates intermediate parent directories. Rejects if the target
    directory already exists (409).

    Args:
        path: Directory path to create (query parameter)

    Returns:
        Success status and directory info
    """
    # Security: Only allow workspace access. Resolved-path containment via
    # is_relative_to() rather than str.startswith(), which has a sibling-prefix
    # bypass (e.g. "/home/developer-x".startswith("/home/developer") is True).
    # This also acts as the CWE-022 path-traversal barrier. Never through a
    # link that changes the path's class (ent#820). (CodeQL py/path-injection)
    allowed_base = _HOME.resolve()
    requested_path, _named = _mutation_target(path, _policy.WRITE, tier, _denied_places(denied_paths))

    # Cannot create the home directory itself
    if requested_path == allowed_base:
        raise HTTPException(status_code=400, detail="Directory already exists: /home/developer")

    # Reject creation inside an edit-protected path (.trinity, .git, etc.).
    # _is_edit_protected_path walks parents, so a nested target under a
    # protected dir is rejected too.
    if _is_edit_protected_path(requested_path) or _touches_runtime_config(
        requested_path, include_ancestors=False
    ):
        raise HTTPException(
            status_code=403,
            detail=f"Cannot create folder in protected path: {requested_path.name}"
        )

    parent_fd = _walk_dir_nofollow(_parent_parts(requested_path), create=True)
    try:
        existing = _lstat_at(parent_fd, requested_path.name)
        if existing is not None:
            if stat_mod.S_ISLNK(existing.st_mode):
                raise HTTPException(status_code=403, detail=dict(_LINK_REFUSAL))
            if stat_mod.S_ISDIR(existing.st_mode):
                raise HTTPException(status_code=409, detail=f"Directory already exists: {path}")
            raise HTTPException(status_code=409, detail=f"A file already exists at: {path}")
        try:
            os.mkdir(requested_path.name, dir_fd=parent_fd)
            stat = os.stat(requested_path.name, dir_fd=parent_fd, follow_symlinks=False)
        except Exception as e:
            _log_failure("Folder create error", e)
            raise HTTPException(status_code=500, detail=f"Failed to create folder: {type(e).__name__}") from e
    finally:
        os.close(parent_fd)

    logger.info(f"Created directory: {requested_path}")
    return {
        "success": True,
        "path": path,
        "type": "directory",
        "modified": _iso_z_from_mtime(stat.st_mtime)
    }
