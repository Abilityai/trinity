#!/usr/bin/env python3
"""
Lint check: ban bare `sys.modules` mutations in tests/.

Issue #762: cross-file sys.modules pollution is a recurring class of test bug.
Test files that do top-level `sys.modules["X"] = stub` (or `del`, `setdefault`,
`pop`, `update`) leak stubs across the pytest session and break unrelated tests
that re-import the same module later.

Allowed patterns:
  - inside an explicit allowlist of conftest paths
    (tests/conftest.py, tests/*/conftest.py)
  - via `monkeypatch.setitem(sys.modules, ...)` to stub a module, and
    `module_split_guard.evict(monkeypatch, ...)` (tests/module_split_guard.py)
    to evict one: it also restores the parent package attribute (see below)
  - `monkeypatch.delitem(sys.modules, ...)` of a top-level name, and of any
    name under tests/unit/ (see below)
  - named snapshot/restore helpers identified by the `_STUBBED_MODULE_NAMES`
    + `_restore_sys_modules` fixture pair already established in
    tests/unit/test_telegram_webhook_backfill.py
  - files listed in tests/lint_sys_modules_baseline.txt (pre-existing
    violations grandfathered in at adoption time, Issue #762; new violations
    in baselined files are NOT permitted — only the existing line count is)

Banned in EVERY test file, with no exemption and no baseline (a hard failure —
the runner-killer class, trinity-enterprise#620 / #728):
  - an UNGUARDED module-level eviction of a whole package — a top-level
    `for ... in list(sys.modules): ... sys.modules.pop(...)` loop that is not
    nested under an `if`. It re-registers the package under a fresh module
    object, so any earlier-collected file that bound a function from the old
    copy and later patches by dotted string patches the wrong copy. For
    `agent_server` that meant test_drain_bounded.py ran the REAL drain, whose
    cgroup orphan sweep SIGKILLed the CI runner on every shard and a
    developer's desktop session. Nest the loop under the path guard
    (precedent: tests/unit/test_git_status_dual_ahead_behind.py):

        _existing = sys.modules.get("agent_server")
        if _existing is None or not any(_real_path in p for p in
                                        (getattr(_existing, "__path__", None) or [])):
            for _mod in list(sys.modules): ...

    and patch through the bound function's `__globals__` on the other side.

Banned at any scope outside the allowlist (module level, function body, fixture
body):
  - `sys.modules[key] = value`
  - `sys.modules.setdefault(key, value)`
  - `sys.modules.update(...)`
  - `del sys.modules[key]`
  - `sys.modules.pop(key)`

Banned outside tests/unit/, even in a file with the snapshot/restore helpers
(baselined like the rest):
  - `monkeypatch.delitem(sys.modules, <dotted or computed name>)` (#3390). It
    puts back only the sys.modules entry. The re-import that usually follows
    also rebinds the parent package attribute, and nothing restores that, so
    the rest of the session runs two copies of the module: a test that patches
    one copy runs code that reads the other (#3272's 40 failures). Under
    tests/unit/ the conftest's split guard repairs it after every test;
    nothing does in the other suites. A literal top-level name ("database")
    has no parent attribute and stays allowed.

Banned in every test file, conftest files included, with its own strict
baseline (#4971, was #4972):
  - `patch.dict(sys.modules, ...)` in any form: a `with` block, a decorator,
    an `ExitStack.enter_context(...)` argument, `patcher.start()`, the
    `"sys.modules"` string target or the `in_dict=` keyword, and through the
    file's own aliases (`from unittest.mock import patch as _patch`,
    `import unittest.mock as um`, `import sys as _sys`,
    `from sys import modules`, `m = sys.modules`). On exit it clears
    sys.modules and rebuilds it from the snapshot it took on entry, so every
    module first imported inside the block is evicted and the next import
    makes a second copy: a stubbed `database` that stayed in a module
    imported inside the block (#211, #4635), httpx's exception map cached
    against an httpcore the block then dropped (#4396 / #4439), a parent
    package attribute left on the evicted copy (#3390). The unit island's
    split guard cannot repair it: it never saw the module before the block.
    Neither the `_STUBBED_MODULE_NAMES` helper pair nor tests/unit/ exempts
    it. The conftest pin of httpcore (#4447) keeps `httpcore` and the
    submodules loaded with it in every snapshot; it does not protect a test
    that removes httpcore's submodules from sys.modules while the top-level
    `httpcore` stays (the re-imported submodules carry a second ConnectError
    that escapes `except httpx.HTTPError`). Anything dynamic beyond the
    aliases above (`getattr(sys, "modules")`, a dict handed through a
    function, `pd = patch.dict`, `m: dict = sys.modules`, a walrus or tuple
    assignment, `os.sys.modules`) is not seen, and the matcher reads names
    file-wide, so a `*patch.dict(sys.modules)` lookalike or a name rebound
    elsewhere can be flagged.
    Its baseline, tests/lint_sys_modules_patch_dict_baseline.txt, only
    shrinks: a count above its entry fails (a file with no entry has 0), and
    so does a count below it ("lower the entry"), so a paydown is recorded in
    the change that makes it. `--base-ref <rev>` also fails a baseline that
    adds a path or raises a count against that revision, which one checkout
    cannot see when the source and its entry grow together. A file renamed
    or moved since <rev> (an R pair in `git diff -M --name-status <rev> HEAD`)
    takes its old path's entry with it: an equal or lower count at the new
    path passes (a lower one still needs its entry lowered, as above), and a
    higher one fails. So a use can travel with a file that moves. git pairs
    a rename only at 50% similarity or more (its default), so a file renamed
    with more than half of it rewritten is a delete plus an add, and its new
    path has no allowance. Renames are read between <rev> and the committed
    HEAD, not the working tree; when git cannot report them, the comparison
    runs on paths alone and prints a notice.

CLI:
  python tests/lint_sys_modules.py [--base-ref <rev>]
        Exit 0 if zero NEW violations vs baseline; 1 otherwise. With
        --base-ref, also compare the patch.dict baseline with the one at
        <rev> (`git show`), carrying a renamed file's entry to its new
        path (`git diff -M`); a revision or file that cannot be read skips
        that comparison with a printed notice.
  python tests/lint_sys_modules.py --regenerate-baseline
        Overwrite tests/lint_sys_modules_baseline.txt with current state.
        Use only when intentionally accepting more violations or after a
        cleanup that retires some. The patch.dict baseline is rewritten as
        min(current, entry) per file: it is lowered, never raised, and no
        file is added.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, NamedTuple


TESTS_ROOT = Path(__file__).resolve().parent
BASELINE_FILE = TESTS_ROOT / "lint_sys_modules_baseline.txt"
PATCH_DICT_BASELINE_FILE = TESTS_ROOT / "lint_sys_modules_patch_dict_baseline.txt"

# Finding kinds. The legacy baseline counts only LEGACY; PATCH_DICT has its own.
LEGACY = "legacy"
PATCH_DICT = "patch.dict"

BANNED_METHODS = {"setdefault", "update", "pop"}
# The unit island's conftest repairs a split package attribute after every test
# (#3390), so the delitem rule below is for the rest of tests/.
SPLIT_HEALED_DIR = TESTS_ROOT / "unit"
FIX_HINT = (
    "use monkeypatch.setitem(sys.modules, ...) to stub a module and "
    "module_split_guard.evict(monkeypatch, ...) to evict one, "
    "or move to conftest.py. "
    "For import-time stubs that monkeypatch can't reach (e.g. preloads "
    "of heavy backend deps before any fixture runs), declare a top-level "
    "`_STUBBED_MODULE_NAMES = [...]` list + an autouse `_restore_sys_modules` "
    "fixture in this file (precedent: tests/unit/test_telegram_webhook_backfill.py)"
)


PATCH_DICT_HINT = (
    "patch.dict(sys.modules, ...) clears sys.modules on exit and rebuilds it "
    "from the snapshot it took on entry, so every module first imported inside "
    "the block is evicted and the next import makes a second copy (#211, "
    "#4396, #4635). Use monkeypatch.setitem(sys.modules, name, stub), undone "
    "per key at teardown; module_split_guard.evict(monkeypatch, name) to remove "
    "a module; and for a stub that must live only inside a block, "
    "`with pytest.MonkeyPatch.context() as mp: mp.setitem(sys.modules, name, stub)`"
)


class Finding(NamedTuple):
    path: Path
    lineno: int
    col: int
    message: str
    hard: bool = False  # never baselined, never exempted — fails on sight
    kind: str = LEGACY  # which baseline counts it (hard findings: none)


def _is_allowlisted_file(path: Path) -> bool:
    """Allow any conftest.py under tests/."""
    return path.name == "conftest.py" and path.is_relative_to(TESTS_ROOT)


def _is_sys_modules_subscript(node: ast.expr) -> bool:
    """Match `sys.modules[...]`."""
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "modules"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "sys"
    )


def _is_sys_modules_attr_call(node: ast.expr, methods: Iterable[str]) -> bool:
    """Match `sys.modules.<method>(...)` for a method in `methods`."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr in set(methods)
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "modules"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "sys"
    )


