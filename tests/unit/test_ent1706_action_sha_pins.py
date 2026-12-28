"""Every action a workflow runs is pinned to a commit SHA (abilityai/trinity-enterprise#1706).

A tag can be moved to point at different code; a full commit SHA cannot. So every
``uses:`` of a remote action, first-party (``actions/*``, ``github/*``) and third-party
alike, names a 40-character commit SHA followed by a ``# vX.Y.Z`` comment that says
which release that commit is. Dependabot's ``github-actions`` entry moves the SHA
and the comment together, so the pins stay current without floating.

Scope: every ``.yml`` and ``.yaml`` under ``.github/workflows/`` and every
composite-action manifest under ``.github/actions/**`` (the same file set as
``test_2625_workflow_expression_cap.py``). Local references (``./…``) are the
repo's own code and are left alone; a ``docker://`` image must carry a digest.

The trailer is read from the raw line, because YAML drops comments. To keep the
line scan honest, the references it finds in a file must be exactly the ones the
YAML parse finds, so a flow mapping or a folded scalar cannot slip past it.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_GITHUB = _REPO / ".github"

_SHA = re.compile(r"^[0-9a-f]{40}$")
_EXACT = re.compile(r"^v\d+\.\d+\.\d+$")
_USES_LINE = re.compile(
    r"^\s*(?:-\s+)?uses:\s*(?P<q>['\"]?)(?P<ref>[^\s'\"#]+)(?P=q)(?P<rest>.*)$"
)
_TRAILER = re.compile(r"^\s+#\s*(?P<version>\S+)\s*$")

# Pins whose comment names a branch or a bare major instead of the exact release.
# The SHA is what runs, so these are safe; the comment is only less precise. Each
# entry must still match a pin in the tree (stale entries fail below).
_LOOSE_TRAILER = {
    "appleboy/ssh-action": "pinned before exact trailers were required; commit is v1.2.5",
    "pypa/gh-action-pypi-publish": "tracks the release/v1 branch; commit is v1.14.3",
}


def workflow_files(github_dir: Path = _GITHUB) -> list[Path]:
    workflows = github_dir / "workflows"
    actions = github_dir / "actions"
    return sorted({
        *workflows.glob("*.yml"),
        *workflows.glob("*.yaml"),
        *actions.glob("**/action.yml"),
        *actions.glob("**/action.yaml"),
    })


def _yaml_uses(node) -> list[str]:
    """Every value of a ``uses`` key anywhere in the parsed document."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_yaml_uses(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_yaml_uses(value))
    return found


def line_uses(text: str) -> list[tuple[int, str, str]]:
    """``(lineno, ref, rest-of-line)`` for every ``uses:`` line that is not a comment."""
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        m = _USES_LINE.match(line)
        if m:
            hits.append((lineno, m["ref"], m["rest"]))
    return hits


def pin_problems(text: str, *, source: str = "<doc>") -> list[str]:
    problems: list[str] = []
    hits = line_uses(text)
    parsed = _yaml_uses(yaml.safe_load(text))
    if sorted(ref for _, ref, _ in hits) != sorted(parsed):
        problems.append(
            f"{source}: the line scan found {len(hits)} `uses:` and the YAML has "
            f"{len(parsed)}, and they are not the same references; write each "
            f"`uses:` as `uses: <action>@<sha>  # vX.Y.Z` on one line"
        )
    for lineno, ref, rest in hits:
        where = f"{source}:{lineno} `{ref}`"
        if ref.startswith("./"):
            continue
        if ref.startswith("docker://"):
            if not re.search(r"@sha256:[0-9a-f]{64}$", ref):
                problems.append(f"{where}: a docker:// image must be pinned by @sha256 digest")
            continue
        action, _, version_ref = ref.partition("@")
        if not _SHA.match(version_ref):
            problems.append(f"{where}: not pinned to a full 40-character commit SHA")
            continue
        trailer = _TRAILER.match(rest)
        if not trailer:
            problems.append(f"{where}: SHA pin has no `# vX.Y.Z` comment naming its release")
            continue
        owner_repo = "/".join(action.split("/")[:2])
        if not _EXACT.match(trailer["version"]) and owner_repo not in _LOOSE_TRAILER:
            problems.append(
                f"{where}: comment `{trailer['version']}` is not an exact `vX.Y.Z` release"
            )
    return problems


