"""#3633 — every agent container's env comes from the one builder.

`services/agent_service/container_env.py::build_agent_env` is the only place
the container env steps are written. This guard keeps it that way, by API
surface rather than by key name (a key that arrives through a helper is
invisible to a literal-key scan: that is how #3590 passed the #1811 guard):

1. `build_agent_env` is called by exactly the four sites.
2. Every container-creating docker call that passes `environment=` (or names
   the container `agent-…`) sits in a known site, and the value it passes
   traces back, through a fixed chain of parameters, to `build_agent_env`.
3. No site module mutates an env dict (subscript store, `del`, `pop`,
   `update`, `setdefault`, `clear`). The one exception is
   `pull_mode.apply_pull_mode_env`, which the pull contributor calls on a
   scratch copy.

Meta-tests plant each violation in a source string and check the scanner
catches it, and check that every named site still exists.

The runtime counterpart is `test_3633_container_env_parity.py`.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"

#: The four sites: (module path relative to src/backend, enclosing function).
BUILDER_CALLERS = {
    ("services/agent_service/crud.py", "_build_env_vars"),
    ("services/agent_service/lifecycle.py", "recreate_container_with_updated_config"),
    ("services/agent_service/lifecycle.py", "recreate_missing_container"),
    ("services/system_agent_service.py", "_create_system_agent"),
}

#: Functions whose env parameter reaches Docker: name -> (module, positional
#: index of the env argument, keyword name).
CHAIN = {
    "_create_agent_container": ("services/agent_service/crud.py", 2, "env_vars"),
    "_run_agent_container_with_port_retry": ("services/agent_service/crud.py", 2, "env_vars"),
    "_provision_folders_and_run_agent_container": ("services/agent_service/lifecycle.py", None, "env_vars"),
}

#: Where a container-creating docker call may pass `environment=`.
ENV_SITES = {
    ("services/agent_service/crud.py", "_create_agent_container"),
    ("services/agent_service/lifecycle.py", "_provision_folders_and_run_agent_container"),
    ("services/system_agent_service.py", "_create_system_agent"),
}

#: Results of these calls are builder output.
BUILDER_RESULTS = {"build_agent_env", "_build_env_vars"}

#: Modules that may not mutate an env dict.
NO_MUTATION_MODULES = (
    "services/agent_service/crud.py",
    "services/agent_service/lifecycle.py",
    "services/system_agent_service.py",
    "services/agent_service/pull_mode.py",
)
MUTATION_ALLOWED = {
    # The pull contributor's set-or-clear idiom, run on a scratch copy.
    ("services/agent_service/pull_mode.py", "apply_pull_mode_env"),
}
ENV_NAMES = {"env_vars", "env", "environment"}
_MUTATING_METHODS = {"pop", "update", "setdefault", "clear", "popitem", "__setitem__"}


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

def _functions(tree: ast.AST):
    """Yield (function node, enclosing function name chain) for every def."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _enclosing(tree: ast.AST):
    """Map each node to its innermost enclosing function name."""
    owner: dict = {}

    def visit(node, fn):
        for child in ast.iter_child_nodes(node):
            nxt = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            owner[child] = nxt
            visit(child, nxt)

    visit(tree, None)
    return owner


def _call_name(call: ast.Call) -> str:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _is_container_create(call: ast.Call) -> bool:
    f = call.func
    if isinstance(f, ast.Name) and f.id == "containers_run":
        return True
    return (
        isinstance(f, ast.Attribute)
        and f.attr in ("run", "create")
        and isinstance(f.value, ast.Attribute)
        and f.value.attr == "containers"
    )


