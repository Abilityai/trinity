"""
Every git call the platform makes in an agent that can run a hook turns hooks
off (abilityai/trinity-enterprise#1770): a guard over every tree where the
platform runs git.

`test_ent1770_platform_git_no_hooks.py` and `test_ent1770_backend_git_no_hooks.py`
run today's calls on real repositories. This file reads the source, so a call
added or changed without `core.hooksPath=/dev/null` fails here before it ships.
It walks three trees:

* The base image's Python (`docker/base-image/**/*.py`: the agent server and
  its hooks). Every git argv carries `GIT_NO_HOOKS`, or goes to `run_registered`,
  which adds it to every git child it spawns. There is no read-only exemption
  here: every call carries the option, and one rule is simpler to keep.
* The base image's shell scripts (`docker/base-image/**/*.sh`). `startup.sh`
  runs its git only while its `git` shell function (which carries the option) is
  defined, and no line spells git in a way that steps around that function.
  Any other script's git call carries the option or is a no-hook form.
* The backend (`src/backend/**/*.py`; the private submodule has its own guards).
  Every git command it builds, as a shell string or an argv, carries the option
  or is a no-hook form, with two exceptions decided by what the code does, not
  by a list of places. (a) A function that runs a command list in the container
  passes `GIT_NO_HOOKS_ENV` to every container exec it makes, except an exec
  whose command is evidently hook-free. (b) A function that only spawns git as
  the backend's own child process works on repositories the backend creates
  under its own directories, never in an agent.

A no-hook form is a git command that touches no ref and no index. Git's
client-side hooks run on commits, merges, checkouts, rewrites, pushes, ref
updates (`reference-transaction`) and index writes (`post-index-change`), so a
no-hook form runs none. `_NO_HOOK_FORMS` lists each form with a sample, and
`test_each_no_hook_form_runs_no_hook` runs every sample in a repository that
has every hook installed. A form that does run a hook fails there, so the
table cannot grow by mistake.

Strings that describe git rather than run it (log lines, errors, comparisons
against git's output, messages) are not read as commands.

Related flow: docs/memory/feature-flows/github-sync.md
"""
from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BASE_IMAGE = _REPO / "docker" / "base-image"
_STARTUP = _BASE_IMAGE / "startup.sh"
_BACKEND = _REPO / "src" / "backend"
# What every platform git call carries.
_OPTIONS = ("core.hooksPath=/dev/null",)
_WRAPPER = 'git() { command git -c core.hooksPath=/dev/null "$@"; }'

# (verb, the argument that must follow it or None for any) -> a sample run by
# `test_each_no_hook_form_runs_no_hook`. `<remote>` is the fixture's remote.
_NO_HOOK_FORMS: dict = {
    ("rev-parse", None): ["rev-parse", "--show-toplevel"],
    ("ls-files", None): ["ls-files", "-ci", "--exclude-standard"],
    ("ls-remote", None): ["ls-remote", "origin"],
    ("check-ignore", None): ["check-ignore", "-v", "--no-index", "x.log"],
    ("cat-file", None): ["cat-file", "-e", "HEAD:README.md"],
    ("show", None): ["show", "HEAD:README.md"],
    ("config", None): ["config", "--unset-all", "remote.origin.pushurl"],
    ("credential", None): ["credential", "fill"],
    ("remote", "get-url"): ["remote", "get-url", "origin"],
    ("remote", "set-url"): ["remote", "set-url", "origin", "<remote>"],
    ("remote", "add"): ["remote", "add", "upstream", "<remote>"],
    ("branch", "--show-current"): ["branch", "--show-current"],
}

# Every client-side hook git runs (githooks(5)).
_HOOKS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
    "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-rebase", "post-checkout", "post-merge", "pre-push", "pre-auto-gc",
    "post-rewrite", "reference-transaction", "post-index-change",
)

# Where a shell command can start.
_LEAD = (r"(?:^|&&|\|\||[;|({!]|\$\(|=[\"']|"
         r"\b(?:if|then|do|else|elif|while|until|exec|xargs(?:\s+-[0r])*)\b)")
_SHELL_GIT = re.compile(_LEAD + r"\s*git(?![\w.-])(?P<rest>[^;&|)\n]*)")
_STRING_ARGV = re.compile(r"""["']git["']\s*,(?P<rest>(?:\s*["'][^"'\n]*["']\s*,?)*)""")
# Spellings that run git without the shell function startup.sh defines.
_AROUND = re.compile(
    _LEAD + r"\s*(?:(?:command|builtin|env|sudo|su|runuser|setpriv|nohup|timeout|nice|"
    r"ionice|stdbuf|chroot|xargs|exec)\b|(?:ba|da|z)?sh\s+-c\b)[^;&|]*?(?<![\w./-])git(?![\w.-])"
    r"|\\git(?![\w.-])|(?<![\w.$}/-])/(?:[\w.-]+/)*git(?![\w.-])")

