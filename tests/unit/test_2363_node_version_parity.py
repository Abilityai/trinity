"""Static guard: CI runs the Node major its image ships, and runs every test (#2363, #3598).

Two silent-drift classes, both of which reported green for months:

  * **The runtime.** ``frontend-build.yml`` and ``frontend-e2e.yml`` pinned
    ``node-version: '20'`` while the frontend image builds on ``node:26`` — below
    what vitest and mermaid support, and not the runtime that ships (#3598). The
    MCP server workflow matched its image only because two hand-typed literals
    happened to agree. Same defect as the Python pin (#1891): two declarations,
    nothing tying them together.
  * **The test set.** ``node --test`` exits 0 when its globs match nothing, so a
    job that ran zero tests reported success (#2363). And the globs are fixed
    depth (``src/*.test.ts src/tools/*.test.ts``), so a test file added one
    folder deeper would never run and nothing would say so.

Rules enforced:
  1. Every ``node-version:`` in ``.github/workflows/`` belongs to a workflow in
     ``_WORKFLOW_IMAGE`` (or ``_EXEMPT``, with a reason). A scan of every
     workflow, not a list of five line numbers: a sixth workflow with a pin
     fails until someone decides which image it answers to.
  2. Each pin is a literal major equal to its image's ``FROM node:<major>``. A
     value with no literal major (``lts/*``, a range, a matrix expression) and a
     ``node-version-file:`` fail closed — they cannot be shown equal.
  3. A workflow that runs npm/npx/node/pnpm/yarn with no pin at all fails: it
     would run whatever Node the runner image carries, tied to nothing.
  4. The dev and prod frontend images build on the same major.
  5. Every ``*.test.*`` / ``*.spec.*`` file in a ``node --test`` package is
     matched by a glob in that package's ``test`` script.
  6. The workflows run that script through ``scripts/ci/node_test_floor.py``,
     which fails a run that reports zero tests — and the script itself is
     executed here against each output shape it has to read.

Deliberately NOT date-dependent (``test_3886_node_runtime_lifecycle.py`` owns
the end-of-life rule) and deliberately a pure static check — stdlib only, no
YAML parser. The live consumer of the workflow text this file reads is CI
itself, which is why a text assertion is the right tool for rules 1-4 and for
the wiring half of rule 6; the floor's behaviour is proven by running it.

Known limits. Rule 3 reads workflow text per FILE: it cannot see Node reached
through ``actions/github-script``, through a script the workflow calls, or
through a pytest that shells out to ``node``, and it cannot tell a pinned job
from an unpinned one in the same workflow; prose that names a command (a
comment body, an echo) reads as a command, which fails loudly and is what
``_UNPINNED_OK`` is for. Rule 6 proves the wrapped step exists, is not
conditional and is the only start it recognises — not that the workflow's
triggers still fire. A publish that runs the suite through ``prepublishOnly``
is not floored.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from unit.test_3886_node_runtime_lifecycle import _FROM_NODE_RE


_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_FLOOR = "scripts/ci/node_test_floor.py"

_MCP_IMAGE = "src/mcp-server/Dockerfile"
_FRONTEND_IMAGE = "docker/frontend/Dockerfile.prod"

# Workflow -> (the Dockerfile whose Node major it must equal, why that one).
_WORKFLOW_IMAGE = {
    "mcp-server-test.yml": (_MCP_IMAGE, "builds and tests the package that image ships"),
    "helper-mcp-test.yml": (
        _MCP_IMAGE,
        "published to npm, no image of its own — held to the platform's other Node MCP package",
    ),
    "publish-helper-mcp.yml": (_MCP_IMAGE, "publishes what helper-mcp-test.yml tested, on the same runtime"),
    "frontend-build.yml": (_FRONTEND_IMAGE, "unit-tests and builds what the published frontend image builds"),
    "frontend-e2e.yml": (_FRONTEND_IMAGE, "drives the same frontend toolchain against a booted stack"),
}

# Workflows that pin Node but answer to no image, with the reason. Empty on
# purpose: every entry is a job whose runtime nothing checks.
_EXEMPT: dict[str, str] = {
    "gemini-real-binary.yml": (
        "answers to docker/base-image/Dockerfile, which installs Node from NodeSource and has no "
        "`FROM node:` line; the job's own pins step fails when the two majors differ"
    ),
    "opencode-managed-real-binary.yml": (
        "answers to docker/base-image/Dockerfile, which installs Node from NodeSource and has no "
        "`FROM node:` line; the job's own pins step fails when the two majors differ"
    ),
    "opencode-real-binary.yml": (
        "stands for docker/base-image/Dockerfile, which installs Node 24 from NodeSource "
        "and has no `FROM node:` line to compare against; pinned to 24 by hand"
    ),
}

# Workflows that invoke Node tooling without pinning a version, with the reason.
_UNPINNED_OK: dict[str, str] = {}

# The frontend's two images: the dev server and the published build.
_FRONTEND_DOCKERFILES = ("docker/frontend/Dockerfile", _FRONTEND_IMAGE)

# Packages whose `test` script is `node --test <globs>` -> the workflow that runs it.
_NODE_TEST_PACKAGES = {
    "src/mcp-server": "mcp-server-test.yml",
    "src/helper-mcp": "helper-mcp-test.yml",
}

# A YAML comment starts at the line start or after whitespace — so the `#` in
# `${GITHUB_REF_NAME#helper-mcp-v}` is not one.
_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")
# `node-version: '22'`, `"node-version": 22`, `with: { node-version: 22 }`,
# `node-version-file: .nvmrc`.
_PIN_RE = re.compile(r"""\bnode-version(-file)?["']?\s*:\s*(.*)$""")
# A Node container image named in a workflow — `container: node:22`,
# `image: docker.io/library/node:22-alpine`, `docker run node:22 …`. Not the
# `node:test` module specifier: the tag must start with a digit.
_NODE_IMAGE_RE = re.compile(r"""(?:^|[\s"'=/])node:(\d+)[\w.-]*""")
# The only values that name one major: `22`, `22.x`, `v22.11.0`.
_LITERAL_MAJOR_RE = re.compile(r"^v?(\d+)(?:\.[\dx*]+)*$")
# A command position: line start, or after whitespace / a shell separator / a quote.
_NODE_TOOL_RE = re.compile(r"""(?:^|[\s;&|(`'"])(?:npm|npx|node|pnpm|yarn|corepack)\s""")
# The ways of starting the suite this guard recognises: `npm test`, `npm t`,
# `npm tst`, `npm run test`, `npm run-script test`, `npm --prefix . test`, the
# same through pnpm/yarn, and anything passing `--test` to node or tsx.
_TEST_INVOCATION_RE = re.compile(
    r"\b(?:npm|pnpm|yarn)\s+(?:-\S+\s+(?:\.\S*\s+)?)*(?:run(?:-script)?\s+)?(?:test|tst|t)(?![\w:-])"
    r"|\b(?:node|tsx)\b.*\s--test\b"
)
_WRAPPED_RE = re.compile(
    r"""^\s*(?:-\s*)?run:\s*python3\s+"\$GITHUB_WORKSPACE/scripts/ci/node_test_floor\.py"\s+npm\s+test\s*$"""
)
# Flags that take the place of a file pattern or tune the run WITHOUT choosing
# which tests execute. Any other `--test-*` flag (`--test-only`,
# `--test-shard`, `--test-name-pattern`, `--test-skip-pattern`, …) can leave
# every file "matched" while a fraction of the suite runs.
_NON_SELECTING_TEST_FLAGS = frozenset(
    {"--test-reporter", "--test-reporter-destination", "--test-concurrency", "--test-timeout", "--test-force-exit"}
)
_STEP_NAME_RE = re.compile(r"^\s*(?:-\s*)?name:")
_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
_SKIP_DIRS = {"node_modules", "dist", ".git"}


