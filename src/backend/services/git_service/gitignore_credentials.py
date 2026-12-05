"""Credential file classes in the managed `.gitignore`, and the untrack that
keeps an already-committed one from being committed again.

An agent's repository root is its home directory, so every credential file a
CLI or the platform writes there is a commit candidate, and the managed ignore
rules are what keeps it out of the unattended auto-sync's `git add -A`.

WHICH CLASSES. The platform already names its credential and secret file
classes in two curated catalogs: `services/file_path_policy.py` (credential,
runtime-config and secret file classes the Files surface guards) and
`services/credential_paths.py` (the paths credential injection itself writes).
Every home-relative entry there is ignored by the managed rules, credential
stores in the protected region an agent cannot override; the few deliberate
exemptions are listed with their reasons in
`tests/unit/test_credential_files_ignored.py`, which reads both catalogs at test
time, so a class added there later fails CI until the rules follow. A few stores
outside both catalogs are here too: browser profiles, backup copies of the MCP
config, a `.credentials/` folder, a dotenv by another name. The home-directory
stores are root-anchored (`/.aws/`, or a middle slash) so a project fixture such
as `tests/fixtures/.aws/config` is not taken for one.

"Cannot override" means from the agent's ROOT `.gitignore`. A `.gitignore`
deeper in the tree can still re-include a file under git's own precedence;
`build_untrack_credential_files_command` respects that rather than fighting it
on every start.

Pure of Docker. `gitignore.py` and `gitignore_clone.py` reach this module
through the module object (#1028).
"""
import shlex
from typing import Iterable, Tuple

from . import gitignore_sweep


# In `_GITIGNORE_PATTERNS` order (the guide fence and the protected floor follow
# it). `.mcp.json.*` must stay ahead of the `!.mcp.json.template` negation at
# the constant's tail, or the floor would take the committed template with it.
CREDENTIAL_FILE_PATTERNS: Tuple[str, ...] = (
    ".env",
    ".env.*",
    ".mcp.json",
    ".mcp.json.*",  # backup copies carry the same bearer key
    # trinity-enterprise#986: the Gemini equivalents. settings.json carries the
    # Trinity MCP bearer token (as .mcp.json does), oauth_creds.json the Google
    # login, installation_id the CLI's persistent usage-statistics id. Targeted,
    # not `.gemini/`: GEMINI.md and commands/ are authored content.
    ".gemini/settings.json",
    ".gemini/oauth_creds.json",
    ".gemini/installation_id",
    "credentials.json",
    ".credentials.json",  # Claude Code's login file; the line above misses the dot
    "credentials.env",
    "/.credentials/",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "/.git-credentials",  # home-directory stores: root-anchored, so a nested
    "/.netrc",  # fixture of the same name is not taken for one
    "/.pypirc",
    "/.aws/",
    "/.gcp/",
    "/.kube/",
    ".docker/config.json",
    ".config/gh/",
    ".config/gcloud/",
    ".config/rclone/",
    ".config/google-chrome/",  # browser profiles: cookies, saved logins
    ".config/chromium/",
    ".terraform.d/credentials.tfrc.json",
    ".codex/auth.json",
    ".tmp/codex/",  # CODEX_HOME (#1187): the Codex login and MCP config
)

# Usually secrets, but a project may commit one deliberately (an `app.env` with
# no secret in it, a project `.npmrc` without a token): ignored by default, and
# an agent may negate them.
OVERRIDABLE_SECRET_PATTERNS: Tuple[str, ...] = (
    "*.env",
    ".npmrc",
)

# The rest of the catalogued credential and secret classes that other, broader
# managed rules ignore (shell histories, runtime transcripts, the platform's own
# credential-helper file and its backups). Not rules of their own: the untrack
# adds them to the protected credential rules, so a committed one is untracked
# without a Push too. The untrack still asks git, so an agent's `!` re-include
# of an overridable one keeps it tracked.
CATALOGUED_SECRET_PATTERNS: Tuple[str, ...] = (
    *OVERRIDABLE_SECRET_PATTERNS,
    ".bash_history",
    ".*_history",
    ".claude/history.jsonl",
    ".claude/projects/**/*.jsonl",
    ".codex/sessions/",
    ".gemini/tmp/*/chats/",
    ".trinity/git-credential",
    ".trinity/backup/",
)