_CONTAINER_EXEC = {"execute_command_in_container", "container_exec_run", "api_exec_create",
                   "exec_run", "exec_create"}
_HOST_SPAWN = {"create_subprocess_exec", "create_subprocess_shell"}
_HOST_SUBPROCESS = {"run", "Popen", "check_output", "check_call", "call"}
_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
_PROSE_NAMES = {"err", "error", "msg", "message", "reason", "detail", "title", "body", "hint",
                "summary", "description"}


@lru_cache(maxsize=1)
def _git_verbs() -> frozenset:
    out = subprocess.run(["git", "--list-cmds=main"], capture_output=True, text=True,
                         check=True, timeout=30).stdout
    return frozenset(out.split())


@dataclass(frozen=True)
class _Call:
    where: str
    verb: str | None  # None: the verb is only known at run time
    arg: str | None
    hooks_off: bool

    def clean(self) -> bool:
        return self.hooks_off or (self.verb, None) in _NO_HOOK_FORMS \
            or (self.verb, self.arg) in _NO_HOOK_FORMS


def _unquote(token: str) -> str:
    return token.strip("\"'")


def _call(where: str, tokens: list) -> _Call | None:
    """The tokens after `git` as a call; None when they are prose, not git."""
    options: list = []
    i = 0
    while i < len(tokens) and tokens[i].startswith("-"):
        step = 2 if tokens[i] in ("-c", "-C") else 1
        options += tokens[i:i + step]
        i += step
    verb = _unquote(tokens[i]) if i < len(tokens) else ""
    arg = _unquote(tokens[i + 1]) if i + 1 < len(tokens) else None
    given = {_unquote(options[j + 1]) for j in range(len(options) - 1) if options[j] == "-c"}
    hooks_off = set(_OPTIONS) <= given
    if "\x00" in verb or "$" in verb:
        return _Call(where, None, None, hooks_off)
    if verb not in _git_verbs():
        return None
    return _Call(where, verb, arg, hooks_off)


def _strip_comments(text: str) -> str:
    return "\n".join(re.sub(r"(?:^|\s)#.*$", "", line) for line in text.splitlines())


def _calls_in_text(where: str, text: str) -> list:
    """Git calls in shell text, and git argvs written inside a string."""
    found = []
    text = _strip_comments(text)
    for m in _SHELL_GIT.finditer(text):
        call = _call(where, m.group("rest").split())
        if call:
            found.append(call)
    for m in _STRING_ARGV.finditer(text):
        call = _call(where, re.findall(r"""["']([^"'\n]*)["']""", m.group("rest")))
        if call:
            found.append(call)
    return found


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "\x00" for v in node.values)
    return None


def _argv_tokens(elts: list) -> list | None:
    """The tokens after `git` in an argv literal; None when it is not git."""
    first = elts[0] if len(elts) > 1 else None
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)
            and (first.value == "git" or (first.value.startswith("/") and first.value.endswith("/git")))):
        return None
    tokens = []
    for e in elts[1:]:
        if isinstance(e, ast.Constant) and isinstance(e.value, str):
            tokens.append(e.value)
        elif isinstance(e, ast.Starred) and ast.unparse(e.value).endswith("GIT_NO_HOOKS"):
            tokens += [t for o in _OPTIONS for t in ("-c", o)]
        elif isinstance(e, ast.Starred) and ast.unparse(e.value).endswith("GIT_NO_AUTO_MAINTENANCE"):
            tokens += ["-c", "maintenance.auto=false"]
        else:
            tokens.append("\x00")
    return tokens


def _name(func: ast.AST) -> str:
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