def _code_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line with its YAML comment removed) for every line."""
    return [(n, _COMMENT_RE.sub("", line).rstrip()) for n, line in enumerate(text.splitlines(), 1)]


def _workflow_files() -> list[Path]:
    return sorted(_WORKFLOWS.glob("*.yml")) + sorted(_WORKFLOWS.glob("*.yaml"))


def _pins(text: str) -> list[tuple[int, str, int | None]]:
    """[(line, declared value, major or None)] — None when no single literal major."""
    found: list[tuple[int, str, int | None]] = []
    for lineno, line in _code_lines(text):
        for image_major in _NODE_IMAGE_RE.findall(line):
            found.append((lineno, f"node:{image_major} image", int(image_major)))
        match = _PIN_RE.search(line)
        if not match:
            continue
        # Flow style closes with `}` and may carry a next key after `,`.
        value = match.group(2).split(",")[0].strip().rstrip("}").strip().strip("'\"")
        if match.group(1):
            found.append((lineno, f"node-version-file: {value}", None))
            continue
        literal = _LITERAL_MAJOR_RE.match(value)
        found.append((lineno, value, int(literal.group(1)) if literal else None))
    return found


def _workflow_pins() -> dict[str, list[tuple[int, str, int | None]]]:
    pins = {}
    for path in _workflow_files():
        hits = _pins(path.read_text(encoding="utf-8"))
        if hits:
            pins[path.name] = hits
    return pins


def _uses_node_tooling(text: str) -> bool:
    """True when a line runs npm/npx/node. A step's `name:` is a label, not a command."""
    return any(
        _NODE_TOOL_RE.search(line)
        for _, line in _code_lines(text)
        if not _STEP_NAME_RE.match(line)
    )