def _rules_file(patterns: Iterable[str]) -> str:
    """Shell that writes ``patterns`` to a temporary exclude file named by
    ``$F``, removed when the shell exits.

    A real file, not process substitution: git sizes an exclude file with
    ``fstat`` and reads nothing from a pipe. It lives in the repository's git
    directory so it cannot be committed and needs no writable ``$TMPDIR``.
    """
    lines = " ".join(shlex.quote(p) for p in patterns)
    return (
        'F=$(mktemp "$(git rev-parse --absolute-git-dir)/trinity-credential-rules.XXXXXX") && '
        "trap 'rm -f \"$F\"' EXIT && "
        f"printf '%s\\n' {lines} > \"$F\""
    )


def credential_paths_probe(patterns: Iterable[str], pathspec: str) -> str:
    """Shell that sets ``$cred`` to the lines of ``$ignored`` (the Push sweep's
    tracked-and-ignored list) that the credential rules alone also match.

    Git's own matcher (``--exclude-from``), never a Python glob or a pathspec
    translation; both lists carry git's quoting, so a whole-line fixed-string
    ``grep`` compares like with like. Computed BEFORE the ``git rm``, since
    nothing is tracked to ask about afterwards. Never fails the caller's chain:
    the Push sweep's behaviour does not depend on it.
    """
    return (
        'cred=; { [ -z "$ignored" ] || { '
        + _rules_file(patterns)
        + f' && cred=$(git ls-files -ci --exclude-from="$F" -- {pathspec} | '
        "LC_ALL=C grep -Fx -f <(printf '%s\\n' \"$ignored\")); }; :; }"
    )


def build_untrack_credential_files_command(git_dir: str, patterns: Iterable[str]) -> str:
    """Untrack the committed files that git's effective rules ignore AND a
    credential rule matches, and nothing else.

    Run at agent start, agent creation, when auto-sync is turned on, and before
    repository initialization stages anything. An ignore rule never untracks a
    tracked file: without this, an auto-sync agent that is never Pushed
    re-commits every refresh of a credential file committed before its rule
    existed, a rotated value included.

    THE INTERSECTION is the point. The credential-only query
    (``--exclude-from``) finds candidates; feeding them as literal pathspecs to
    the effective query (``--exclude-standard``) keeps only those the
    repository's own rules ignore, so a nested ``.gitignore`` that re-includes
    a file is respected. Untracking such a file would only see the next
    ``git add -A`` re-add it, on every start. Unlike the Push sweep there is no
    authored-``.trinity/`` exemption: a key file inside ``.trinity/pipelines/``
    is still a key file.

    NUL-delimited between the git calls and ``GIT_LITERAL_PATHSPECS=1`` on the
    receiving side, so a space, a newline or a ``*`` in a name is a literal.
    POSIX userland only (``xargs -0 -r`` is accepted by GNU and BSD alike).
    ``pipefail`` around the untrack, so a failing git call in a pipeline fails
    the command.

    Index only; the working tree is untouched. Reports through the sweep's
    ``removed`` tags (so ``gitignore_sweep._parse_gitignore_sweep`` reads it)
    and the credential tags, only AFTER a successful ``git rm``. Reported
    names keep git's default ``core.quotePath`` quoting, which keeps the
    line-delimited report parseable.
    """
    q = shlex.quote
    sw = gitignore_sweep
    candidates = 'git ls-files -ci -z --exclude-from="$F"'
    effective = "GIT_LITERAL_PATHSPECS=1 xargs -0 -r git ls-files -ci --exclude-standard"
    script = (
        f"set -o pipefail && cd {q(git_dir)} && "
        + _rules_file(patterns)
        + f" && cred=$({candidates} | {effective} --) && "
        'if [ -n "$cred" ]; then '
        f"{candidates} | {effective} -z -- | "
        # `-f`: a file staged differently from both HEAD and the working tree
        # would otherwise abort the whole batch. `--cached` never touches disk.
        "GIT_LITERAL_PATHSPECS=1 xargs -0 -r git rm --cached -f --quiet -r --; "
        # The report below truncates with `head`; under pipefail the writer's
        # SIGPIPE would fail a command whose untrack already succeeded.
        "fi && set +o pipefail && "
        '{ [ -z "$cred" ] || { '
        'n=$(printf \'%s\\n\' "$cred" | wc -l | tr -d " ") && '
        f"shown=$(printf '%s\\n' \"$cred\" | head -n {sw._SWEEP_PROBE_LINE_CAP}) && "
        f"echo \"{sw._SWEEP_TAG_REMOVED_COUNT}$n\" && "
        f"echo \"{sw._SWEEP_TAG_CREDENTIAL_COUNT}$n\" && "
        f"printf '%s\\n' \"$shown\" | sed 's#^#{sw._SWEEP_TAG_REMOVED}#' && "
        f"printf '%s\\n' \"$shown\" | sed 's#^#{sw._SWEEP_TAG_CREDENTIAL}#'; }}; }}"
    )
    return f"bash -c {shlex.quote(script)}"


