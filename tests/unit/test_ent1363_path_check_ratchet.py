"""A file that checks a path by its text and then touches the filesystem
states how it treats links, or is on a list with a reason (trinity-enterprise#1363).

`normpath`, `abspath`, `commonpath` and a bare `relative_to` say where a path
string points. They say nothing about a link below the checked root, and the
operation that follows goes wherever that link goes.

The rule, per Python file in the backend and the agent server:

  * the file contains a textual path check AND a file operation, and
  * it contains no link-aware step at all

→ it must be named in `fixtures/ent1363_path_check_baseline.json` with the
reason it is safe.

Link-aware means: `Path.resolve()` (it follows links, so a containment test on
its result is a test on the real location), `os.path.realpath`, `O_NOFOLLOW` or
a `*nofollow*` helper, `is_symlink()` / `islink()`, `lstat()`,
`follow_symlinks=`, `symlinks=`.

A new file is held to zero. The baseline may only shrink: an entry whose file
no longer matches fails too. Matching is on code only (comments and string
literals are blanked), and it is deliberately coarse — a match means "read this
file with links in mind", never "this is wrong". One link-aware step anywhere
clears the whole file, so this is a floor under review, not a substitute.
"""
import io
import json
import re
import tokenize
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
_AGENT_SERVER = _REPO / "docker" / "base-image" / "agent_server"
_BASELINE = Path(__file__).parent / "fixtures" / "ent1363_path_check_baseline.json"

#: Not the platform's request-handling code: Alembic revisions never take a
#: path from a request, and the private submodule owns its own guard (#1677).
_SKIPPED_DIRS = {"migrations", "enterprise", "__pycache__"}

PATH_CHECK = re.compile(
    r"\bnormpath\(|\babspath\(|\bis_relative_to\(|\brelative_to\(|\bcommonpath\("
)
FILE_OPERATION = re.compile(
    r"\bopen\(|\.read_text\(|\.read_bytes\(|\.write_text\(|\.write_bytes\("
    r"|\bshutil\.(?:copy|copy2|copytree|move|rmtree)\(|\bmake_archive\(|\.extractall\(|\.extract\("
    r"|\btarfile\.|\bzipfile\.|\.unlink\(|\bos\.remove\("
)
#: `.resolve()` with no argument is `Path.resolve`; `policy.resolve(name)` is not.
LINK_AWARE = re.compile(
    r"\.resolve\(\s*\)|\brealpath\(|\bis_symlink\(|\bislink\(|\bfollow_symlinks\b"
    r"|nofollow|\blstat\(|\bsymlinks\s*=",
    re.IGNORECASE,
)
#: Locating the module's own directory is not a check on someone's path.
_OWN_LOCATION = re.compile(r"Path\(\s*__file__\s*\)\.resolve\(\)|abspath\(\s*__file__\s*\)")


def code_only(source: str) -> str:
    """The source with comments and string literals blanked out in place, so
    every other character keeps its neighbours."""
    lines = source.splitlines(keepends=True)
    try:
        spans = [
            (tok.start, tok.end)
            for tok in tokenize.generate_tokens(io.StringIO(source).readline)
            if tok.type in (tokenize.COMMENT, tokenize.STRING)
        ]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return source  # unparsable: judge the raw text rather than skip the file
    for (srow, scol), (erow, ecol) in spans:
        for row in range(srow, erow + 1):
            line = lines[row - 1]
            body = line.rstrip("\r\n")
            start = scol if row == srow else 0
            end = ecol if row == erow else len(body)
            lines[row - 1] = body[:start] + " " * (end - start) + body[end:] + line[len(body):]
    return "".join(lines)


def needs_a_statement(source: str) -> bool:
    """True when `source` checks a path, touches the filesystem, and shows no
    sign of having considered links."""
    code = _OWN_LOCATION.sub("", code_only(source))
    return bool(PATH_CHECK.search(code) and FILE_OPERATION.search(code) and not LINK_AWARE.search(code))


def _python_files(root: Path):
    for path in sorted(root.rglob("*.py")):  # rglob: a subpackage is not out of sight (Invariant #1)
        if _SKIPPED_DIRS.isdisjoint(path.relative_to(root).parts):
            yield path


def _matching() -> set:
    return {
        path.relative_to(_REPO).as_posix()
        for root in (_BACKEND, _AGENT_SERVER)
        for path in _python_files(root)
        if needs_a_statement(path.read_text(encoding="utf-8"))
    }


def _baseline() -> dict:
    return json.loads(_BASELINE.read_text(encoding="utf-8"))["files"]


