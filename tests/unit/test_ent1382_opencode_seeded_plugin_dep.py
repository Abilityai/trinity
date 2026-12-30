"""The guard plugin's dependency is seeded at the binary's version (trinity-enterprise#1382).

Target: `docker/base-image/opencode-providers/package.json` and its lockfile.
OpenCode 1.18.32 installs `@opencode-ai/plugin` into the config directory of
any turn that declares a plugin, at its own version, unless it is already
there (measured, the plan's X1). Every OpenCode turn now declares the guard,
so a seeded tree without it, or with another version, makes every turn reach
the npm registry. Both files must name it at exactly the Dockerfile's
`OPENCODE_VERSION`, because the image installs with `npm ci`.
Related flow: docs/memory/feature-flows/opencode-runtime.md
"""

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BASE = Path(__file__).resolve().parents[2] / "docker" / "base-image"
PROVIDERS = BASE / "opencode-providers"


def _opencode_version() -> str:
    match = re.search(
        r"^ARG OPENCODE_VERSION=(\S+)$", (BASE / "Dockerfile").read_text(), re.M
    )
    assert match, "the Dockerfile pins no OPENCODE_VERSION"
    return match.group(1)


def test_package_json_declares_the_plugin_at_the_binarys_version():
    deps = json.loads((PROVIDERS / "package.json").read_text())["dependencies"]
    assert deps.get("@opencode-ai/plugin") == _opencode_version()


def test_the_lockfile_root_and_tree_carry_it_at_that_version():
    lock = json.loads((PROVIDERS / "package-lock.json").read_text())
    version = _opencode_version()
    assert lock["packages"][""]["dependencies"].get("@opencode-ai/plugin") == version
    assert lock["packages"]["node_modules/@opencode-ai/plugin"]["version"] == version


def test_the_image_checks_it_was_installed():
    assert (
        "test -d node_modules/@opencode-ai/plugin" in (BASE / "Dockerfile").read_text()
    )


def test_the_tree_installs_with_no_package_scripts():
    """The build installs this tree as root. Nothing in it needs a lifecycle
    script: the guard imports no package, OpenCode only needs the plugin
    package present, and the one script in the tree (`msgpackr-extract`, an
    optional native speed-up with a prebuilt binary) is not needed to load it."""
    dockerfile = (BASE / "Dockerfile").read_text()
    npm_ci = dockerfile[dockerfile.index("cd /opt/trinity/opencode;") :].split("\n")[1]
    assert "npm ci " in npm_ci and "--ignore-scripts" in npm_ci, npm_ci
