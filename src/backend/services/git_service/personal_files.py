"""People's files in an agent's home: which paths they are, and when they may be
taken out of Git (abilityai/trinity-enterprise#1845).

Taking one out of the index is only safe where the agent server keeps the live
copy through the next rebase (`agent_server/utils/untracked_guard.py`). So both
untrack paths, a Push and an agent start, leave these alone on an image without
it: that agent gets the ignore lines only. A Push still untracks every OTHER rule
there, as before: a committed credential should leave the index.
"""
import shlex
from typing import Tuple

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

# The Google login's email and the Gemini CLI's token files. Credentials, so in
# the protected floor too.
_GEMINI_LOGIN_FILES: Tuple[str, ...] = (
    ".gemini/google_accounts.json",
    ".gemini/gemini-credentials.json",
    ".gemini/mcp-oauth-tokens.json",
    ".gemini/a2a-oauth-tokens.json",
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
    *_CONVERSATION_PATTERNS,
    ".claude/projects/**/*.jsonl",  # ignored by `.claude/projects/`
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


def _is_conversation(path: str) -> bool:
    """Is this untracked path a stored conversation?"""
    path = path.strip('"')  # git quotes a name that is not plain ASCII
    if path.startswith(".claude/projects/"):
        return path.endswith(".jsonl")
    return any(
        path.startswith(p) if p.endswith("/") else path == p
        for p in _CONVERSATION_PATTERNS
    )