class _Module:
    def __init__(self, path: Path, rel: str):
        self.rel = rel
        self.tree = ast.parse(path.read_text(), filename=str(path))
        self.parent: dict = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node

    def function_of(self, node: ast.AST):
        while node in self.parent:
            node = self.parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None

    def calls(self) -> list:
        """(node, call) for every git call written in this module."""
        docstrings = {id(n.body[0].value) for n in ast.walk(self.tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                      and n.body and isinstance(n.body[0], ast.Expr)
                      and isinstance(n.body[0].value, ast.Constant)}
        # Strings that describe git rather than run it: log lines, errors,
        # comparisons against git's output, and messages.
        prose: set = set()
        for n in ast.walk(self.tree):
            parts: list = []
            if isinstance(n, ast.Call) and _name(n.func) in _LOG_METHODS:
                parts = [*n.args, *n.keywords]
            elif isinstance(n, (ast.Raise, ast.Compare)):
                parts = [n]
            elif (isinstance(n, ast.keyword) and n.arg in _PROSE_NAMES) or (
                    isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id in _PROSE_NAMES for t in n.targets)):
                parts = [n.value]
            prose.update(id(d) for part in parts for d in ast.walk(part))
        skip = docstrings | prose
        found = []
        for node in ast.walk(self.tree):
            where = f"{self.rel}:{getattr(node, 'lineno', '?')}"
            if isinstance(node, (ast.List, ast.Tuple)):
                tokens = _argv_tokens(node.elts)
            elif isinstance(node, ast.Call) and _name(node.func) in _HOST_SPAWN:
                tokens = _argv_tokens(node.args)
            else:
                tokens = None
            if tokens is not None:
                call = _call(where, tokens)
                found.append((node, call or _Call(where, None, None, False)))
                continue
            if id(node) in skip or isinstance(self.parent.get(node), ast.JoinedStr):
                continue
            text = _text(node)
            if text is not None:
                found += [(node, c) for c in _calls_in_text(where, text)]
        return found


def _modules(root: Path, pattern: str, prefix: str, skip_top: tuple = ()) -> list:
    return [_Module(p, prefix + p.relative_to(root).as_posix())
            for p in sorted(root.rglob(pattern))
            if p.relative_to(root).parts[0] not in skip_top and "__pycache__" not in p.parts]


# --- the base image's Python ------------------------------------------------

def _goes_to_run_registered(module: _Module, node: ast.AST) -> bool:
    """`node` is `run_registered`'s argv, directly or through a local name
    that is used for nothing else."""
    def is_argv(n: ast.AST) -> bool:
        p = module.parent.get(n)
        return isinstance(p, ast.Call) and _name(p.func) == "run_registered" and p.args and p.args[0] is n

    if is_argv(node):
        return True
    assign = module.parent.get(node)
    if not (isinstance(assign, (ast.Assign, ast.AnnAssign)) and assign.value is node):
        return False
    targets = assign.targets if isinstance(assign, ast.Assign) else [assign.target]
    if len(targets) != 1 or not isinstance(targets[0], ast.Name):
        return False
    scope = module.function_of(node) or module.tree
    uses = [n for n in ast.walk(scope) if isinstance(n, ast.Name) and n.id == targets[0].id
            and isinstance(n.ctx, ast.Load)]
    return bool(uses) and all(is_argv(n) for n in uses)


def _base_image_python_violations() -> list:
    bad = []
    for module in _modules(_BASE_IMAGE, "*.py", "docker/base-image/"):
        for node, call in module.calls():
            if call.hooks_off:
                continue
            if isinstance(node, (ast.List, ast.Tuple)) and _goes_to_run_registered(module, node):
                continue
            bad.append(call.where)
    return bad


def test_every_git_argv_in_the_base_image_turns_hooks_off():
    bad = _base_image_python_violations()
    assert not bad, "\n".join(bad)


def test_run_registered_adds_the_option_to_every_git_child():
    from agent_server.utils.registered_run import GIT_NO_HOOKS

    assert GIT_NO_HOOKS == tuple(t for o in _OPTIONS for t in ("-c", o))
    source = (_BASE_IMAGE / "agent_server" / "utils" / "registered_run.py").read_text()
    assert re.search(r'if argv and argv\[0\] == "git":\s*\n(?:\s*#.*\n)*\s*spawn = \[argv\[0\],[^\]]*\*GIT_NO_HOOKS',
                     source)


# --- the base image's shell scripts -----------------------------------------

def _shell_violations() -> list:
    bad = []
    for path in sorted(_BASE_IMAGE.rglob("*.sh")):
        rel = "docker/base-image/" + path.relative_to(_BASE_IMAGE).as_posix()
        lines = _strip_comments(path.read_text()).splitlines()
        start = end = None
        if path == _STARTUP:
            start = next((i for i, line in enumerate(lines) if line.strip() == _WRAPPER), None)
            end = next((i for i, line in enumerate(lines)
                        if start is not None and i > start and line.strip() == "unset -f git"), None)
            if start is None or end is None:
                bad.append(f"{rel}: the git function or its `unset -f git` is missing")
                continue
        for i, line in enumerate(lines):
            where = f"{rel}:{i + 1}"
            if i != start and _AROUND.search(line):
                bad.append(f"{where}: runs git around the shell function")
            for call in _calls_in_text(where, line):
                inside = start is not None and end is not None and start < i < end
                if not (inside or call.clean()):
                    bad.append(where)
    return bad