def _image_major(rel: str) -> int:
    path = _ROOT / rel
    assert path.is_file(), f"missing image Dockerfile: {rel}"
    majors = set(_FROM_NODE_RE.findall(path.read_text(encoding="utf-8")))
    assert majors, f"no `FROM node:<major>` found in {rel}"
    assert len(majors) == 1, f"{rel} builds on conflicting Node majors: {sorted(majors)}"
    return int(majors.pop())


# ---------------------------------------------------------------------------
# Rules 1-4: the runtime
# ---------------------------------------------------------------------------


def test_every_ci_node_pin_matches_its_image() -> None:
    """A workflow's Node major equals the major of the image it stands for."""
    pins = _workflow_pins()
    assert pins, (
        "no `node-version:` pins found in .github/workflows/ — the regex has "
        "drifted from the workflow syntax and this guard is now vacuous"
    )

    problems: list[str] = []
    for name, hits in sorted(pins.items()):
        if name in _EXEMPT:
            continue
        row = _WORKFLOW_IMAGE.get(name)
        if row is None:
            problems.append(
                f"{name} declares a Node version but has no row in _WORKFLOW_IMAGE — "
                "name the image it answers to (or exempt it with a reason)"
            )
            continue
        image = row[0]
        image_major = _image_major(image)
        for lineno, value, major in hits:
            if major is None:
                problems.append(
                    f"{name}:{lineno} `{value}` names no single literal major, so it "
                    f"cannot be held to {image} (node:{image_major})"
                )
            elif major != image_major:
                problems.append(
                    f"{name}:{lineno} pins Node {major}; {image} ships node:{image_major}"
                )

    assert not problems, (
        "CI would run a Node the image does not ship (#2363, #3598):\n  "
        + "\n  ".join(problems)
        + "\n\nFix: set the pin to the image's major, or bump the image and the pin together."
    )


def test_no_workflow_runs_node_tooling_unpinned() -> None:
    """npm/npx/node with no `node-version:` runs the runner's own Node."""
    pins = _workflow_pins()
    using = [p.name for p in _workflow_files() if _uses_node_tooling(p.read_text(encoding="utf-8"))]
    assert using, (
        "no workflow was found running npm/npx/node — the regex has drifted and "
        "this rule is now vacuous"
    )
    unpinned = [name for name in using if name not in pins and name not in _UNPINNED_OK]
    assert not unpinned, (
        "these workflows run Node tooling without pinning a version, so they run "
        f"whatever the runner image carries: {unpinned}\n\nFix: add actions/setup-node "
        "with a `node-version:` and a row in _WORKFLOW_IMAGE, or list the workflow in "
        "_UNPINNED_OK with the reason."
    )


def test_frontend_images_build_on_one_node() -> None:
    """The dev server and the published build must not sit on two majors."""
    majors = {rel: _image_major(rel) for rel in _FRONTEND_DOCKERFILES}
    assert len(set(majors.values())) == 1, (
        f"the frontend's dev and prod images disagree on their Node major: {majors}"
    )


