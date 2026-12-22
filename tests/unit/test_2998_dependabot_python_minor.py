"""Dependabot never proposes a new Python minor for the image base tags (#2998).

Dependabot reads Docker tags as ``major.minor.patch``, so ``python:3.13-slim``
to ``python:3.14-slim`` is a *minor* update to it. The docker entry's
``semver-major`` ignore (#2534) therefore never caught the Python runtime step,
and the same 3.13 -> 3.14 migration arrived four times as an ordinary grouped
base-image bump (#2477, #2632, #3092, #3732). A Python minor is a coordinated
migration: the three image Dockerfiles are the single declaration of it and
every workflow ``python-version:`` must equal them
(``test_1891_python_version_parity.py``), and the dependencies need checking
first. It moves by deliberate issue work, never by a bump PR.

The rule that holds it is ``update-types: [version-update:semver-minor]`` on
``python``. It names no version, so it holds whichever minor the Dockerfiles pin
and needs no edit when a person moves that pin. A ``versions: [">= 3.14"]``
bound would be a second hand-maintained copy of the pin.

What this file pins:

1. Every docker entry that scans a Dockerfile built ``FROM python:<x>.<y>``
   ignores ``semver-minor`` for ``python``, and some rule on it ignores
   ``semver-major`` for ``python`` too. Derived from the entries' own
   directories, so splitting the docker entry, or adding a Python image to it,
   cannot leave a scanning entry without the rule.
2. The three image Dockerfiles ``test_1891`` treats as the source of truth are
   all scanned by such an entry, so check 1 cannot pass by finding nothing.
3. The rule hides nothing else: a ``semver-minor`` ignore names only the images
   listed here, no docker ignore drops ``semver-patch``, and no docker ignore is
   a blanket one (no ``update-types`` and no ``versions``), which would drop
   every update, patches and digest refreshes included.

Static only: reads YAML and Dockerfiles. No Docker, no network.
"""
from __future__ import annotations

import fnmatch
import importlib.util
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
DEPENDABOT = REPO / ".github" / "dependabot.yml"

MINOR = "version-update:semver-minor"
MAJOR = "version-update:semver-major"
PATCH = "version-update:semver-patch"

#: Images whose minor version updates the docker entry may ignore, and why.
#: Every other image's minors (node, nginx) must keep flowing.
MINOR_IGNORE_ALLOWED = {
    "python": "the Python minor is the #1891 single declaration; it moves by issue work (#2998)",
}

# `FROM python:3.13-slim-trixie`, `FROM --platform=$X python:3.13 AS build`.
_FROM_PYTHON_RE = re.compile(
    r"^FROM\s+(?:--\S+\s+)*python:(\d+\.\d+)", re.MULTILINE | re.IGNORECASE
)
# Files Dependabot's docker ecosystem reads in a listed directory.
_DOCKERFILE_NAME_RE = re.compile(r"dockerfile|containerfile", re.IGNORECASE)


def _image_dockerfiles() -> tuple[str, ...]:
    """The image Dockerfiles #1891 declares the Python runtime in (one list)."""
    path = Path(__file__).with_name("test_1891_python_version_parity.py")
    spec = importlib.util.spec_from_file_location("_parity_1891", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module._IMAGE_DOCKERFILES)


def _docker_entries() -> list[dict]:
    config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    entries = [e for e in config["updates"] if e.get("package-ecosystem") == "docker"]
    assert entries, "no `docker` entry in .github/dependabot.yml"
    return entries


def _directories(entry: dict) -> list[str]:
    dirs = list(entry.get("directories") or [])
    if entry.get("directory"):
        dirs.append(entry["directory"])
    return dirs


def _python_dockerfiles(entry: dict) -> list[str]:
    """Repo-relative Dockerfiles this entry scans that are built FROM python."""
    found = []
    for directory in _directories(entry):
        base = REPO / directory.strip("/")
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            if path.is_file() and _DOCKERFILE_NAME_RE.search(path.name):
                if _FROM_PYTHON_RE.search(path.read_text(encoding="utf-8")):
                    found.append(path.relative_to(REPO).as_posix())
    return found


def _rules(entry: dict) -> list[dict]:
    return list(entry.get("ignore") or [])


def _ignores(entry: dict, image: str, update_type: str) -> bool:
    return any(
        fnmatch.fnmatchcase(image, rule.get("dependency-name", ""))
        and update_type in (rule.get("update-types") or [])
        for rule in _rules(entry)
    )


# ---------------------------------------------------------------------------
# 1. Every entry that scans a Python image holds the minor (and the major)
# ---------------------------------------------------------------------------


def test_every_entry_scanning_a_python_image_ignores_its_minor():
    missing = []
    for entry in _docker_entries():
        dockerfiles = _python_dockerfiles(entry)
        if not dockerfiles:
            continue
        exact_minor = any(
            rule.get("dependency-name") == "python"
            and MINOR in (rule.get("update-types") or [])
            for rule in _rules(entry)
        )
        if not exact_minor:
            missing.append(f"{_directories(entry)}: no `python` rule ignoring {MINOR}")
        if not _ignores(entry, "python", MAJOR):
            missing.append(f"{_directories(entry)}: no rule matching `python` ignores {MAJOR}")
    assert not missing, (
        "a docker entry scans an image built FROM python but would propose the next "
        "Python version as a base-image bump (#2998: 3.14 arrived four times as a "
        "'minor'):\n  " + "\n  ".join(missing)
        + "\n\nFix: add `- dependency-name: \"python\"` with `update-types: "
        f"[{MINOR}]` to that entry's `ignore`."
    )


# ---------------------------------------------------------------------------
# 2. The check above is not vacuous
# ---------------------------------------------------------------------------


def test_the_image_dockerfiles_are_scanned_by_a_docker_entry():
    scanned = {path for entry in _docker_entries() for path in _python_dockerfiles(entry)}
    unscanned = sorted(set(_image_dockerfiles()) - scanned)
    assert not unscanned, (
        f"no docker entry in .github/dependabot.yml scans {unscanned}, the Dockerfiles "
        "that declare the Python runtime (#1891), so the check above found nothing to "
        "hold and proves nothing. List their directories on the docker entry."
    )


# ---------------------------------------------------------------------------
# 3. The rule hides nothing else
# ---------------------------------------------------------------------------


def test_the_docker_ignores_hide_no_other_update():
    problems = []
    for entry in _docker_entries():
        for rule in _rules(entry):
            name = rule.get("dependency-name", "")
            types = rule.get("update-types") or []
            if not types:
                problems.append(
                    f"`{name}` is ignored without `update-types`: a rule that names no "
                    "update type (none at all, or a `versions` range) can hide every "
                    "update, patches and digests included"
                )
            if PATCH in types:
                problems.append(f"`{name}` ignores {PATCH}: base-image patch fixes would stop")
            if MINOR in types and name not in MINOR_IGNORE_ALLOWED:
                problems.append(
                    f"`{name}` ignores {MINOR}: only {sorted(MINOR_IGNORE_ALLOWED)} may, "
                    "other images' minors must still arrive"
                )
    assert not problems, (
        "a docker ignore rule in .github/dependabot.yml hides more than the Python "
        "runtime step:\n  " + "\n  ".join(problems)
    )
