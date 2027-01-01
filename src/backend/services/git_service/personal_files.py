"""People's files in an agent's home: which paths they are, and when they may be
taken out of Git (abilityai/trinity-enterprise#1845).

Taking one out of the index is only safe where the agent server keeps the live
copy through the next rebase (`agent_server/utils/untracked_guard.py`). On an
image without it, both untrack paths, a Push and an agent start, FREEZE these
instead: Git's skip-worktree flag keeps the repository's old copy and commits no
new turn. While the live file holds content its committed copy lacks, Git refuses
an update that changes or deletes it, and the live file stays. Without such
content it follows the repository, as any tracked file does: a deletion there
deletes it here. The image with the guard clears the flag first and then untracks.
A Push still untracks every OTHER rule on both, as before: a committed credential
should leave the index.
"""
import re
import shlex
from typing import List, Optional, Tuple

# Conversations a runtime keeps in the agent's home. HOME is the repo root, so a
# sync committed every person's turns. `.gemini/tmp/` holds the Gemini CLI's
# conversations, saved tool outputs and prompt logs; whole, so its private
# project memory stops syncing too, as Claude Code's under `.claude/projects/`
# already does. `.gemini/history/` is its
# checkpoint copy of the agent's files. The `.claude` and `.codex` lines cover a
# session a person runs in the agent's terminal. Each names one folder or file:
# GEMINI.md, commands/, skills/, agents/ and policies/ are authored content.
_CONVERSATION_PATTERNS: Tuple[str, ...] = (
    ".gemini/tmp/",
    ".gemini/history/",
    ".claude/history.jsonl",
    ".codex/sessions/",
    ".codex/history.jsonl",
)

# Every stored conversation: the protected floor, so an agent's own `!` line cannot
# bring one back. Of Claude Code's `.claude/projects/` (an ordinary default) only
# the conversations are in it: the memory notes beside them are the agent's work,
# and an owner may choose to sync those.
_PROTECTED_CONVERSATION_PATTERNS: Tuple[str, ...] = (
    *_CONVERSATION_PATTERNS,
    ".claude/projects/**/*.jsonl",
)

# The Google login's email and the Gemini CLI's token files. Credentials, so in
# the protected floor too.
_GEMINI_LOGIN_FILES: Tuple[str, ...] = (
    ".gemini/google_accounts.json",
    ".gemini/gemini-credentials.json",
    ".gemini/mcp-oauth-tokens.json",
    ".gemini/a2a-oauth-tokens.json",
)

# abilityai/trinity-enterprise#1901: Codex's login files in the CLI's default
# folder, each with what its owner is told to replace. A Codex agent's turns read
# them from CODEX_HOME (`.tmp/codex`), not from here. Credentials, so in the
# protected floor, and an agent's start takes a committed copy out of the index on
# every image (not guard-gated, unlike people's files). The owner tier to read is
# `file_path_policy.SECRET_FILE_CLASS_PATTERNS`.
_CODEX_LOGINS: Tuple[Tuple[str, str], ...] = (
    (".codex/auth.json",
     "The Codex login in {path}: revoke it with its provider, then log in again. On an agent "
     "that runs on Codex the command is `CODEX_HOME=~/.tmp/codex codex login --device-auth`"),
    # What `codex mcp login` stores when the system has no keyring.
    (".codex/.credentials.json",
     "The MCP server tokens in {path}: revoke them where they were issued, then sign those "
     "servers in again"),
)
_CODEX_LOGIN_FILES: Tuple[str, ...] = tuple(path for path, _ in _CODEX_LOGINS)
# Shell filter: of the paths on stdin, the login files.
_LOGIN_FILES_FILTER = "grep -xF " + " ".join(f"-e {shlex.quote(p)}" for p in _CODEX_LOGIN_FILES)
# Shell, for after a `git add`: the next commit adds no login file, whatever the
# ignore rules say. The agent server's twin is `routers/git.py::_keep_codex_logins_out`.
# No double quotes, `$` or backslash: it is spliced into `bash -c "cd <dir> && <cmd>"`.
_KEEP_LOGIN_FILES_OUT = (
    "git -c core.hooksPath=/dev/null rm -r -f -q --cached --sparse --ignore-unmatch -- "
    + " ".join(_CODEX_LOGIN_FILES)
)

# abilityai/trinity-enterprise#1373: the folders the platform writes uploaded
# documents into (see the comment where `_GITIGNORE_PATTERNS` takes them). A
# named constant because the start path untracks exactly these and nothing
# else (`gitignore_clone._build_untrack_personal_files_command`).
_DROPPED_DOCUMENT_PATTERNS: Tuple[str, ...] = (
    "/inbox/*/**",
    "/uploads/*/**",
)

_GUARD_GATED_UNTRACK_PATTERNS: Tuple[str, ...] = (
    *_DROPPED_DOCUMENT_PATTERNS,
    *_PROTECTED_CONVERSATION_PATTERNS,
)
_UNTRACK_GUARD_PROBE_TOKEN = "keep_untracked_files"


def _pathspec(pattern: str, magic: str = "glob") -> str:
    """A managed ignore pattern of the shapes in
    `_GUARD_GATED_UNTRACK_PATTERNS` (`/a/*/**`, `a/b/`, `a/b`) as a git
    pathspec."""
    path = pattern.lstrip("/")
    return f":({magic}){path}**" if path.endswith("/") else f":({magic}){path}"


def _untrack_guard_probe(probe_path: str) -> str:
    """Shell test: does this container's agent server keep untracked files?
    Fails SAFE: a missing file or an older one reads as "no"."""
    return (
        f"grep -qsF -- {shlex.quote(_UNTRACK_GUARD_PROBE_TOKEN)} {shlex.quote(probe_path)}"
    )