_FIX = (
    "\n\nFix: pin to the commit of the newest exact release in the SAME major and say "
    "which release it is, e.g.\n"
    "    uses: actions/checkout@<40-char sha>  # v7.0.1\n"
    "Resolve the SHA with `gh api repos/<owner>/<repo>/git/ref/tags/<vX.Y.Z>` (an "
    "annotated tag points at a tag object: follow it with `gh api "
    "repos/<owner>/<repo>/git/tags/<sha>`) and check it with `gh api "
    "repos/<owner>/<repo>/commits/<vX.Y.Z> -q .sha`."
)


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: str(p.relative_to(_GITHUB)))
def test_every_action_is_pinned_to_a_commit_sha(path: Path):
    problems = pin_problems(path.read_text(encoding="utf-8"), source=str(path.relative_to(_REPO)))
    assert not problems, "\n  ".join(["action refs that can move:", *problems]) + _FIX


# ---------------------------------------------------------------------------
# Vacuity: the scan sees the workflows the finding named, and a lot of pins.
# ---------------------------------------------------------------------------

def test_the_scan_sees_the_release_workflows():
    files = workflow_files()
    for name in ("publish-images.yml", "publish-cli.yml", "publish-helper-mcp.yml", "deploy-dev.yml"):
        assert _GITHUB / "workflows" / name in files, name
    publish = (_GITHUB / "workflows" / "publish-images.yml").read_text(encoding="utf-8")
    assert any(ref.startswith("actions/checkout@") for _, ref, _ in line_uses(publish))
    total = sum(len(line_uses(p.read_text(encoding="utf-8"))) for p in files)
    assert total >= 50, f"only {total} `uses:` found; the line pattern has drifted"


def test_loose_trailer_entries_are_still_needed():
    loose = set()
    for path in workflow_files():
        for _, ref, rest in line_uses(path.read_text(encoding="utf-8")):
            trailer = _TRAILER.match(rest)
            if trailer and not _EXACT.match(trailer["version"]):
                loose.add("/".join(ref.partition("@")[0].split("/")[:2]))
    stale = sorted(set(_LOOSE_TRAILER) - loose)
    assert not stale, f"_LOOSE_TRAILER entries no pin needs any more, delete them: {stale}"


# ---------------------------------------------------------------------------
# The checker rejects each way a ref can float, and accepts the pinned forms.
# ---------------------------------------------------------------------------

_SHA40 = "3d3c42e5aac5ba805825da76410c181273ba90b1"


def _doc(*step_lines: str) -> str:
    body = "\n".join(f"      {line}" for line in step_lines)
    return f"on: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n{body}\n"


@pytest.mark.parametrize("line", [
    "- uses: actions/checkout@v7",
    "- uses: actions/checkout@v7.0.1",
    "- uses: actions/checkout@main",
    "- uses: 'actions/checkout@v7'",
    "- uses: actions/checkout@3d3c42e",
    f"- uses: actions/checkout@{_SHA40}",
    f"- uses: actions/checkout@{_SHA40}  # v7",
    f"- uses: actions/checkout@{_SHA40}  # main",
    "- uses: github/codeql-action/init@v4",
    "- uses: docker://alpine:3.20",
    "- {uses: actions/checkout@v7}",
    "- uses: >-\n          actions/checkout@v7",
])
def test_a_floating_ref_is_rejected(line: str):
    assert pin_problems(_doc(line)), line