def test_table_rows_still_describe_the_tree() -> None:
    """A stale row watches less than it claims to.

    A renamed workflow leaves a row that a future file could inherit by name; a
    row whose workflow dropped its pin (or its Node steps) asserts nothing.
    """
    pins = _workflow_pins()
    stale = [name for name in _WORKFLOW_IMAGE if name not in pins]
    assert not stale, (
        f"_WORKFLOW_IMAGE rows whose workflow is gone or no longer pins Node: {stale}"
    )
    for image, _reason in _WORKFLOW_IMAGE.values():
        _image_major(image)

    both = sorted(set(_EXEMPT) & set(_WORKFLOW_IMAGE))
    assert not both, f"listed in _WORKFLOW_IMAGE and _EXEMPT at once: {both}"
    stale_exempt = [name for name in _EXEMPT if name not in pins]
    assert not stale_exempt, f"_EXEMPT entries that no longer pin Node — delete them: {stale_exempt}"

    stale_unpinned = [
        name
        for name in _UNPINNED_OK
        if name in pins
        or not (_WORKFLOWS / name).is_file()
        or not _uses_node_tooling((_WORKFLOWS / name).read_text(encoding="utf-8"))
    ]
    assert not stale_unpinned, (
        f"_UNPINNED_OK entries that no longer excuse anything — delete them: {stale_unpinned}"
    )


# ---------------------------------------------------------------------------
# Rule 5: every test file is matched by the `test` script
# ---------------------------------------------------------------------------


def _script_globs(script: str) -> list[str]:
    """The file patterns of a `node … --test <patterns>` script, as sh sees them.

    npm runs the script through sh, which has no globstar: an unquoted `**` is
    two `*` and matches exactly one path segment. Only a quoted pattern reaches
    Node intact, where `**` does span directories. (A pattern sh cannot match
    at all also reaches Node literally, so this model can under-report coverage
    for an unquoted `**` — never over-report it.)
    """
    tokens = script.split()
    assert "--test" in tokens and tokens[0] == "node", (
        f"the test script is no longer `node … --test <globs>`: {script!r} — "
        "repoint this guard at whatever now selects the test files"
    )
    # `… || true`, `… ; exit 0`, `… | tee log` all replace the suite's exit
    # code; `&&` and redirects make the token list below something else.
    assert not re.search(r"[;&|<>]", script), (
        f"the test script chains, pipes or redirects: {script!r} — a failing "
        "suite could exit 0. Keep it one plain `node --test` command."
    )
    narrowing = sorted(
        {tok.split("=")[0] for tok in tokens if tok.startswith("--test-")} - _NON_SELECTING_TEST_FLAGS
    )
    assert not narrowing, (
        f"the test script passes {narrowing}, which can select a subset of the "
        "suite while every file still matches a glob. Remove it, or add it to "
        "_NON_SELECTING_TEST_FLAGS if it provably selects nothing."
    )
    globs: list[str] = []
    for token in tokens[tokens.index("--test") + 1 :]:
        if token.startswith("-"):
            continue
        quoted = token[:1] in "'\""
        token = token.strip("'\"")
        globs.append(token if quoted else re.sub(r"\*{2,}", "*", token))
    return globs