def _has_stubbed_module_names_helper(tree: ast.Module) -> bool:
    """Detect the named snapshot/restore helper exception.

    Matches a module that defines BOTH:
      - a top-level name `_STUBBED_MODULE_NAMES` (assigned)
      - a function/fixture named `_restore_sys_modules`
    This is the precedent set by tests/unit/test_telegram_webhook_backfill.py
    and is a self-contained snapshot/restore pattern the lint should permit.
    """
    has_names = False
    has_fixture = False
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_STUBBED_MODULE_NAMES":
                    has_names = True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "_restore_sys_modules":
                has_fixture = True
    return has_names and has_fixture


EVICTION_HINT = (
    "an UNGUARDED module-level eviction loop over sys.modules re-registers a "
    "package under a fresh module object; an earlier-collected file's dotted-"
    "string monkeypatch then lands on the wrong copy and the REAL code runs "
    "(for agent_server: the cgroup orphan sweep, which SIGKILLs the CI runner "
    "and a developer's desktop session — trinity-enterprise#620 / #728). Nest "
    "the loop under the `_existing`/`__path__` guard "
    "(tests/unit/test_git_status_dual_ahead_behind.py) or drop it — "
    "tests/unit/conftest.py already installs the real package path-guarded."
)


EVICT_HINT = (
    "monkeypatch.delitem(sys.modules, ...) puts back only the sys.modules entry; "
    "the re-import that usually follows also rebinds the parent package "
    "attribute, and nothing restores that, so the rest of the session runs two "
    "copies of the module (#3390, #3272). Use "
    "module_split_guard.evict(monkeypatch, name), which restores both halves"
)