@pytest.mark.parametrize("line", [
    f"- uses: actions/checkout@{_SHA40}  # v7.0.1",
    f"- uses: actions/checkout@{_SHA40} # v7.0.1",
    f"- uses: \"actions/checkout@{_SHA40}\"  # v7.0.1",
    f"- uses: github/codeql-action/init@{_SHA40}  # v4.39.7",
    f"- uses: appleboy/ssh-action@{_SHA40} # v1",
    "- uses: ./.github/actions/local",
    "- uses: docker://alpine@sha256:" + "a" * 64,
    "# - uses: actions/checkout@v7",
])
def test_a_pinned_ref_is_accepted(line: str):
    assert not pin_problems(_doc(line)), line


def test_a_reusable_workflow_call_is_checked_too():
    floating = "on: push\njobs:\n  call:\n    uses: org/repo/.github/workflows/x.yml@v1\n"
    assert pin_problems(floating)
    pinned = f"on: push\njobs:\n  call:\n    uses: org/repo/.github/workflows/x.yml@{_SHA40}  # v1.2.3\n"
    assert not pin_problems(pinned)


def test_the_file_set_covers_both_spellings_and_composite_actions(tmp_path: Path):
    gh = tmp_path / ".github"
    for rel in ("workflows/a.yml", "workflows/b.yaml", "actions/x/action.yml", "actions/y/z/action.yaml"):
        (gh / rel).parent.mkdir(parents=True, exist_ok=True)
        (gh / rel).write_text("x: 1\n")
    assert {p.relative_to(gh).as_posix() for p in workflow_files(gh)} == {
        "workflows/a.yml", "workflows/b.yaml", "actions/x/action.yml", "actions/y/z/action.yaml",
    }


# ---------------------------------------------------------------------------
# Dependabot keeps the pins current: it must have an entry that reaches every
# file the pins live in. `directory: /` reads .github/workflows/; a composite
# action under .github/actions/<name>/ is read only when its directory is listed.
# ---------------------------------------------------------------------------

def dependabot_gaps(config: dict, composite_dirs: list[str]) -> list[str]:
    entries = [u for u in config.get("updates", []) if u.get("package-ecosystem") == "github-actions"]
    if not entries:
        return ["no `package-ecosystem: github-actions` entry"]
    covered: list[str] = []
    for entry in entries:
        if "directory" in entry:
            covered.append(entry["directory"])
        covered.extend(entry.get("directories", []))
    wanted = ["/", *composite_dirs]
    return [
        f"{d} is not listed under the github-actions entry"
        for d in wanted
        if not any(fnmatch.fnmatch(d, c.rstrip("/") or "/") for c in covered)
    ]


def _composite_dirs(github_dir: Path = _GITHUB) -> list[str]:
    return sorted(
        "/" + p.parent.relative_to(github_dir.parent).as_posix()
        for p in workflow_files(github_dir)
        if p.parent != github_dir / "workflows"
    )


def test_dependabot_updates_every_pinned_file():
    config = yaml.safe_load((_GITHUB / "dependabot.yml").read_text(encoding="utf-8"))
    gaps = dependabot_gaps(config, _composite_dirs())
    assert not gaps, (
        "Dependabot would leave these SHA pins to go stale: " + "; ".join(gaps)
        + "\n\nFix: add the directory to the github-actions entry's `directories:` list."
    )


def test_dependabot_check_sees_a_composite_action(tmp_path: Path):
    gh = tmp_path / ".github"
    (gh / "workflows").mkdir(parents=True)
    (gh / "actions" / "setup").mkdir(parents=True)
    (gh / "actions" / "setup" / "action.yml").write_text("runs: {using: composite, steps: []}\n")
    dirs = _composite_dirs(gh)
    assert dirs == ["/.github/actions/setup"]
    only_root = {"updates": [{"package-ecosystem": "github-actions", "directory": "/"}]}
    assert dependabot_gaps(only_root, dirs) == ["/.github/actions/setup is not listed under the github-actions entry"]
    listed = {"updates": [{"package-ecosystem": "github-actions", "directories": ["/", "/.github/actions/*"]}]}
    assert dependabot_gaps(listed, dirs) == []
    assert dependabot_gaps({"updates": []}, []) == ["no `package-ecosystem: github-actions` entry"]