def test_every_git_call_in_the_base_image_scripts_turns_hooks_off():
    bad = _shell_violations()
    assert not bad, "\n".join(bad)


# --- the backend --------------------------------------------------------------

def _backend_modules() -> list:
    return _modules(_BACKEND, "*.py", "src/backend/", skip_top=("enterprise",))


def _is_host_spawn(call: ast.Call) -> bool:
    f = call.func
    return _name(f) in _HOST_SPAWN or (
        isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
        and f.value.id == "subprocess" and f.attr in _HOST_SUBPROCESS)


def _backend_violations() -> list:
    modules = _backend_modules()
    calls = {m.rel: m.calls() for m in modules}
    # function name -> its git calls, so an exec of `builder(...)` can be read.
    by_function: dict = {}
    for m in modules:
        for node, call in calls[m.rel]:
            fn = m.function_of(node)
            if fn is not None:
                by_function.setdefault(fn.name, []).append(call)

    def hook_free(m: _Module, command: ast.AST | None) -> bool:
        """The exec's command is evidently hook-free: git written in it, or in
        the function that builds it, all clean."""
        if command is None:
            return False
        if isinstance(command, ast.Call):
            built = by_function.get(_name(command.func), [])
            return bool(built) and all(c.clean() for c in built)
        found = [c for n in ast.walk(command) if (t := _text(n)) is not None
                 for c in _calls_in_text("", t)]
        return bool(found) and all(c.clean() for c in found)

    def covered(m: _Module, fn) -> bool:
        if fn is None:
            return False
        inner = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        execs = [n for n in inner if _name(n.func) in _CONTAINER_EXEC]
        if not execs:
            return any(_is_host_spawn(n) for n in inner)  # (b)
        with_env = [any(k.arg == "environment" and ast.unparse(k.value).endswith("GIT_NO_HOOKS_ENV")
                        for k in n.keywords) for n in execs]
        if not any(with_env):
            return False
        for n, has_env in zip(execs, with_env):
            command = next((k.value for k in n.keywords if k.arg == "command"),
                           n.args[1] if len(n.args) > 1 else None)
            if not (has_env or hook_free(m, command)):
                return False
        return True  # (a)

    bad = []
    for m in modules:
        for node, call in calls[m.rel]:
            if not call.clean() and not covered(m, m.function_of(node)):
                bad.append(call.where)
    return bad


def test_every_git_command_the_backend_builds_turns_hooks_off():
    bad = _backend_violations()
    assert not bad, "\n".join(bad)


# --- the no-hook forms --------------------------------------------------------

@pytest.mark.parametrize("form", list(_NO_HOOK_FORMS), ids=lambda f: " ".join(x for x in f if x))
def test_each_no_hook_form_runs_no_hook(form, tmp_path):
    remote, home, markers = tmp_path / "remote.git", tmp_path / "home", tmp_path / "markers"
    markers.mkdir()
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def git(*args, cwd, check=True, stdin=None):
        return subprocess.run(["git", *args], cwd=str(cwd), env=env, input=stdin, capture_output=True,
                              text=True, timeout=30, check=check)

    git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    git("init", "-q", "-b", "main", str(home), cwd=tmp_path)
    (home / "README.md").write_text("x\n")
    (home / "x.log").write_text("y\n")
    (home / ".gitignore").write_text("*.log\n")
    git("add", "-f", ".", cwd=home)
    git("commit", "-q", "-m", "initial", cwd=home)
    git("remote", "add", "origin", str(remote), cwd=home)
    git("push", "-q", "origin", "main", cwd=home)
    hooks = home / ".hooks"
    hooks.mkdir()
    for name in _HOOKS:
        (hooks / name).write_text(f'#!/bin/sh\necho ran >> "{markers}/{name}"\nexit 0\n')
        (hooks / name).chmod(0o755)
    git("config", "core.hooksPath", ".hooks", cwd=home)
    # Live: an index write runs a hook in this repository.
    (home / "README.md").write_text("changed\n")
    git("add", "README.md", cwd=home)
    assert sorted(p.name for p in markers.iterdir()) == ["post-index-change"]
    (markers / "post-index-change").unlink()

    sample = [str(remote) if a == "<remote>" else a for a in _NO_HOOK_FORMS[form]]
    git(*sample, cwd=home, check=False, stdin="protocol=https\nhost=example.invalid\n\n")

    assert sorted(p.name for p in markers.iterdir()) == []