def test_both_trees_are_walked():
    """A guard over one of the two trees is not a guard (Invariant #5)."""
    assert sum(1 for _ in _python_files(_BACKEND)) > 200
    assert sum(1 for _ in _python_files(_AGENT_SERVER)) > 20
    assert any(len(p.relative_to(_BACKEND).parts) > 2 for p in _python_files(_BACKEND))


def test_no_file_joins_the_list():
    new = sorted(_matching() - set(_baseline()))
    assert not new, (
        "These files check a path by its text and then touch the filesystem without any "
        "link-aware step (Path.resolve(), realpath, O_NOFOLLOW, is_symlink/lstat):\n  "
        + "\n  ".join(new)
        + "\nHandle links where the path is used, or add the file to "
        "tests/unit/fixtures/ent1363_path_check_baseline.json with the reason it is safe."
    )


def test_the_list_only_shrinks():
    gone = sorted(set(_baseline()) - _matching())
    assert not gone, (
        "These files no longer match and must leave the baseline, so the check keeps "
        "holding them:\n  " + "\n  ".join(gone)
    )


def test_every_entry_carries_a_reason():
    for name, reason in _baseline().items():
        assert isinstance(reason, str) and len(reason.strip()) >= 20, name


# --- the detector itself ----------------------------------------------------

CHECK_THEN_OPEN = """
def read(root, name):
    target = os.path.normpath(os.path.join(root, name))
    if not target.startswith(root + os.sep):
        raise ValueError(name)
    return open(target).read()
"""


def test_a_check_followed_by_an_operation_is_seen():
    assert needs_a_statement(CHECK_THEN_OPEN)


@pytest.mark.parametrize("line", [
    "    real = os.path.realpath(target)",
    "    real = Path(target).resolve()",
    "    write_bytes_nofollow(name, b'', base=root)",
    "    if target.is_symlink(): raise ValueError(name)",
    "    if os.path.islink(target): raise ValueError(name)",
    "    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)",
    "    st = os.lstat(target)",
    "    st = os.stat(target, follow_symlinks=False)",
])
def test_a_link_aware_step_takes_the_file_off_the_list(line):
    assert not needs_a_statement(CHECK_THEN_OPEN.replace("    return", line + "\n    return"))


@pytest.mark.parametrize("mention", [
    "    # realpath would be better here\n",
    '    """Does not use is_symlink() or O_NOFOLLOW."""\n',
    '    note = "lstat"\n',
])
def test_a_mention_in_a_comment_or_a_string_is_not_a_link_aware_step(mention):
    assert needs_a_statement(CHECK_THEN_OPEN.replace("    target =", mention + "    target ="))


@pytest.mark.parametrize("source", [
    "def f(p):\n    return p.read_text()\n",                              # operation, no check
    "def f(root, p):\n    return os.path.normpath(root + p)\n",          # check, no operation
    "HERE = Path(__file__).resolve().parent\nDATA = open(HERE / 'x').read()\n",  # its own location
    "def f():\n    # normpath(p) then open(p)\n    return 1\n",             # only in a comment
    "def f(policy, name, p):\n    t = policy.resolve(name)\n    return open(p).read()\n",  # no path check at all
])
def test_what_is_not_a_check_then_operation_is_left_alone(source):
    assert not needs_a_statement(source)


@pytest.mark.parametrize("source", [
    "import os\ndef read(root, name):\n    t = os.path.normpath(os.path.join(root, name))\n    return open(t).read()\n",
    "def f(root, n):\n    t = os.path.abspath(n)\n    with open(t) as fh:\n        return fh.read()\n",
    'def f(root, n):\n    """Doc.\n\n    More doc."""\n    t = n.relative_to(root); return n.read_bytes()\n',
    "def f(policy, root, n):\n    policy.resolve(n)\n    t = os.path.normpath(n)\n    return open(t).read()\n",
    "def f(root, n):\n    t = os.path.abspath(n)  # trailing comment\n    shutil.copy2(t, root)\n",
])
def test_the_operation_is_seen_wherever_it_sits_on_the_line(source):
    assert needs_a_statement(source)


def test_blanking_keeps_every_other_character_in_place():
    source = 'x = 1  # note\ny = "text"\nz = """a\nb"""\nw = 2\n'
    blanked = code_only(source)
    assert len(blanked) == len(source) and blanked.count("\n") == source.count("\n")
    assert "note" not in blanked and "text" not in blanked and "x = 1" in blanked and "w = 2" in blanked


def test_an_unparsable_file_is_judged_not_skipped():
    assert needs_a_statement("def broken(:\n    t = normpath(p)\n    open(t)\n")