def _is_sys_modules_delitem(node: ast.AST) -> bool:
    """`<anything>.delitem(sys.modules, ...)`: monkeypatch's eviction, any receiver."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "delitem"
        and bool(node.args)
        and _is_sys_modules_expr(node.args[0])
    )


def _may_evict_a_submodule(call: ast.Call) -> bool:
    """A literal top-level name has no parent attribute to leave behind; a
    dotted literal does, and a computed key (a loop variable, an f-string) may."""
    key = call.args[1] if len(call.args) > 1 else next(
        (kw.value for kw in call.keywords if kw.arg == "name"), None
    )
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return "." in key.value
    return True


def _contains_sys_modules_pop(node: ast.AST) -> bool:
    return any(
        _is_sys_modules_attr_call(sub, {"pop"}) or (
            isinstance(sub, ast.Delete)
            and any(_is_sys_modules_subscript(t) for t in sub.targets)
        )
        for sub in ast.walk(node)
    )


def unguarded_evictions(tree: ast.Module) -> list[ast.For]:
    """Top-level `for` loops (direct children of the module — NOT nested under
    an `if`, a function or a `try`) whose body pops from `sys.modules`. These
    are hard failures regardless of the snapshot/restore helper pair, which
    only proves the file cleans up after ITSELF — the damage here is done to
    a file collected earlier, at collection time, before any fixture runs."""
    return [
        node for node in tree.body
        if isinstance(node, ast.For)
        and _iterates_sys_modules(node.iter)
        and _contains_sys_modules_pop(node)
    ]


def _iterates_sys_modules(it: ast.expr) -> bool:
    """`sys.modules`, `list(sys.modules)`, `sys.modules.keys()`, `list(sys.modules.keys())`
    — a SCAN of the registry (prefix-filtered eviction of a whole package),
    as opposed to a loop over a fixed name list, which is the ordinary
    snapshot/restore shape the helper pair already covers."""
    if _is_sys_modules_expr(it):
        return True
    if isinstance(it, ast.Call):
        f = it.func
        if isinstance(f, ast.Name) and f.id in {"list", "tuple", "set", "sorted"} and it.args:
            return _iterates_sys_modules(it.args[0])
        if isinstance(f, ast.Attribute) and f.attr in {"keys", "items"} and _is_sys_modules_expr(f.value):
            return True
    return False


def _is_sys_modules_expr(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _sys_modules_aliases(tree: ast.Module) -> tuple[set[str], set[str], set[str]]:
    """The file's own names for the `sys` module, for `sys.modules` and for
    `unittest.mock.patch`, at any scope (module-level and function-local)."""
    sys_names, modules_names, patch_names = {"sys"}, set(), {"patch"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys":
                    sys_names.add(alias.asname or "sys")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                if node.module == "sys" and alias.name == "modules":
                    modules_names.add(alias.asname or "modules")
                elif node.module in {"unittest.mock", "mock"} and alias.name == "patch":
                    patch_names.add(alias.asname or "patch")
    # `m = sys.modules` (and `n = m`): a plain rebinding anywhere in the file.
    for _ in range(2):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and _is_modules_ref(node.value, sys_names, modules_names):
                modules_names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return sys_names, modules_names, patch_names


def _is_modules_ref(node: ast.expr, sys_names: set[str], modules_names: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id in sys_names
    return isinstance(node, ast.Name) and node.id in modules_names


def _is_patch_ref(node: ast.expr, patch_names: set[str]) -> bool:
    """`patch`, an alias of it, or `<anything>.patch` (`mock.patch`, `um.patch`,
    `unittest.mock.patch`); any name ending in `patch` counts too."""
    if isinstance(node, ast.Name):
        return node.id in patch_names or node.id.endswith("patch")
    return isinstance(node, ast.Attribute) and node.attr.endswith("patch")


def patch_dict_calls(tree: ast.Module) -> list[ast.Call]:
    """Every `patch.dict(<sys.modules>, ...)` call, whatever wraps it."""
    sys_names, modules_names, patch_names = _sys_modules_aliases(tree)
    calls = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "dict" and _is_patch_ref(node.func.value, patch_names)):
            continue
        target = node.args[0] if node.args else next(
            (kw.value for kw in node.keywords if kw.arg == "in_dict"), None)
        if target is None:
            continue
        if (isinstance(target, ast.Constant) and target.value == "sys.modules") or _is_modules_ref(
                target, sys_names, modules_names):
            calls.append(node)
    return calls


def _check_file(path: Path) -> list[Finding]:
    try:
        source = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []

    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return []

    # Before the conftest allowlist and the helper exemption: neither undoes the
    # clear-and-rebuild on exit.
    patch_dict = [
        Finding(path=path, lineno=call.lineno, col=call.col_offset,
                message=f"patch.dict of sys.modules: {PATCH_DICT_HINT}", kind=PATCH_DICT)
        for call in patch_dict_calls(tree)
    ]
    if _is_allowlisted_file(path):
        return patch_dict

    findings: list[Finding] = list(patch_dict)
    for loop in unguarded_evictions(tree):
        findings.append(
            Finding(
                path=path,
                lineno=loop.lineno,
                col=loop.col_offset,
                message=f"unguarded module-level sys.modules eviction loop: {EVICTION_HINT}",
                hard=True,
                kind="",
            )
        )

    # Before the helper exemption: the snapshot/restore pair restores sys.modules
    # entries, not the package attributes this rule is about.
    if not path.is_relative_to(SPLIT_HEALED_DIR):
        for node in ast.walk(tree):
            if _is_sys_modules_delitem(node) and _may_evict_a_submodule(node):
                findings.append(
                    Finding(
                        path=path,
                        lineno=node.lineno,
                        col=node.col_offset,
                        message=f"monkeypatch.delitem of a submodule: {EVICT_HINT}",
                    )
                )

    helper_exception = _has_stubbed_module_names_helper(tree)
    if helper_exception:
        return findings

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if _is_sys_modules_subscript(target):
                    findings.append(
                        Finding(
                            path=path,
                            lineno=node.lineno,
                            col=node.col_offset,
                            message=(
                                f"bare assignment to sys.modules[...]: {FIX_HINT}"
                            ),
                        )
                    )
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if _is_sys_modules_subscript(target):
                    findings.append(
                        Finding(
                            path=path,
                            lineno=node.lineno,
                            col=node.col_offset,
                            message=(
                                f"bare `del sys.modules[...]`: {FIX_HINT}"
                            ),
                        )
                    )
        if _is_sys_modules_attr_call(node, BANNED_METHODS):
            findings.append(
                Finding(
                    path=path,
                    lineno=node.lineno,
                    col=node.col_offset,
                    message=(
                        f"bare `sys.modules.{node.func.attr}(...)`: {FIX_HINT}"
                    ),
                )
            )

    return findings


def iter_test_files(root: Path) -> Iterable[Path]:
    # Skip directories that contain third-party / generated code so the
    # baseline doesn't drift on dep upgrades or machine-local venvs.
    EXCLUDED_DIR_PARTS = {".venv", "venv", "__pycache__", ".pytest_cache", "node_modules"}
    for path in sorted(root.rglob("*.py")):
        # _split_guard_sample.py leaves a module in sys.modules on purpose: it is
        # the polluter test_3390_module_split_guard.py runs in a subprocess.
        if path.name in {"lint_sys_modules.py", "test_lint_sys_modules.py", "_split_guard_sample.py"}:
            continue
        if EXCLUDED_DIR_PARTS.intersection(path.parts):
            continue
        yield path


def collect_findings(root: Path = TESTS_ROOT) -> list[Finding]:
    findings: list[Finding] = []
    for path in iter_test_files(root):
        findings.extend(_check_file(path))
    return findings


def legacy_findings(findings: list[Finding]) -> list[Finding]:
    """What the legacy baseline counts: every non-hard finding of the old kinds."""
    return [f for f in findings if not f.hard and f.kind == LEGACY]


def patch_dict_findings(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.kind == PATCH_DICT]


def findings_per_file(findings: list[Finding]) -> Counter:
    """Count violations per relative path."""
    counter: Counter = Counter()
    for f in findings:
        rel = f.path.relative_to(TESTS_ROOT.parent).as_posix()
        counter[rel] += 1
    return counter


def load_baseline(baseline_path: Path = BASELINE_FILE) -> Counter:
    """Baseline format: lines of `<count> <relative_path>`.
    Lines starting with `#` are comments. Blank lines ignored."""
    counter: Counter = Counter()
    if not baseline_path.exists():
        return counter
    for line in baseline_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            count_str, rel = line.split(maxsplit=1)
            counter[rel] = int(count_str)
        except ValueError:
            continue
    return counter


def write_baseline(counter: Counter, baseline_path: Path = BASELINE_FILE) -> None:
    lines = [
        "# Auto-generated baseline for tests/lint_sys_modules.py (Issue #762).",
        "# Format: <count> <path-relative-to-repo-root>",
        "# Regenerate with: python tests/lint_sys_modules.py --regenerate-baseline",
        "# Goal: reduce these counts over time; never grow them.",
        "",
    ]
    for rel in sorted(counter):
        lines.append(f"{counter[rel]} {rel}")
    baseline_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def diff_against_baseline(
    current: Counter, baseline: Counter
) -> tuple[list[str], list[str]]:
    """Return (new_or_grew, retired_or_shrank) summaries."""
    new_or_grew: list[str] = []
    retired_or_shrank: list[str] = []
    for path in sorted(set(current) | set(baseline)):
        cur = current.get(path, 0)
        base = baseline.get(path, 0)
        if cur > base:
            new_or_grew.append(
                f"  {path}: {base} → {cur} (+{cur - base})"
            )
        elif cur < base:
            retired_or_shrank.append(
                f"  {path}: {base} → {cur} (-{base - cur})"
            )
    return new_or_grew, retired_or_shrank


def lowered_patch_dict_baseline(current: Counter, baseline: Counter) -> Counter:
    """min(current, entry) per file already in the baseline: lowered, never
    raised, and no file added."""
    return Counter({p: min(current.get(p, 0), n) for p, n in baseline.items() if min(current.get(p, 0), n) > 0})


def write_patch_dict_baseline(counter: Counter, baseline_path: Path) -> None:
    lines = [
        "# Baseline for patch.dict(sys.modules, ...) in tests/lint_sys_modules.py (#4971).",
        "# Format: <count> <path-relative-to-repo-root>",
        "# It only shrinks: a count above or below its entry fails the lint.",
        "# Lower entries with: python tests/lint_sys_modules.py --regenerate-baseline",
        "",
    ]
    lines.extend(f"{counter[rel]} {rel}" for rel in sorted(counter))
    baseline_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _baseline_at(base_ref: str, baseline_path: Path) -> tuple[Counter | None, str]:
    """The patch.dict baseline as committed at `base_ref`, or None and why not."""
    repo = TESTS_ROOT.parent
    rel = baseline_path.relative_to(repo).as_posix()
    try:
        proc = subprocess.run(["git", "-C", str(repo), "show", f"{base_ref}:{rel}"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git could not run ({exc})"
    if proc.returncode != 0:
        return None, f"{rel} could not be read at {base_ref} ({proc.stderr.strip() or 'git show failed'})"
    counter: Counter = Counter()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            try:
                count_str, path = line.split(maxsplit=1)
                counter[path] = int(count_str)
            except ValueError:
                continue
    return counter, ""


def _renames_since(base_ref: str) -> tuple[dict[str, str] | None, str]:
    """Paths renamed or moved from `base_ref` to HEAD, old -> new, as `git diff -M` pairs them,
    or None and why not. Two trees, not `<rev>...HEAD`: the allowance is the baseline at
    `base_ref` itself, and a shallow CI checkout has no merge base."""
    repo = TESTS_ROOT.parent
    try:
        proc = subprocess.run(["git", "-C", str(repo), "diff", "-M", "--name-status", "-z", base_ref, "HEAD"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git could not run ({exc})"
    if proc.returncode != 0:
        return None, proc.stderr.strip() or "git diff failed"
    fields = proc.stdout.split("\0")
    renames: dict[str, str] = {}
    i = 0
    while i < len(fields) and fields[i]:
        status = fields[i]
        width = 3 if status[0] in "RC" else 2
        if status[0] == "R" and i + 2 < len(fields):
            renames[fields[i + 1]] = fields[i + 2]
        i += width
    return renames, ""


def carried_over_renames(at_base: Counter[str], renames: dict[str, str]) -> Counter[str]:
    """The base allowance with each renamed path's entry moved to its new path."""
    carried: Counter[str] = Counter()
    for path, n in at_base.items():
        carried[renames.get(path, path)] += n
    return carried