def _glob_regex(glob: str) -> re.Pattern[str]:
    assert not set(glob) & set("[]{}"), (
        f"glob {glob!r} uses a bracket or brace expression this guard does not model"
    )
    out: list[str] = []
    i = 0
    while i < len(glob):
        segment_start = i == 0 or glob[i - 1] == "/"
        if glob.startswith("**/", i):
            out.append(r"(?:[^/]+/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(r".*")
            i += 2
        elif glob[i] == "*":
            # sh's `*` does not match a leading dot.
            out.append(r"(?!\.)[^/]*" if segment_start else r"[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _test_files(package: str) -> list[str]:
    """Every test-named file in the package, relative to it."""
    base = _ROOT / package
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            if _TEST_FILE_RE.search(name):
                found.append((Path(dirpath) / name).relative_to(base).as_posix())
    return sorted(found)


@pytest.mark.parametrize("package", sorted(_NODE_TEST_PACKAGES))
def test_every_test_file_is_matched_by_the_test_script(package: str) -> None:
    """A test file the script's globs miss never runs, and nothing reports it."""
    script = json.loads((_ROOT / package / "package.json").read_text(encoding="utf-8"))["scripts"]["test"]
    globs = _script_globs(script)
    assert globs, f"{package}: no file patterns found in the test script {script!r}"
    files = _test_files(package)
    assert files, f"{package}: no test files found — the walk has drifted and this rule is vacuous"

    patterns = [_glob_regex(g) for g in globs]
    missed = [f for f in files if not any(p.match(f) for p in patterns)]
    assert not missed, (
        f"{package}: test files that `npm test` ({' '.join(globs)}) never runs:\n  "
        + "\n  ".join(missed)
        + "\n\nFix: move the file to a matched folder or add its folder to the script."
    )


# ---------------------------------------------------------------------------
# Rule 6: the zero-test floor — wired in, and working
# ---------------------------------------------------------------------------


def _wiring_problems(text: str) -> list[str]:
    """What stops a workflow's suite from being held by the floor.

    Checks the text for: exactly one step whose `run:` is the wrapped line; no
    other recognised way of starting the suite; nothing that lets that step be
    skipped or ignored (`if:` on the step or on a job, `continue-on-error`); a
    job timeout (the wrapper reads the suite's output to end-of-file, so a
    leaked grandchild holding the pipe would otherwise run to the 6-hour
    default); and the floor script named in every `paths:` filter, when the
    workflow has any.
    """
    lines = _code_lines(text)
    problems: list[str] = []

    wrapped = [i for i, (_, line) in enumerate(lines) if _WRAPPED_RE.match(line)]
    if len(wrapped) != 1:
        problems.append(
            f'expected exactly one step running `python3 "$GITHUB_WORKSPACE/{_FLOOR}" npm test`, '
            f"found {len(wrapped)}"
        )
    problems.extend(
        f"line {n}: the suite is also started without the floor: {line.strip()}"
        for n, line in lines
        if _TEST_INVOCATION_RE.search(line) and "node_test_floor.py" not in line
    )
    if any("continue-on-error" in line for _, line in lines):
        problems.append("`continue-on-error` would let a red suite report green")
    if not any(re.match(r"^\s*timeout-minutes:\s*\d+\s*$", line) for _, line in lines):
        problems.append("no `timeout-minutes:` — a hung suite would hold the job for hours")

    if len(wrapped) == 1:
        def indent(s: str) -> int:
            return len(s) - len(s.lstrip())

        def is_item(s: str) -> bool:
            return s.lstrip().startswith("- ")

        at = wrapped[0]
        first = at
        while not is_item(lines[first][1]) and first > 0:
            first -= 1
        step_indent = indent(lines[first][1])
        last = at + 1
        while last < len(lines) and not (
            lines[last][1].strip() and indent(lines[last][1]) <= step_indent
        ):
            last += 1
        if_re = re.compile(r"^\s*(?:-\s*)?if:")
        for n, line in lines[first:last]:
            if if_re.match(line):
                problems.append(f"line {n}: the test step is conditional ({line.strip()})")
        for n, line in lines:
            if if_re.match(line) and indent(line) < step_indent:
                problems.append(f"line {n}: the test job is conditional ({line.strip()})")

    filters = sum(1 for _, line in lines if re.match(r"^\s*paths:\s*$", line))
    named = sum(
        1 for _, line in lines if re.match(rf"""^\s*-\s*["']{re.escape(_FLOOR)}["']\s*$""", line)
    )
    if named != filters:
        problems.append(
            f"every `paths:` filter must name '{_FLOOR}' so a change to the floor runs "
            f"the job it guards ({named} of {filters} do)"
        )
    return problems


@pytest.mark.parametrize("workflow", sorted(_NODE_TEST_PACKAGES.values()))
def test_workflow_runs_the_suite_through_the_floor(workflow: str) -> None:
    """The suite starts through the wrapped step, and that step cannot be skipped."""
    assert (_ROOT / _FLOOR).is_file(), f"{_FLOOR} is missing"
    problems = _wiring_problems((_WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert not problems, f"{workflow}:\n  " + "\n  ".join(problems)


_WIRED = """\
on:
  pull_request:
    paths:
      - 'src/pkg/**'
      - 'scripts/ci/node_test_floor.py'
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v7
      - name: Unit tests
        run: python3 "$GITHUB_WORKSPACE/scripts/ci/node_test_floor.py" npm test
      - name: After
        if: always()
        run: echo done
"""


def test_wiring_accepts_equivalent_spellings() -> None:
    """Shapes that hold the suite just as well must not fail the guard."""
    assert _wiring_problems(_WIRED) == []
    # Double-quoted path item.
    assert _wiring_problems(_WIRED.replace("'scripts/ci/node_test_floor.py'", '"scripts/ci/node_test_floor.py"')) == []
    # No path filter at all: the workflow runs on every PR, nothing to name.
    always = _WIRED.replace("    paths:\n      - 'src/pkg/**'\n      - 'scripts/ci/node_test_floor.py'\n", "")
    assert _wiring_problems(always) == []
    # The step written as a bare `- run:` item.
    bare_item = _WIRED.replace("      - name: Unit tests\n        run: python3", "      - run: python3")
    assert _wiring_problems(bare_item) == []


@pytest.mark.parametrize(
    "old, new, expected",
    [
        pytest.param('python3 "$GITHUB_WORKSPACE/scripts/ci/node_test_floor.py" npm test', "npm test", "found 0", id="bare-npm-test"),
        pytest.param("npm test\n", "npm test || true\n", "found 0", id="or-true"),
        pytest.param("      - name: After", "      - run: npm --prefix . test\n      - name: After", "without the floor", id="second-unwrapped-start"),
        pytest.param("      - name: After", "      - run: npx tsx --test src/a.test.ts\n      - name: After", "without the floor", id="tsx-start"),
        pytest.param("      - name: Unit tests\n", "      - name: Unit tests\n        if: false\n", "test step is conditional", id="step-if"),
        pytest.param("    runs-on: ubuntu-latest\n", "    if: false\n    runs-on: ubuntu-latest\n", "test job is conditional", id="job-if"),
        pytest.param("      - name: Unit tests\n", "      - name: Unit tests\n        continue-on-error: true\n", "continue-on-error", id="continue-on-error"),
        pytest.param("    timeout-minutes: 15\n", "", "timeout-minutes", id="no-timeout"),
        pytest.param("      - 'scripts/ci/node_test_floor.py'\n", "", "paths:", id="filter-drops-the-floor"),
    ],
)
def test_wiring_rejects_each_way_out(old: str, new: str, expected: str) -> None:
    assert _WIRED.count(old) == 1
    problems = _wiring_problems(_WIRED.replace(old, new))
    assert any(expected in p for p in problems), problems


def _run_floor(payload: bytes, exit_code: int = 0) -> subprocess.CompletedProcess[bytes]:
    """Run the floor around a child that prints `payload` and exits `exit_code`."""
    child = (
        "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1])); "
        "sys.stdout.flush(); sys.exit(int(sys.argv[2]))"
    )
    return subprocess.run(
        [sys.executable, str(_ROOT / _FLOOR), sys.executable, "-c", child, payload.hex(), str(exit_code)],
        capture_output=True,
        timeout=60,
    )


_TAP = "# tests {n}\n# suites 0\n# pass {n}\n# fail 0\n"
_SPEC = "ℹ tests {n}\nℹ suites 0\nℹ pass {n}\nℹ fail 0\n"


@pytest.mark.parametrize(
    "output, expected",
    [
        pytest.param(_TAP.format(n=341), 0, id="tap-ran"),
        pytest.param(_SPEC.format(n=341), 0, id="spec-ran"),
        pytest.param(_TAP.format(n=0), 1, id="tap-zero"),
        pytest.param(_SPEC.format(n=0), 1, id="spec-zero"),
        pytest.param("\x1b[34mℹ tests 0\x1b[39m\n", 1, id="spec-zero-coloured"),
        pytest.param("\x1b[34mℹ tests 7\x1b[39m\n", 0, id="spec-ran-coloured"),
        pytest.param("# tests 7\r\n", 0, id="crlf"),
        pytest.param("ok 1 - a\n1..1\n", 1, id="no-summary-fails-closed"),
        pytest.param("", 1, id="no-output-fails-closed"),
        # A test's own stdout can look like a summary; the real one comes last.
        pytest.param("# tests 5\n" + _TAP.format(n=0), 1, id="decoy-before-zero"),
        pytest.param("# tests 0\n" + _TAP.format(n=5), 0, id="decoy-zero-before-real"),
        pytest.param("    # tests 0\n" + _TAP.format(n=3), 0, id="indented-is-not-the-summary"),
        pytest.param("# tests 12 passed\n", 1, id="lookalike-is-not-the-summary"),
        # Exit 0 with failures in the summary: something discarded the exit code.
        pytest.param("# tests 9\n# pass 6\n# fail 3\n", 1, id="tap-failed-but-exit-0"),
        pytest.param("\u2139 tests 9\n\u2139 pass 6\n\u2139 fail 3\n", 1, id="spec-failed-but-exit-0"),
        pytest.param("# tests 9\n# pass 8\n# fail 0\n# cancelled 1\n", 1, id="cancelled-but-exit-0"),
        pytest.param("# tests 4\n# pass 0\n# fail 0\n# skipped 4\n", 1, id="ran-but-passed-nothing"),
        pytest.param("# fail 3\n" + _TAP.format(n=5), 0, id="decoy-fail-before-real"),
    ],
)
def test_floor_reads_the_test_count(output: str, expected: int) -> None:
    result = _run_floor(output.encode("utf-8"))
    assert result.returncode == expected, result.stderr.decode("utf-8", "replace")
    assert output.encode("utf-8") in result.stdout, "the wrapped command's output must pass through"


def test_floor_keeps_a_failing_suites_exit_code() -> None:
    """A red suite stays red with its own code, whatever count it printed."""
    result = _run_floor(_TAP.format(n=9).encode("utf-8"), exit_code=3)
    assert result.returncode == 3


def test_floor_reports_a_signalled_child_as_failed() -> None:
    child = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
    result = subprocess.run(
        [sys.executable, str(_ROOT / _FLOOR), sys.executable, "-c", child],
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 128 + signal.SIGTERM


def test_floor_fails_on_a_missing_command_and_on_no_command() -> None:
    floor = str(_ROOT / _FLOOR)
    assert subprocess.run([sys.executable, floor], capture_output=True, timeout=60).returncode == 2
    missing = subprocess.run(
        [sys.executable, floor, "no-such-command-2363"], capture_output=True, timeout=60
    )
    assert missing.returncode == 127


# ---------------------------------------------------------------------------
# The guard's own readers — spellings it must see, and stay quiet on
# ---------------------------------------------------------------------------


def test_pin_spellings_are_recognised() -> None:
    def majors(text: str) -> list[int | None]:
        return [major for _, _, major in _pins(text)]

    assert majors("          node-version: '22'") == [22]
    assert majors('          node-version: "22.x"') == [22]
    assert majors("          node-version: v22.11.0") == [22]
    assert majors("          node-version: 22  # the image's major") == [22]
    assert majors("        with: { node-version: 22 }") == [22]
    assert majors("        with: { node-version: '22', cache: npm }") == [22]
    assert majors("""          "node-version": '22'""") == [22]
    assert majors("          'node-version': 22") == [22]
    # A Node container image is a declaration too.
    assert majors("    container: node:22") == [22]
    assert majors("      image: docker.io/library/node:22-alpine") == [22]
    assert majors("        run: docker run --rm node:22 node -v") == [22]
    # No single literal major: each must surface as a pin that cannot be matched.
    assert majors("          node-version: lts/*") == [None]
    assert majors("          node-version: '>=22'") == [None]
    assert majors("          node-version: ${{ matrix.node }}") == [None]
    assert majors("        node-version: [20, 22]") == [None]
    assert majors("          node-version-file: .nvmrc") == [None]
    # Not declarations.
    assert majors("      # node-version: '20' was the old pin") == []
    assert majors("          node: ${{ matrix.node-version }}") == []
    assert majors("        run: node --input-type=module -e \"import('node:test')\"") == []


def test_node_tooling_spellings_are_recognised() -> None:
    for line in (
        "      - run: npm ci",
        "        run: npx playwright install --with-deps chromium",
        "          npm pkg set version=1",
        "          cd src/frontend && npm run build",
        "          VERSION=$(node -p \"require('./package.json').version\")",
        "        run: node scripts/smoke.mjs",
        "        run: pnpm install --frozen-lockfile",
        "        run: python3 x.py npm test",
    ):
        assert _uses_node_tooling(line), line
    # A block scalar's body is plain lines — the form most real steps use.
    assert _uses_node_tooling("      - name: Build\n        run: |\n          set -e\n          npm ci\n")
    for line in (
        "      - uses: actions/setup-node@v7",
        "          node-version: '22'",
        "          cache: npm",
        "          cache-dependency-path: src/mcp-server/package-lock.json",
        "      # npm test runs through tsx",
        "      - 'src/helper-mcp/**'  # the npm package",
        "      - name: Set up node toolchain",
        "    name: Build with npm and node",
        "        run: docker build -t trinity-node-smoke .",
    ):
        assert not _uses_node_tooling(line), line


def test_test_invocation_spellings_are_recognised() -> None:
    for line in (
        "run: npm test",
        "run: npm t",
        "run: npm tst",
        "run: npm run test",
        "run: npm run-script test",
        "run: npm --prefix . test",
        "run: npm --silent test",
        "run: pnpm test",
        "run: yarn test",
        "run: npm test || true",
        "run: node --import tsx --test src/*.test.ts",
        "run: npx tsx --test src/a.test.ts",
    ):
        assert _TEST_INVOCATION_RE.search(line), line
    for line in (
        "run: npm run test:unit",
        "run: npm run test:e2e:smoke",
        "run: npm run build",
        "run: npm ci",
        "run: npm install -g tsx",
        "run: node scripts/smoke.mjs",
    ):
        assert not _TEST_INVOCATION_RE.search(line), line
    assert _WRAPPED_RE.match('        run: python3 "$GITHUB_WORKSPACE/scripts/ci/node_test_floor.py" npm test')
    assert not _WRAPPED_RE.match(
        '        run: python3 "$GITHUB_WORKSPACE/scripts/ci/node_test_floor.py" npm test || true'
    )


def test_comment_stripping_keeps_shell_parameter_expansion() -> None:
    assert _code_lines('VERSION="${GITHUB_REF_NAME#helper-mcp-v}"')[0][1] == 'VERSION="${GITHUB_REF_NAME#helper-mcp-v}"'
    assert _code_lines("node-version: '22'  # pinned")[0][1] == "node-version: '22'"
    assert _code_lines("# npm test")[0][1] == ""


def test_glob_model_follows_sh() -> None:
    assert _script_globs("node --import tsx --test src/*.test.ts src/tools/*.test.ts") == [
        "src/*.test.ts",
        "src/tools/*.test.ts",
    ]
    # Unquoted `**` is sh's `*`: one segment, never zero and never two.
    assert _script_globs("node --test src/**/*.test.ts") == ["src/*/*.test.ts"]
    assert _script_globs("node --test 'src/**/*.test.ts' --test-reporter=tap") == ["src/**/*.test.ts"]
    with pytest.raises(AssertionError):
        _script_globs("vitest run")
    # A chained or piped script can discard the suite's exit code.
    for script in (
        "node --test src/*.test.ts || true",
        "node --test src/*.test.ts; exit 0",
        "node --test src/*.test.ts | tee log",
        "node --test src/*.test.ts > log 2>&1",
        "npm run build && node --test src/*.test.ts",
    ):
        with pytest.raises(AssertionError):
            _script_globs(script)
    # A flag that selects tests leaves the globs "covering" files that do not run.
    for script in (
        "node --test --test-only src/*.test.ts",
        "node --test-shard=1/9 --test src/*.test.ts",
        "node --test --test-name-pattern=foo src/*.test.ts",
        "node --test --test-skip-pattern=. src/*.test.ts",
    ):
        with pytest.raises(AssertionError):
            _script_globs(script)
    assert _script_globs("node --test --test-concurrency=4 --test-timeout=60000 src/*.test.ts") == ["src/*.test.ts"]

    flat = _glob_regex("src/*.test.ts")
    assert flat.match("src/a.test.ts")
    assert not flat.match("src/tools/a.test.ts")
    assert not flat.match("src/.hidden.test.ts")
    assert not flat.match("lib/src/a.test.ts")
    one_deep = _glob_regex("src/*/*.test.ts")
    assert one_deep.match("src/tools/a.test.ts")
    assert not one_deep.match("src/a.test.ts")
    assert not one_deep.match("src/tools/x/a.test.ts")
    recursive = _glob_regex("src/**/*.test.ts")
    assert recursive.match("src/a.test.ts")
    assert recursive.match("src/tools/x/a.test.ts")
    with pytest.raises(AssertionError):
        _glob_regex("src/{a,b}/*.test.ts")
