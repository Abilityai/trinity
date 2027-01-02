"""Dependabot updates arrive grouped, majors apart, security fixes included (#5318).

Dependabot security updates always open against the default branch and apply
none of an entry's options when that entry sets ``target-branch`` (options
reference, ``target-branch``). Every version-update entry here targets ``dev``,
so the security-only entries at the end of ``.github/dependabot.yml`` are what
groups security fixes at all. Each rule below was a one-line edit away from
silently switching that grouping back off:

1. A security-only entry sets no ``target-branch`` (its groups would not apply)
   and ``open-pull-requests-limit: 0`` (without it the entry also opens version
   updates against ``main``).
2. Its group says ``applies-to: security-updates`` (when undefined a group
   applies to version updates only) and takes patch and minor only.
3. The npm security entry covers every npm directory the version entry does,
   ``/src/helper-mcp`` included, and the version entry covers all four.
4. The GitHub Actions group takes patch and minor only: a major arrives alone.

The pip security entry's exclusions are pinned beside ``_backend_pip_entry()``
in ``test_ent1124_image_pin_manifest.py``, which owns the backend's coupled sets.

Static only: reads YAML. No network.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
DEPENDABOT = REPO / ".github" / "dependabot.yml"

NPM_DIRS = {"/src/frontend", "/src/mcp-server", "/src/helper-mcp", "/tests/git_sync"}
PATCH_AND_MINOR = {"patch", "minor"}


def _updates() -> list[dict]:
    return yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))["updates"]


def _dirs(entry: dict) -> set[str]:
    return set(entry.get("directories") or [entry.get("directory")])


def _security_entries(ecosystem: str) -> list[dict]:
    """Entries of the ecosystem with a security-updates group."""
    return [
        e
        for e in _updates()
        if e.get("package-ecosystem") == ecosystem
        and any(
            g.get("applies-to") == "security-updates"
            for g in (e.get("groups") or {}).values()
        )
    ]


@pytest.mark.parametrize("ecosystem", ["npm", "pip"])
def test_security_entries_exist_and_are_security_only(ecosystem):
    entries = _security_entries(ecosystem)
    assert entries, f"no {ecosystem} entry has an `applies-to: security-updates` group"
    for entry in entries:
        where = sorted(_dirs(entry))
        assert "target-branch" not in entry, (
            f"{ecosystem} security entry {where} sets target-branch: security updates "
            "ignore every option of such an entry, so its group would never apply"
        )
        assert entry.get("open-pull-requests-limit") == 0, (
            f"{ecosystem} security entry {where} must set open-pull-requests-limit: 0, "
            "or it also opens version updates against main"
        )


@pytest.mark.parametrize("ecosystem", ["npm", "pip"])
def test_security_groups_take_patch_and_minor_only(ecosystem):
    for entry in _security_entries(ecosystem):
        for name, group in (entry.get("groups") or {}).items():
            assert group.get("applies-to") == "security-updates", (
                f"{ecosystem} security entry group {name!r} lacks "
                "`applies-to: security-updates`: it would apply to version updates only"
            )
            assert set(group.get("update-types") or []) == PATCH_AND_MINOR, (
                f"{ecosystem} security group {name!r} must take patch and minor only; "
                "a major fix arrives alone"
            )


def test_every_pip_security_directory_is_covered_once():
    seen: dict[str, int] = {}
    for entry in _security_entries("pip"):
        for d in _dirs(entry):
            seen[d] = seen.get(d, 0) + 1
    assert {"/src/backend", "/docker/base-image", "/docker/scheduler", "/tests"} <= set(seen)
    assert all(n == 1 for n in seen.values()), f"a directory is in two security entries: {seen}"


def test_npm_covers_every_package_for_version_and_security_updates():
    version = [
        e
        for e in _updates()
        if e.get("package-ecosystem") == "npm" and e.get("target-branch") == "dev"
    ]
    assert len(version) == 1, "expected one npm version-update entry against dev"
    assert _dirs(version[0]) == NPM_DIRS

    security = _security_entries("npm")
    assert len(security) == 1, "expected one npm security-only entry"
    assert _dirs(security[0]) == NPM_DIRS, (
        "the npm security entry must cover the same directories as the version entry"
    )


def test_github_actions_group_keeps_majors_out():
    entries = [e for e in _updates() if e.get("package-ecosystem") == "github-actions"]
    assert len(entries) == 1
    groups = entries[0].get("groups") or {}
    assert groups, "the GitHub Actions entry lost its group"
    for name, group in groups.items():
        assert set(group.get("update-types") or []) == PATCH_AND_MINOR, (
            f"GitHub Actions group {name!r} must take patch and minor only; "
            "a major arrives as its own PR"
        )