def _kw(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _names_agent_container(call: ast.Call) -> bool:
    name = _kw(call, "name")
    if isinstance(name, ast.JoinedStr) and name.values:
        first = name.values[0]
        return isinstance(first, ast.Constant) and str(first.value).startswith("agent-")
    return isinstance(name, ast.Constant) and str(name.value).startswith("agent-")


def _assigned_from_builder(fn: ast.AST, var: str) -> bool:
    """`var = build_agent_env(...)` or `var, … = _build_env_vars(...)` in `fn`."""
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if _call_name(node.value) not in BUILDER_RESULTS:
            continue
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id == var:
                return True
            if isinstance(tgt, ast.Tuple) and tgt.elts and isinstance(tgt.elts[0], ast.Name) and tgt.elts[0].id == var:
                return True
    return False


def _params(fn) -> set:
    a = fn.args
    return {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)}


def _traces_to_builder(expr, fn) -> bool:
    if not isinstance(expr, ast.Name):
        return False
    if fn is None:
        return False
    if fn.name in CHAIN and expr.id in _params(fn):
        return True
    return _assigned_from_builder(fn, expr.id)


def scan(rel: str, source: str) -> list:
    """Every guard violation in one module's source."""
    tree = ast.parse(source)
    owner = _enclosing(tree)
    fns = {f.name: f for f in _functions(tree)}
    problems = []

    for node in ast.walk(tree):
        fn_name = owner.get(node)
        fn = fns.get(fn_name) if fn_name else None

        if isinstance(node, ast.Call):
            name = _call_name(node)
            # 1. builder callers
            if name == "build_agent_env" and rel != "services/agent_service/container_env.py":
                if (rel, fn_name) not in BUILDER_CALLERS:
                    problems.append(f"{rel}:{node.lineno} {fn_name} calls build_agent_env")
            # 2a. container creation
            if _is_container_create(node):
                env = _kw(node, "environment")
                if env is not None or _names_agent_container(node):
                    if (rel, fn_name) not in ENV_SITES:
                        problems.append(f"{rel}:{node.lineno} {fn_name} creates an agent container outside the known sites")
                    elif not _traces_to_builder(env, fn):
                        problems.append(f"{rel}:{node.lineno} {fn_name} passes an environment that is not builder output")
            # 2b. chain calls
            if name in CHAIN:
                _mod, idx, kw = CHAIN[name]
                arg = _kw(node, kw)
                if arg is None and idx is not None and len(node.args) > idx:
                    arg = node.args[idx]
                if arg is not None and not _traces_to_builder(arg, fn):
                    problems.append(f"{rel}:{node.lineno} {fn_name} passes {name} an env that is not builder output")
            # 3. mutating method calls
            if (
                rel in NO_MUTATION_MODULES
                and (rel, fn_name) not in MUTATION_ALLOWED
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _MUTATING_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ENV_NAMES
            ):
                problems.append(f"{rel}:{node.lineno} {fn_name} mutates {node.func.value.id} via .{node.func.attr}()")

        # 3. subscript store / del
        if rel in NO_MUTATION_MODULES and (rel, fn_name) not in MUTATION_ALLOWED:
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            elif isinstance(node, ast.Delete):
                targets = node.targets
            for tgt in targets:
                if isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name) and tgt.value.id in ENV_NAMES:
                    problems.append(f"{rel}:{node.lineno} {fn_name} writes {tgt.value.id}[...]")
    return problems


def _backend_sources():
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith(("tests/", "enterprise/")) or "/migrations/" in f"/{rel}":
            continue
        text = path.read_text(encoding="utf-8")
        if "containers" in text or "build_agent_env" in text or rel in NO_MUTATION_MODULES or any(
            name in text for name in CHAIN
        ):
            yield rel, text


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

def test_every_agent_container_env_comes_from_the_builder():
    problems = []
    for rel, text in _backend_sources():
        problems += scan(rel, text)
    assert not problems, (
        "Agent container env must be built by container_env.build_agent_env "
        "(#3633):\n  " + "\n  ".join(problems)
    )