def build_history_credential_check_command(git_dir: str, patterns: Iterable[str]) -> str:
    """List the paths in the local history (``HEAD`` and ``main``) that a
    credential rule matches and the repository's own rules still ignore, one
    per line under the sweep's history tag; nothing when there is no history.

    For first connection to an EMPTY remote, which pushes that whole history:
    untracking a file only commits its deletion on top, and every earlier
    commit that holds it would be published. The caller refuses instead.

    Git's matcher twice, as in the untrack: ``check-ignore --no-index`` against
    the credential rules alone, inside a throwaway repository with an empty work
    tree (so neither a ``.gitignore`` nor the real ``info/exclude`` is read: an
    exclude entry is not a credential rule), then against the repository's own
    rules, so a re-include is respected. Exit 1 from ``check-ignore`` means
    "none matched". Each path once, at most ``HISTORY_CREDENTIAL_CAP``, plus the
    exact count: every commit that touched a path names it again.
    """
    q = shlex.quote
    tag = gitignore_sweep._SWEEP_TAG_HISTORY_CREDENTIAL
    count_tag = gitignore_sweep._SWEEP_TAG_HISTORY_CREDENTIAL_COUNT
    cap = gitignore_sweep.HISTORY_CREDENTIAL_CAP
    none_is_fine = "r=$?; [ $r -le 1 ]"
    script = (
        f"set -o pipefail && cd {q(git_dir)} && "
        + _rules_file(patterns)
        + ' && E=$(mktemp -d "$(git rev-parse --absolute-git-dir)/trinity-empty.XXXXXX") && '
        "trap 'rm -rf \"$F\" \"$E\"' EXIT && "
        'git init -q --template= "$E/r" && '
        "if git rev-parse -q --verify HEAD >/dev/null; then "
        "revs=HEAD; git rev-parse -q --verify refs/heads/main >/dev/null && revs='HEAD refs/heads/main'; "
        "hist=$(git log --format= --name-only -z $revs -- | "
        '{ GIT_DIR="$E/r/.git" GIT_WORK_TREE="$E/r" git -c core.excludesFile="$F" '
        f"check-ignore --no-index -z --stdin; {none_is_fine}; }} | "
        f"{{ git check-ignore --no-index -z --stdin; {none_is_fine}; }} | "
        "tr '\\0' '\\n' | LC_ALL=C sort -u) && "
        f"{{ [ -z \"$hist\" ] || {{ printf '%s\\n' \"$hist\" | sed -n '1,{cap}p' | sed 's#^#{tag}#' && "
        f"printf '{count_tag}%s\\n' \"$(printf '%s\\n' \"$hist\" | wc -l | tr -d ' ')\"; }}; }}; "
        "fi"
    )
    return f"bash -c {shlex.quote(script)}"