def check_patch_dict(findings: list[Finding], base_ref: str | None) -> bool:
    """The patch.dict ratchet: equal to its baseline, which is never above the
    one at `base_ref`. Prints what it finds; answers whether it passed."""
    current = findings_per_file(patch_dict_findings(findings))
    baseline = load_baseline(PATCH_DICT_BASELINE_FILE)
    grew, stale = diff_against_baseline(current, baseline)
    ok = True
    if grew:
        for f in patch_dict_findings(findings):
            rel = f.path.relative_to(TESTS_ROOT.parent).as_posix()
            if current[rel] > baseline.get(rel, 0):
                print(f"{rel}:{f.lineno}:{f.col}: {f.message}")
        print("\nNew or grown patch.dict(sys.modules, ...) uses vs their baseline:")
        print("\n".join(grew))
        print(f"\nFAIL: {PATCH_DICT_HINT}.")
        ok = False
    if stale:
        print("\npatch.dict(sys.modules, ...) baseline entries above the tree:")
        print("\n".join(stale))
        print(
            f"\nFAIL: lower the entry in {PATCH_DICT_BASELINE_FILE.name}: this baseline only shrinks, "
            "so a paydown is recorded in the change that makes it "
            "(`python tests/lint_sys_modules.py --regenerate-baseline`)."
        )
        ok = False
    if base_ref is not None:
        at_base, why = _baseline_at(base_ref, PATCH_DICT_BASELINE_FILE)
        if at_base is None:
            print(f"NOTICE: the patch.dict baseline comparison with {base_ref} was skipped: {why}.")
        else:
            renames, why = _renames_since(base_ref)
            if renames is None:
                print(f"NOTICE: reading renames since {base_ref} was skipped: {why}; "
                      "a renamed file's entry counts as a new path.")
            else:
                for old, new in sorted(renames.items()):
                    if old in at_base:
                        print(f"NOTICE: renamed since {base_ref}, its entry carried over: {old} -> {new}")
                at_base = carried_over_renames(at_base, renames)
            raised, _ = diff_against_baseline(baseline, at_base)
            if raised:
                print(f"\npatch.dict(sys.modules, ...) baseline raised against {base_ref}:")
                print("\n".join(raised))
                print("\nFAIL: this baseline only shrinks; remove the new uses instead of raising their entries. "
                      "A file renamed with more than half of it changed is a new path to git, so it gets no "
                      "allowance from its old entry.")
                ok = False
    if ok:
        print(f"OK: {sum(current.values())} patch.dict(sys.modules, ...) use(s) in {len(current)} file(s), "
              "equal to their baseline.")
    return ok