def test_each_site_calls_the_builder():
    found = set()
    for rel, text in _backend_sources():
        tree = ast.parse(text)
        owner = _enclosing(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == "build_agent_env":
                found.add((rel, owner.get(node)))
    assert BUILDER_CALLERS <= found, f"sites no longer calling the builder: {sorted(BUILDER_CALLERS - found)}"


def test_named_sites_exist():
    """A renamed site would silently widen the guard's exemptions."""
    names = {*BUILDER_CALLERS, *ENV_SITES, *MUTATION_ALLOWED,
             *((mod, fn) for fn, (mod, _i, _k) in CHAIN.items())}
    for rel, fn in names:
        tree = ast.parse((_BACKEND / rel).read_text(encoding="utf-8"))
        defs = {f.name for f in _functions(tree)}
        assert fn in defs, f"{rel} no longer defines {fn}"


def test_contributors_are_called_only_by_the_builder():
    src = (_BACKEND / "services/agent_service/container_env.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    contributors = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "Contributor" and len(node.args) == 3:
            derive = node.args[2]
            if isinstance(derive, ast.Name):
                contributors.add(derive.id)
    assert {"_base", "_auth", "_git", "_pull", "_mcp"} <= contributors
    for rel, text in _backend_sources():
        if rel == "services/agent_service/container_env.py":
            continue
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in contributors:
                pytest.fail(f"{rel}:{node.lineno} calls contributor {node.func.attr} directly")


# ---------------------------------------------------------------------------
# Meta-tests: the scanner catches each violation shape
# ---------------------------------------------------------------------------

_LC = "services/agent_service/lifecycle.py"


@pytest.mark.parametrize("snippet", [
    "def recreate_missing_container(n):\n    env_vars = build_agent_env(c)\n    env_vars['X'] = '1'\n",
    "def recreate_missing_container(n):\n    env_vars = build_agent_env(c)\n    env_vars[KEY] = '1'\n",
    "def recreate_missing_container(n):\n    env_vars = build_agent_env(c)\n    env_vars.pop('X', None)\n",
    "def recreate_missing_container(n):\n    env_vars = build_agent_env(c)\n    env_vars.update(other)\n",
    "def recreate_missing_container(n):\n    env_vars = build_agent_env(c)\n    env_vars.setdefault('X', '1')\n",
    "def recreate_missing_container(n):\n    env_vars = build_agent_env(c)\n    del env_vars['X']\n",
    "def f(n):\n    env = {}\n    for k in KEYS:\n        env.pop(k, None)\n",
])
def test_scanner_catches_mutation(snippet):
    assert scan(_LC, snippet)


def test_scanner_catches_a_new_builder_caller():
    assert scan(_LC, "def rogue(n):\n    return build_agent_env(c)\n")


def test_scanner_catches_a_fourth_create_site():
    src = "async def rogue(n):\n    await containers_run('img', name=f'agent-{n}', environment={})\n"
    assert scan("services/agent_service/deploy.py", src)
    src = "def rogue(c):\n    c.containers.create('img', environment={'A': '1'})\n"
    assert scan("services/agent_service/deploy.py", src)


def test_scanner_catches_a_hand_built_env_at_a_known_site():
    src = (
        "async def _provision_folders_and_run_agent_container(n, *, env_vars):\n"
        "    await containers_run('img', name=f'agent-{n}', environment={'A': '1'})\n"
    )
    assert scan(_LC, src)
    src = (
        "async def recreate_missing_container(n):\n"
        "    env_vars = {'A': '1'}\n"
        "    await _provision_folders_and_run_agent_container(n, env_vars=env_vars)\n"
    )
    assert scan(_LC, src)


def test_scanner_accepts_the_real_shapes():
    src = (
        "async def recreate_missing_container(n):\n"
        "    env_vars = build_agent_env(ctx)\n"
        "    if env_vars.get('TRINITY_PULL_MODE'):\n"
        "        pass\n"
        "    await _provision_folders_and_run_agent_container(n, env_vars=env_vars)\n"
        "async def _provision_folders_and_run_agent_container(n, *, env_vars):\n"
        "    await containers_run('alpine', command='chown', remove=True)\n"
        "    await containers_run('img', name=f'agent-{n}', environment=env_vars)\n"
    )
    assert scan(_LC, src) == []