def _specs(magic: str = "glob") -> str:
    """Every gated pattern as shell-quoted pathspecs."""
    return " ".join(
        shlex.quote(_pathspec(p, magic)) for p in _GUARD_GATED_UNTRACK_PATTERNS
    )


def _unfreeze_command() -> str:
    """Shell: clear the skip-worktree flag on every frozen file, also one the
    agent's own `!` line keeps in Git by now. Must run before `git rm --cached`,
    which refuses a flagged path without `--sparse`. Writes nothing when no file is
    frozen. An index write can run a repository hook, so it carries the no-hook
    option (trinity-enterprise#1770), as the freeze does."""
    specs = _specs()
    return (
        f"{{ ! git ls-files -t -- {specs} | grep -q '^S ' || "
        f"git ls-files -t -z -- {specs} | "
        "while IFS= read -r -d '' entry; do "
        'case "$entry" in "S "*) printf \'%s\\0\' "${entry#S }";; esac; done | '
        "git -c core.hooksPath=/dev/null update-index -z --no-skip-worktree --stdin; }"
    )


def _freeze_command() -> str:
    """Shell: set the skip-worktree flag on every tracked, ignored personal file,
    and clear it on one that is no longer ignored. Writes the index only when a
    flag has to change: the agent's own Git commands want the same lock."""
    specs = _specs()
    ignored = "git ls-files -ci --exclude-standard"
    return (
        f"{{ {{ [ \"$(git ls-files -t -- {specs} | grep -c '^S ')\" = "
        f"\"$({ignored} -t -- {specs} | grep -c '^S ')\" ] || {_unfreeze_command()}; }} && "
        f"{{ ! {ignored} -t -- {specs} | grep -q '^H ' || "
        f"{ignored} -z -- {specs} | git -c core.hooksPath=/dev/null update-index -z --skip-worktree --stdin; }}; }}"
    )


def _is_conversation(path: str) -> bool:
    """Is this untracked path a stored conversation?"""
    path = path.strip('"')  # git quotes a name that is not plain ASCII
    if path.startswith(".claude/projects/"):
        return path.endswith(".jsonl")
    return any(
        path.startswith(p) if p.endswith("/") else path == p
        for p in _CONVERSATION_PATTERNS
    )


def _login_notice(paths: Tuple[str, ...]) -> str:
    """What the owner is told about the login files among these untracked paths."""
    found = [(path, advice.format(path=path)) for path, advice in _CODEX_LOGINS if path in paths]
    return (
        f"removed the Codex login {'file' if len(found) == 1 else 'files'} "
        f"{' and '.join(path for path, _ in found)} from the next commit; nothing changed on "
        "the agent. Copies committed earlier are still in the repository's history, so do not "
        f"add them back: replace what they hold. {'. '.join(advice for _, advice in found)}"
    )


def _is_personal(path: str) -> bool:
    """Is this path one the two untrack paths handle?"""
    parts = path.split("/")
    return _is_conversation(path) or (parts[0] in ("inbox", "uploads") and len(parts) > 2)


# The text is the agent's (its answer, or its own `sync-state.json`): a longer one
# would hold the event loop in the searches below, and the name is shown to a person.
_READ_CHARS = 8 * 1024
_NAME_CHARS = 200
_KEEPS_OWN_COPY = "keeps its own copy of"
_LOCAL_CHANGES_REFUSED = "local changes to the following files would be overwritten"
_NOT_UPTODATE_RE = re.compile(r"Entry '(.+?)' not uptodate")
_PULL_WOULD_OVERWRITE_RE = re.compile(
    r"The update would overwrite files you created: (.+?)\. Move or rename them", re.S)


def _refused_paths(text: str) -> List[str]:
    """The files named in Git's refusal, or in the agent server's words for it."""
    paths = [line.strip() for line in text.splitlines() if line.startswith("\t")]
    paths += _NOT_UPTODATE_RE.findall(text)
    for listed in _PULL_WOULD_OVERWRITE_RE.findall(text):
        paths += listed.split(", ")
    return paths


def _sentence(what: str) -> str:
    return (
        f"The repository changed or deleted {what} this agent {_KEEPS_OWN_COPY}, so Git "
        "stopped. The agent's copy is safe. Delete it from the repository, update "
        "the agent's base image, then stop and start the agent."
    )


# For a platform alert, which speaks for the platform: no word of the agent's in it.
KEPT_FILE_REFUSED = _sentence("a conversation or document")


def explain_kept_file_refusal(text: Optional[str]) -> Optional[str]:
    """The sentence a person reads when Git refused to touch a frozen file, else
    None. Said here because the agent that meets this runs an older image.

    It happens when someone changed or deleted that file in the repository and
    the live one has new content, so the agent's copy is safe. A
    background sync records only the first line of Git's error, which names no
    file; it commits or stashes every ordinary edit first, so a refusal without
    a name is about a frozen one.
    """
    if not isinstance(text, str):
        return None
    text = text[:_READ_CHARS]
    paths = _refused_paths(text)
    named = next((p for p in paths if _is_personal(p)), None)
    if named is None and (paths or _LOCAL_CHANGES_REFUSED not in text):
        return None
    return _sentence(f"{named[:_NAME_CHARS]}, which") if named else KEPT_FILE_REFUSED


def is_kept_file_refusal(text: Optional[str]) -> bool:
    """Is this recorded sync error the sentence above?"""
    return _KEEPS_OWN_COPY in (text or "")[:_READ_CHARS]