def main(argv: list[str]) -> int:
    base_ref = None
    if "--base-ref" in argv:
        i = argv.index("--base-ref")
        if i + 1 >= len(argv) or not argv[i + 1]:
            print("--base-ref needs a revision")
            return 2
        base_ref = argv[i + 1]

    if "--regenerate-baseline" in argv:
        findings = collect_findings()
        counter = findings_per_file(legacy_findings(findings))
        write_baseline(counter, BASELINE_FILE)
        print(
            f"Wrote baseline with {sum(counter.values())} violation(s) "
            f"across {len(counter)} file(s) → {BASELINE_FILE.name}"
        )
        current = findings_per_file(patch_dict_findings(findings))
        lowered = lowered_patch_dict_baseline(current, load_baseline(PATCH_DICT_BASELINE_FILE))
        write_patch_dict_baseline(lowered, PATCH_DICT_BASELINE_FILE)
        print(
            f"Wrote {PATCH_DICT_BASELINE_FILE.name} with {sum(lowered.values())} use(s) "
            f"across {len(lowered)} file(s) (lowered only; never raised)"
        )
        return 0

    findings = collect_findings()
    hard = [f for f in findings if f.hard]
    if hard:
        for f in hard:
            rel = f.path.relative_to(TESTS_ROOT.parent).as_posix()
            print(f"{rel}:{f.lineno}:{f.col}: {f.message}")
        print(
            f"\nFAIL: {len(hard)} unguarded module-level sys.modules eviction(s). "
            "This class is never baselined — it killed the CI runner and a "
            "developer desktop session (trinity-enterprise#620)."
        )
        return 1
    patch_dict_ok = check_patch_dict(findings, base_ref)
    findings = legacy_findings(findings)
    current = findings_per_file(findings)
    baseline = load_baseline(BASELINE_FILE)

    new_or_grew, retired_or_shrank = diff_against_baseline(current, baseline)

    if retired_or_shrank:
        print("Violations retired or reduced (👍 below baseline — consider regenerating):")
        for line in retired_or_shrank:
            print(line)
        print()

    if not new_or_grew:
        total = sum(current.values())
        baseline_total = sum(baseline.values())
        print(
            f"OK: {total} violation(s) in {len(current)} file(s); "
            f"baseline allows {baseline_total} — no new violations."
        )
        return 0 if patch_dict_ok else 1

    # Print only the offending entries with line numbers.
    new_files = {entry.split(":")[0].strip() for entry in new_or_grew}
    for f in findings:
        rel = f.path.relative_to(TESTS_ROOT.parent).as_posix()
        # Print every finding for files that grew. Reviewers need to see
        # which specific lines pushed the count over the baseline.
        if any(rel in s for s in new_or_grew):
            print(f"{rel}:{f.lineno}:{f.col}: {f.message}")

    print()
    print("New or grown violations vs baseline:")
    for line in new_or_grew:
        print(line)
    print(
        f"\nFAIL: {len(new_or_grew)} file(s) exceed baseline. "
        f"Fix the new occurrences (use monkeypatch.setitem / module_split_guard.evict) "
        f"or, if you intentionally accept more, run "
        f"`python tests/lint_sys_modules.py --regenerate-baseline`."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
