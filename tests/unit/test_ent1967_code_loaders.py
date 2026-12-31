"""Build and test files take the owner tier to change (trinity-enterprise#1967).

`file_path_policy.CODE_LOADERS` maps each build, test and package launcher to
the file names it loads from the folder it starts in. Every name in the map,
at the top of the home and at any depth, is RUNS_CODE: below the owner (a
share holder, an agent or another caller) it may not be written, deleted, made a
folder of, or be the destination of a rename. The owner may.

Run over all three vendored copies of the policy (backend, agent server,
hook), so a copy that drifts fails here as well as in the parity test.

`LAUNCHERS` classification: every launcher the command allow-list knows is
either a key of `CODE_LOADERS` or listed in `NO_TREE_CODE` with a reason, so
a launcher added there without a decision fails this file.
"""
from __future__ import annotations

import fnmatch
import importlib.util
from pathlib import Path

import pytest

from services import command_allow_list

_ROOT = Path(__file__).resolve().parents[2]
_COPIES = {
    "backend": _ROOT / "src/backend/services/file_path_policy.py",
    "agent_server": _ROOT / "docker/base-image/agent_server/file_path_policy.py",
    "hooks": _ROOT / "docker/base-image/hooks/file_path_policy.py",
}
HOME = "/home/developer"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(f"_fpp_1967_{name}", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


POLICIES = {name: _load(name, path) for name, path in _COPIES.items()}
_BACKEND = POLICIES["backend"]


def _concrete(pattern: str) -> str:
    """A file name the pattern matches."""
    return pattern.replace("*", "x1")


_CASES = sorted({(launcher, _concrete(n)) for launcher, names in _BACKEND.CODE_LOADERS.items()
                 for n in names})
_PLACES = ("", "project/", "a/b/tests/", "uploads/")


@pytest.fixture(params=sorted(POLICIES), ids=sorted(POLICIES))
def policy(request):
    return POLICIES[request.param]


@pytest.mark.parametrize("launcher,name", _CASES, ids=[f"{l}:{n}" for l, n in _CASES])
@pytest.mark.parametrize("place", _PLACES, ids=["top", "nested", "deep", "uploads"])
def test_mapped_name_is_owner_tier_to_write_and_delete(policy, launcher, name, place):
    path = f"{HOME}/{place}{name}"
    assert policy.RUNS_CODE in policy.classes(path)
    for verb in (policy.WRITE, policy.DELETE):
        share = policy.decide(policy.SHARE, verb, path)
        key = policy.decide(policy.KEY, verb, path)
        assert (share.allowed, share.code) == (False, policy.OWNER_TIER), (launcher, verb, path)
        assert (key.allowed, key.code) == (False, policy.PROTECTED), (launcher, verb, path)
        assert policy.decide(policy.OWNER, verb, path).allowed, (launcher, verb, path)


@pytest.mark.parametrize("name", ["conftest.py", "Makefile", "setup.py", "test_x1.py"])
def test_a_folder_under_a_held_name_is_refused(policy, name):
    # The Files API creates a folder with a WRITE on its path.
    for tier in (policy.SHARE, policy.KEY):
        assert not policy.restricted_verbs(tier, f"{HOME}/w/{name}", is_dir=True) == [], name
        assert not policy.decide(tier, policy.WRITE, f"{HOME}/w/{name}").allowed


def test_rename_destination_is_a_write_on_a_held_name(policy):
    # A rename is a DELETE of the source and a WRITE of the destination.
    src, dst = f"{HOME}/notes/build.txt", f"{HOME}/notes/Makefile"
    assert policy.decide(policy.SHARE, policy.DELETE, src).allowed
    assert not policy.decide(policy.SHARE, policy.WRITE, dst).allowed
    assert not policy.decide(policy.KEY, policy.WRITE, dst).allowed


@pytest.mark.parametrize("name", ["notes.md", "data.json", "report.csv", "helper.py",
                                  "Makefile.upload", "conftest.py.upload", "makefile.txt",
                                  "contest.py", "attest_x.py"])
def test_other_names_stay_writable_below_the_owner(policy, name):
    for place in ("", "project/"):
        assert policy.decide(policy.SHARE, policy.WRITE, f"{HOME}/{place}{name}").allowed, name


def test_suffix_entry_is_empty_until_decided(policy):
    assert policy.CODE_SUFFIXES == ()
    assert not policy.is_code_loader("module.py")


def test_globs_and_names_are_the_map():
    names = {n for v in _BACKEND.CODE_LOADERS.values() for n in v}
    assert (set(_BACKEND.CODE_LOADER_NAMES) | set(_BACKEND.CODE_LOADER_GLOBS)
            | set(_BACKEND.CODE_LOADER_PATHS)) == names
    for g in _BACKEND.CODE_LOADER_GLOBS:
        assert fnmatch.fnmatchcase(_concrete(g), g)


def test_every_launcher_is_mapped_or_has_a_reason():
    mapped = set(_BACKEND.CODE_LOADERS)
    reasons = _BACKEND.NO_TREE_CODE
    assert not mapped & set(reasons), "a launcher is both mapped and listed as loading nothing"
    unclassified = [n for n in command_allow_list.LAUNCHERS if n not in mapped and n not in reasons]
    assert unclassified == [], (
        f"LAUNCHERS names with no decision: {unclassified}. Map each to the file names it loads "
        "in file_path_policy.CODE_LOADERS, or list it in NO_TREE_CODE with its reason.")
    assert all(isinstance(r, str) and r.strip() for r in reasons.values())


def test_classification_fails_for_a_new_unclassified_launcher(monkeypatch):
    monkeypatch.setattr(command_allow_list, "LAUNCHERS", command_allow_list.LAUNCHERS + ("newtool",))
    with pytest.raises(AssertionError, match="newtool"):
        test_every_launcher_is_mapped_or_has_a_reason()


# ---- folders the mapped tools load code from, and the names added after review -----------------

_HELD_FOLDERS = ("node_modules", ".venv", "venv", "site-packages", ".cargo", ".husky", "buildSrc",
                 "rakelib", ".mvn", "gradle/wrapper", "__tests__")


@pytest.mark.parametrize("folder", _HELD_FOLDERS)
@pytest.mark.parametrize("inside", ["x.js", "lib/python3.13/site-packages/x1.pth", "bin/tool"])
@pytest.mark.parametrize("place", ["", "proj/", "a/b/"])
def test_a_file_in_a_held_folder_is_owner_tier(policy, folder, inside, place):
    path = f"{HOME}/{place}{folder}/{inside}"
    for verb in (policy.WRITE, policy.DELETE):
        assert not policy.decide(policy.SHARE, verb, path).allowed, path
        assert not policy.decide(policy.KEY, verb, path).allowed, path
        assert policy.decide(policy.OWNER, verb, path).allowed, path


@pytest.mark.parametrize("folder", _HELD_FOLDERS)
def test_a_held_folder_is_not_made_below_the_owner(policy, folder):
    assert not policy.decide(policy.SHARE, policy.WRITE, f"{HOME}/proj/{folder}").allowed


@pytest.mark.parametrize("name", [
    "__init__.py", "pytest.toml", ".pytest.toml", "compose.override.yaml", "compose.override.yml",
    "docker-compose.override.yml", "docker-compose.override.yaml", "jest.config.js",
    "vitest.config.ts", "vite.config.mjs", "eslint.config.js", ".eslintrc.js", ".eslintrc.cjs",
    "babel.config.js", ".babelrc.js", "webpack.config.js", "next.config.mjs", "app.test.js",
    "Button.spec.tsx", "taskfile.yml", "Taskfile.dist.yml", "Taskfile.dist.yaml",
    "mise.local.toml", ".mise.local.toml", ".mise/config.toml", ".config/mise.toml",
    "Rakefile.rb", "deploy.rake", "CMakePresets.json", "CMakeUserPresets.json", "gradlew",
    "init.gradle", "gradle-wrapper.properties", "mvnw", ".mvn/extensions.xml"])
def test_the_names_added_after_review_are_held(policy, name):
    for place in ("", "proj/"):
        assert not policy.decide(policy.SHARE, policy.WRITE, f"{HOME}/{place}{name}").allowed, name


@pytest.mark.parametrize("rel", ["proj/conftest.py/x", "proj/Makefile/inner.txt",
                                 "proj/node_modules/x/index.js"])
def test_a_write_that_makes_a_held_parent_folder_is_refused(policy, rel):
    assert not policy.decide(policy.SHARE, policy.WRITE, f"{HOME}/{rel}").allowed


@pytest.mark.parametrize("name", ["notes.md", "contest.py", "testing.md", "venvs.txt", "modules.txt",
                                  "app.test.js.upload", "node_modules.upload", "jest.config.js.upload"])
def test_ordinary_and_inert_names_stay_writable(policy, name):
    assert policy.decide(policy.SHARE, policy.WRITE, f"{HOME}/proj/{name}").allowed, name


_TOOL_CONFIGS = [
    ".mocharc.js", ".mocharc.yml", ".mocharc.json", ".babelrc", ".babelrc.json", ".babelrc.mjs",
    "playwright.config.ts", "playwright-ct.config.ts", "karma.conf.js", "rollup.config.mjs",
    "postcss.config.js", ".postcssrc", ".postcssrc.json", "tailwind.config.ts", ".prettierrc",
    ".prettierrc.cjs", "prettier.config.js", ".lintstagedrc", ".lintstagedrc.mjs",
    "lint-staged.config.js", "ava.config.js", "cypress.config.ts", "cypress.json",
    "vitest.workspace.ts", "Pipfile", "Pipfile.lock", "hatch.toml", "go.work",
    "requirements/base.txt", "requirements/dev.txt", "sitecustomize.py", "usercustomize.py",
    "pytest.py", "pip.py", "tox.py", "nox.py", "build.py", "setuptools/__init__.py",
    "pytest/__init__.py", "pip/__main__.py", "setuptools", "pytest", "pip",
]


@pytest.mark.parametrize("name", _TOOL_CONFIGS)
def test_tool_configs_and_shadowing_modules_are_held(policy, name):
    """Configuration files the node and python tools read from the folder they
    start in, and modules `python -m <tool>` imports from that folder first."""
    for place in ("", "proj/", "a/b/"):
        path = f"{HOME}/{place}{name}"
        assert not policy.decide(policy.SHARE, policy.WRITE, path).allowed, path
        assert not policy.decide(policy.KEY, policy.WRITE, path).allowed, path
        assert policy.decide(policy.OWNER, policy.WRITE, path).allowed, path


_PASS_NAMES = [
    ".config/pip/pip.conf", ".pip/pip.conf", "uv.toml", ".config/uv/uv.toml", ".python-version",
    ".python-versions", "poetry.toml", ".config/pypoetry/config.toml", "tox.toml", "toxfile.py",
    ".condarc", "condarc", ".mambarc", "hatch_build.py", ".pnpmfile.mjs", ".yarn/releases/yarn.cjs",
    ".pnp.cjs", ".pnp.loader.mjs", ".corepack.env", ".bunfig.toml", "docker-bake.hcl",
    "docker-bake.json", "docker-bake.override.hcl", ".docker/config.json",
    ".docker/cli-plugins/docker-x1", "gems.rb", "gems.locked", "Gemfile.lock", ".bundle/config",
    "rust-toolchain", "rust-toolchain.toml", "main.go", "vendor/modules.txt", ".config/go/env",
    "CMakeCache.txt", "gradle.properties", ".gradle/init.d/x1.gradle", ".m2/settings.xml",
    ".config/direnv/direnvrc", "mise.dev.toml", ".mise.dev.toml", ".config/mise/config.toml",
    "mise/config.toml", "mise-tasks/build", ".mise-tasks/build", ".pre-commit-config.yml",
    ".gdbearlyinit", ".config/gdb/gdbinit", ".config/tmux/tmux.conf", ".config/lesskey", ".less",
    ".dir-locals-2.el", ".emacs", ".emacs.d/init.el", ".config/emacs/init.el",
    ".cache/node-gyp/22.0.0/include/node/common.gypi",
]


@pytest.mark.parametrize("name", _PASS_NAMES)
def test_files_each_tool_reads_by_its_own_documentation_are_held(policy, name):
    for place in ("", "proj/"):
        path = f"{HOME}/{place}{name}"
        assert not policy.decide(policy.SHARE, policy.WRITE, path).allowed, path
        assert not policy.decide(policy.KEY, policy.WRITE, path).allowed, path
        assert policy.decide(policy.OWNER, policy.WRITE, path).allowed, path
