"""The backend image installs its pins from a manifest Dependabot reads
(abilityai/trinity-enterprise#1124).

``docker/backend/Dockerfile`` used to install ~60 exact pins from one inline
``RUN pip install`` list. GitHub's dependency graph and Dependabot read
requirement files, never Dockerfile ``RUN`` lines, so none of those pins ever
raised an advisory alert or a bump PR, and the published image carried Critical
and High advisories while the Security tab stayed clean. The pins now live in
``src/backend/requirements.txt``, which the existing ``pip`` entry for
``/src/backend`` in ``.github/dependabot.yml`` reads, and the Dockerfile
installs that file and nothing else.

What this file pins:

1. The Dockerfile's only ``pip install`` is ``-r`` on the copied manifest: no
   package is named in a ``RUN`` line, and no second install exists.
2. Every manifest line is an exact ``name==version`` pin, except the listed
   exceptions, and no line carries a trailing comment (the other guards read
   every word of an uncommented line as a declaration).
3. Dependabot reads the manifest's directory, and its groups keep each coupled
   set in one PR and out of the general group.
4. The security bumps are not reverted (a regression floor; Dependabot tracks
   new advisories, this does not).
5. The packages pinned exactly in both the image and the test requirements are
   equal in both, and equal to what runs here.
6. Each advisory left open has its reason recorded above its pin.
7. python-multipart >= 0.0.30 no longer splits a form field at a raw ``;``,
   which the two login routes read through ``OAuth2PasswordRequestForm``; and
   it no longer reads a part named only by ``filename*=`` as a file, while a
   ``filename=`` part is still one.
8. Every image pin satisfies the test requirements' bounds on the same package,
   so CI never tests a version the image does not ship.
9. The payments set stays inside payments-py's own requirements.
10. A change to the manifest alone still runs the required check that builds
    and boots the image (``verify-non-root`` in container-security.yml).

Static except checks 5 (installed half), 7, 8 and 9, which need packages CI
installs from ``tests/requirements-test.txt`` and skip when they are absent.
"""

from __future__ import annotations

import fnmatch
import importlib.metadata as md
import importlib.util
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "docker" / "backend" / "Dockerfile"
IMAGE_MANIFEST = REPO / "src" / "backend" / "requirements.txt"
TEST_REQUIREMENTS = REPO / "tests" / "requirements-test.txt"
DEPENDABOT = REPO / ".github" / "dependabot.yml"
AUTH_ROUTER = REPO / "src" / "backend" / "routers" / "auth.py"
CONTAINER_SECURITY = REPO / ".github" / "workflows" / "container-security.yml"

#: Manifest lines that are deliberately not ``name==version``: the shape each
#: line must keep, and why. Matched by shape, not by name alone, so a bare
#: ``pydantic`` (any version at all) does not pass as the listed range.
ALLOWED_NON_EXACT = {
    "pydantic": (
        r"pydantic(\[email\])?>=\d+(\.\d+)*,<\d+",
        "a range since before #1124; moving it to an exact pin is a separate change",
    ),
    "audioop-lts": (
        r'audioop-lts; python_version >= "3\.13"',
        "an environment-marker line (Python >= 3.13 only), unversioned as before",
    ),
}

#: Regression floor for the bumps that cleared advisories. A pin below its floor
#: brings those advisories back. Each row names the advisories it stands for.
ADVISORY_FLOORS = {
    "python-multipart": (
        "0.0.31",
        (
            "GHSA-wp53-j4wj-2cfg",
            "GHSA-pp6c-gr5w-3c5g",
            "GHSA-5rvq-cxj2-64vf",
            "GHSA-mj87-hwqh-73pj",
            "GHSA-v9pg-7xvm-68hf",
        ),
    ),
    "aiohttp": (
        "3.14.4",
        (
            "GHSA-24c4-3p7v-29cm",
            "GHSA-28qf-cpwq-vmc2",
            "GHSA-2g87-pp6c-29x5",
            "GHSA-3rp8-rxj8-mvjw",
            "GHSA-5rmc-48h2-hvcm",
            "GHSA-5wr8-gcqf-gqf3",
            "GHSA-9xw5-w5jj-pvcg",
            "GHSA-h4cc-hm5h-fmm9",
            "GHSA-jm3w-gw2p-xjfj",
            "GHSA-pw86-h8fm-j323",
            "GHSA-xgw8-8ccx-rmqh",
        ),
    ),
    "cryptography": (
        "50.0.0",
        (
            "GHSA-537c-gmf6-5ccf",
            "GHSA-r6ph-v2qm-q3c2",
            "GHSA-jwv3-5hgf-82ww",
            "GHSA-g6cj-pr64-35w5",
        ),
    ),
    "Pillow": ("13.0.0", ("the 11.x and 12.x decoder advisories",)),
    "pyjwt": ("2.15.0", ("GHSA-42vr-xj54-vc7v", "GHSA-x33g-cr3x-6449")),
}

#: Pinned exactly in both the image manifest and tests/requirements-test.txt.
#: cryptography and grpcio are here because CI's `import main` is the amd64
#: proof that the image's pair loads together; python-multipart because its
#: behaviour is tested; openpyxl and reportlab because the report
#: builders are exercised for real. (pyjwt, the payments set and the
#: retrieval-memory set have their own parity tests.)
PARITY_EXACT = (
    "cryptography",
    "grpcio",
    "python-multipart",
    "openpyxl",
    "reportlab",
)

#: Advisories left open, by package. The id must appear in the comment block
#: directly above the pin, which says why it cannot be cleared here.
RECORDED_REASONS = {
    "python-socketio": "GHSA-5w7q-77mv-v69f",
}

#: Bumped one at a time: the test requirements cap them, so a group bump would
#: go red and hold every other package in the group with it.
SINGLE_PACKAGE_PRS = ("fastapi", "sqlalchemy", "apscheduler")

_EXACT_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9,._-]+\])?==([0-9][0-9A-Za-z.+!-]*)$"
)
_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _manifest_lines() -> list[str]:
    """Uncommented, non-blank manifest lines, stripped.

    Whole-line comments are dropped, so a comment that names a package never
    counts as its declaration (the #1891 / #1823 lesson).
    """
    return [
        line.strip()
        for line in IMAGE_MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _manifest_pins() -> dict[str, str]:
    """canonical name -> exact version, for every ``==`` line."""
    pins = {}
    for line in _manifest_lines():
        match = _EXACT_RE.match(line)
        if match:
            pins[_canon(match.group(1))] = match.group(3)
    return pins


def _manifest_pin(package: str) -> str | None:
    return _manifest_pins().get(_canon(package))


def _requirements_pin(package: str) -> str | None:
    """The exact pin of ``package`` in tests/requirements-test.txt, if any."""
    for raw in TEST_REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        match = _EXACT_RE.match(line)
        if match and _canon(match.group(1)) == _canon(package):
            return match.group(3)
    return None


def _version_tuple(version: str) -> tuple:
    try:
        from packaging.version import Version

        return (Version(version),)
    except ImportError:
        return tuple(int(part) for part in re.findall(r"\d+", version))


def _dockerfile_instructions() -> list[str]:
    """Dockerfile instructions with continuations joined and comments dropped.

    Docker strips whole-line comments inside a continued instruction too, so a
    commented-out package in the middle of a `RUN` is not an install.
    """
    instructions: list[str] = []
    current: list[str] = []
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        if raw.lstrip().startswith("#"):
            continue
        if not raw.strip() and not current:
            continue
        line = raw.rstrip()
        if line.endswith("\\"):
            current.append(line[:-1].strip())
            continue
        current.append(line.strip())
        instructions.append(" ".join(part for part in current if part))
        current = []
    if current:
        instructions.append(" ".join(part for part in current if part))
    return instructions


def _backend_pip_entry() -> dict:
    config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    manifest_dir = "/" + IMAGE_MANIFEST.parent.relative_to(REPO).as_posix()
    entries = [
        entry
        for entry in config["updates"]
        if entry.get("package-ecosystem") == "pip"
        and entry.get("directory") == manifest_dir
    ]
    assert len(entries) == 1, (
        f"expected exactly one `pip` entry with directory {manifest_dir} in .github/dependabot.yml, "
        f"found {len(entries)}: Dependabot would not read the image manifest"
    )
    return entries[0]


def _security_pip_entries() -> list[dict]:
    """The security-only pip entries: no target-branch, version updates off."""
    config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    return [
        entry
        for entry in config["updates"]
        if entry.get("package-ecosystem") == "pip"
        and "target-branch" not in entry
        and entry.get("open-pull-requests-limit") == 0
    ]


def _dirs(entry: dict) -> list[str]:
    return list(entry.get("directories") or [entry.get("directory")])


def _payments_transitive_pins() -> tuple[str, ...]:
    path = Path(__file__).with_name("test_ent679_payments_pin_parity.py")
    spec = importlib.util.spec_from_file_location(
        "_ent679_pin_parity_for_ent1124", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.TRANSITIVE_PINS)


# ---------------------------------------------------------------------------
# 1. The Dockerfile installs the manifest and nothing else
# ---------------------------------------------------------------------------


def test_the_dockerfile_installs_only_the_manifest():
    instructions = _dockerfile_instructions()
    copies = [
        (index, instr.split())
        for index, instr in enumerate(instructions)
        if instr.split()[0].upper() == "COPY"
        and any(
            Path(word).as_posix().endswith("src/backend/requirements.txt")
            for word in instr.split()[1:-1]
        )
    ]
    assert (
        len(copies) == 1
    ), "docker/backend/Dockerfile must COPY src/backend/requirements.txt exactly once"
    copy_index, copy_words = copies[0]
    destination = copy_words[-1]

    installs = [
        (index, instr)
        for index, instr in enumerate(instructions)
        if instr.split()[0].upper() == "RUN"
        and re.search(r"\b(pip3?|pipx|uv)\b.*\binstall\b", instr)
    ]
    assert len(installs) == 1, (
        f"docker/backend/Dockerfile must have exactly one pip install, found {len(installs)}: "
        f"{[instr for _, instr in installs]}. Pins belong in src/backend/requirements.txt, where "
        "Dependabot reads them."
    )
    run_index, run = installs[0]
    assert run_index > copy_index, "the manifest must be copied before it is installed"

    words = run.split()[1:]
    assert "-r" in words, f"the pip install must read the manifest with -r: {run}"
    requirement_file = words[words.index("-r") + 1]
    assert (
        requirement_file == destination
    ), f"the pip install reads {requirement_file}, but the manifest is copied to {destination}"
    leftover = [
        word
        for i, word in enumerate(words)
        if word not in {"pip", "pip3", "install"}
        and not word.startswith("-")
        and not (i > 0 and words[i - 1] == "-r")
    ]
    assert leftover == [], (
        f"the Dockerfile's pip install names packages directly: {leftover}. Move them to "
        "src/backend/requirements.txt; Dependabot cannot see a pin in a RUN line."
    )


# ---------------------------------------------------------------------------
# 2. Every manifest line is an exact pin, with no trailing comment
# ---------------------------------------------------------------------------


def test_every_manifest_line_is_an_exact_pin_with_no_trailing_comment():
    lines = _manifest_lines()
    assert lines, "src/backend/requirements.txt declares nothing"
    trailing = [line for line in lines if "#" in line]
    assert trailing == [], (
        f"comments must sit on their own line, never after a pin: {trailing}. The other "
        "guards read every word of an uncommented line as a declaration."
    )
    names = [_canon(m.group(1)) for line in lines if (m := _NAME_RE.match(line))]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == [], (
        f"declared on more than one line: {duplicates}. pip refuses a conflicting pair only at "
        "image build, and the other checks read just one of the lines"
    )
    non_exact = []
    seen_exceptions = set()
    for line in lines:
        if _EXACT_RE.match(line):
            continue
        name = _NAME_RE.match(line)
        canonical = _canon(name.group(1)) if name else line
        allowed = {_canon(key): shape for key, (shape, _) in ALLOWED_NON_EXACT.items()}
        if canonical in allowed and re.fullmatch(allowed[canonical], line):
            seen_exceptions.add(canonical)
            continue
        non_exact.append(line)
    assert (
        non_exact == []
    ), f"not exact `name==version` pins and not in ALLOWED_NON_EXACT's shape: {non_exact}"
    stale = {_canon(key) for key in ALLOWED_NON_EXACT} - seen_exceptions
    assert (
        not stale
    ), f"ALLOWED_NON_EXACT lists lines the manifest no longer has: {sorted(stale)}"


# ---------------------------------------------------------------------------
# 3. Dependabot reads the manifest, and coupled sets move together
# ---------------------------------------------------------------------------


def test_dependabot_reads_the_manifest_and_groups_the_coupled_sets():
    entry = _backend_pip_entry()
    groups = entry.get("groups") or {}
    patterns = {
        name: set(group.get("patterns") or []) for name, group in groups.items()
    }

    together = [
        name for name, pats in patterns.items() if {"cryptography", "grpcio"} <= pats
    ]
    assert len(together) == 1, (
        "cryptography and grpcio must be in the patterns of one group: they move together "
        "(see the comment above them in src/backend/requirements.txt)"
    )

    payments = patterns.get("payments", set())
    missing = sorted({"payments-py", *_payments_transitive_pins()} - payments)
    assert (
        not missing
    ), f"the payments group is missing part of payments-py's set: {missing}"

    general = groups.get("patch-and-minor") or {}
    excluded = set(general.get("exclude-patterns") or [])
    grouped = set().union(
        *(pats for name, pats in patterns.items() if name != "patch-and-minor")
    )
    leaked = sorted((grouped | set(SINGLE_PACKAGE_PRS)) - excluded)
    assert not leaked, (
        f"patch-and-minor does not exclude {leaked}: a coupled set or a capped package would "
        "be bumped in the general group, and one red bump would hold every other bump"
    )

    # A package pinned exactly in tests/requirements-test.txt too can only be
    # bumped with a hand edit there, so its bump PR is red until then. Tied to
    # the files themselves, not to the group list above: dropping a group and
    # its exclusions together must not pass.
    excluded_canon = {_canon(name) for name in excluded}
    exact_in_ci = sorted(
        name
        for name in _manifest_pins()
        if _requirements_pin(name) is not None and name not in excluded_canon
    )
    assert not exact_in_ci, (
        f"patch-and-minor does not exclude {exact_in_ci}, which tests/requirements-test.txt "
        "pins exactly: their bump is red until the test file is edited by hand, and in the "
        "general group it would hold every other bump"
    )

    outside = sorted(
        rule["dependency-name"]
        for rule in entry.get("ignore") or []
        if rule["dependency-name"] not in payments
    )
    assert not outside, (
        f"ignore rules may only hold the payments set inside payments-py's own bounds; "
        f"these are outside it: {outside}"
    )


def test_the_security_group_excludes_what_the_version_group_excludes():
    """Security updates open against main and ignore the backend entry's groups
    (they set target-branch), so the security-only entry has its own group, and
    a coupled set inside it would turn the grouped PR red and hold every other
    pip security fix with it (#5185: opentelemetry-api alone could not install).
    """
    backend = _backend_pip_entry()
    manifest_dir = backend["directory"]
    covering = [e for e in _security_pip_entries() if manifest_dir in _dirs(e)]
    assert len(covering) == 1, (
        f"expected exactly one security-only pip entry (no target-branch, "
        f"open-pull-requests-limit: 0) covering {manifest_dir}, found {len(covering)}"
    )
    entry = covering[0]
    assert "/docker/scheduler" in _dirs(entry), (
        "the backend's security entry must cover /docker/scheduler: its APScheduler pin "
        "has to equal the backend's, so a fix to one is read beside the other"
    )
    assert "/docker/base-image" not in _dirs(entry), (
        "the agent image is kept apart from the backend's security PR, as on the "
        "version-update side"
    )
    groups = [
        g for g in (entry.get("groups") or {}).values()
        if g.get("applies-to") == "security-updates"
    ]
    assert len(groups) == 1, "the backend's security entry needs one security-updates group"
    excluded = groups[0].get("exclude-patterns") or []

    coupled = {
        _canon(p)
        for name, g in (backend.get("groups") or {}).items()
        if name != "patch-and-minor"
        for p in g.get("patterns") or []
    }
    coupled |= {_canon(p) for p in SINGLE_PACKAGE_PRS}
    coupled |= {n for n in _manifest_pins() if _requirements_pin(n) is not None}
    loose = sorted(
        n for n in coupled
        if not any(fnmatch.fnmatch(n, _canon(p)) for p in excluded)
    )
    assert not loose, (
        f"the pip security group does not exclude {loose}: each cannot move one package "
        "at a time, and inside the grouped PR it would hold every other security fix red"
    )


# ---------------------------------------------------------------------------
# 4. The security bumps stay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package", sorted(ADVISORY_FLOORS))
def test_security_bump_is_not_reverted(package):
    floor, advisories = ADVISORY_FLOORS[package]
    pin = _manifest_pin(package)
    assert (
        pin is not None
    ), f"{package} is not pinned exactly in src/backend/requirements.txt"
    assert _version_tuple(pin) >= _version_tuple(
        floor
    ), f"{package}=={pin} is below {floor}, which reopens {', '.join(advisories)}"


# ---------------------------------------------------------------------------
# 5. Exact in both files, equal, and what runs here
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package", PARITY_EXACT)
def test_parity_pin_is_exact_and_equal_in_the_image_and_in_ci(package):
    image = _manifest_pin(package)
    ci = _requirements_pin(package)
    assert (
        image is not None
    ), f"{package} is not pinned exactly in src/backend/requirements.txt"
    assert (
        ci is not None
    ), f"{package} is not pinned exactly in tests/requirements-test.txt"
    assert image == ci, (
        f"{package}: the image pins {image}, CI pins {ci}. Bump both files together, or CI "
        "tests a version production does not ship."
    )
    try:
        installed = md.version(package)
    except md.PackageNotFoundError:
        pytest.skip(
            f"{package} is not installed here; the image/CI pin parity above still held"
        )
    assert installed == image, f"{package}: installed {installed}, pinned {image}"


# ---------------------------------------------------------------------------
# 6. Each advisory left open has its reason above its pin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package", sorted(RECORDED_REASONS))
def test_open_advisory_has_its_reason_recorded_above_the_pin(package):
    advisory = RECORDED_REASONS[package]
    lines = IMAGE_MANIFEST.read_text(encoding="utf-8").splitlines()
    pin_index = next(
        (
            i
            for i, line in enumerate(lines)
            if not line.lstrip().startswith("#")
            and (m := _NAME_RE.match(line.strip()))
            and _canon(m.group(1)) == _canon(package)
        ),
        None,
    )
    assert pin_index is not None, (
        f"{package} is no longer in src/backend/requirements.txt: delete its RECORDED_REASONS "
        "entry along with the pin"
    )
    block = []
    for line in reversed(lines[:pin_index]):
        if not line.lstrip().startswith("#"):
            break
        block.append(line)
    assert advisory in "\n".join(block), (
        f"{package} carries {advisory} with no recorded reason: the comment directly above its "
        "pin must name the advisory and say why it stays open"
    )


# ---------------------------------------------------------------------------
# 7. Behaviour: a raw `;` no longer splits a login form field
# ---------------------------------------------------------------------------


def test_a_raw_semicolon_does_not_split_a_login_form_field():
    """python-multipart 0.0.30 stopped treating `;` as a field separator in
    urlencoded bodies. The body is posted raw (`content=`): `data=` would
    percent-encode the `;` and pass on the old parser too. The import is the
    package's own name: `multipart` is a legacy shim, and a release that drops
    it would turn this test into a silent skip."""
    pytest.importorskip("python_multipart")
    from fastapi import Depends, FastAPI
    from fastapi.security import OAuth2PasswordRequestForm
    from fastapi.testclient import TestClient

    source = AUTH_ROUTER.read_text(encoding="utf-8")
    assert source.count("OAuth2PasswordRequestForm = Depends()") == 2, (
        "routers/auth.py no longer reads the login form at exactly two routes (/token and "
        "/api/token); re-check which doors this behaviour covers"
    )

    app = FastAPI()

    @app.post("/token")
    # The same dependency the two routes declare. Named explicitly, because this
    # module's `from __future__ import annotations` leaves a local annotation
    # unresolvable for FastAPI.
    async def token(form_data=Depends(OAuth2PasswordRequestForm)):
        return {"username": form_data.username, "password": form_data.password}

    response = TestClient(app).post(
        "/token",
        content=b"username=alice&password=a%3Bb;c=d",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"username": "alice", "password": "a;b;c=d"}


def test_only_a_filename_star_part_stops_being_a_file_upload():
    """python-multipart 0.0.30 also stopped reading RFC 2231/5987 extended
    parameters, so a part named only by `filename*=` is now a plain form field
    and an `UploadFile = File(...)` endpoint answers 422 for it. A `filename=`
    part, which browsers, curl and httpx send, is still a file, including a
    non-ASCII name. The manifest's comment above the pin says both."""
    pytest.importorskip("python_multipart")
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    # Starlette's own form parser, which FastAPI's File/Form parameters use.
    async def upload(request):
        part = (await request.form()).get("file")
        return JSONResponse(
            {"kind": type(part).__name__, "filename": getattr(part, "filename", None)}
        )

    app = Starlette(routes=[Route("/upload", upload, methods=["POST"])])

    def post(disposition: bytes) -> dict:
        body = (
            b"--B\r\nContent-Disposition: form-data; name=\"file\"; "
            + disposition
            + b"\r\nContent-Type: image/png\r\n\r\nPNG\r\n--B--\r\n"
        )
        response = TestClient(app).post(
            "/upload",
            content=body,
            headers={"content-type": "multipart/form-data; boundary=B"},
        )
        assert response.status_code == 200, response.text
        return response.json()

    assert post('filename="r\xc3\xa9.png"'.encode("latin-1")) == {
        "kind": "UploadFile",
        "filename": "r\u00e9.png",
    }
    assert post(b"filename*=UTF-8''r%C3%A9.png") == {"kind": "str", "filename": None}


# ---------------------------------------------------------------------------
# 8. CI's bounds admit every image pin
# ---------------------------------------------------------------------------


def test_every_image_pin_satisfies_the_test_requirements():
    requirements = pytest.importorskip(
        "packaging.requirements", reason="needs `packaging`"
    )
    pins = _manifest_pins()
    violations = []
    for raw in TEST_REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        req = requirements.Requirement(line)
        version = pins.get(_canon(req.name))
        if version is not None and not req.specifier.contains(
            version, prereleases=True
        ):
            violations.append(
                f"{req.name}=={version} (tests/requirements-test.txt: {line})"
            )
    assert violations == [], (
        "the image pins versions the test requirements exclude, so CI would test a different "
        "version than production ships: " + "; ".join(violations)
    )


# ---------------------------------------------------------------------------
# 9. The payments set stays inside payments-py's own bounds
# ---------------------------------------------------------------------------


def test_payments_group_stays_inside_payments_py_requirements():
    requirements = pytest.importorskip(
        "packaging.requirements", reason="needs `packaging`"
    )
    try:
        declared = md.requires("payments-py") or []
    except md.PackageNotFoundError:
        pytest.skip("payments-py is not installed here")
    group = {
        _canon(name) for name in _backend_pip_entry()["groups"]["payments"]["patterns"]
    }
    pins = _manifest_pins()
    violations = []
    for raw in declared:
        if "extra ==" in raw:
            continue
        req = requirements.Requirement(raw)
        name = _canon(req.name)
        if name not in group:
            continue
        version = pins.get(name)
        if version is None:
            violations.append(
                f"{req.name} is not pinned exactly in src/backend/requirements.txt"
            )
        elif not req.specifier.contains(version, prereleases=True):
            violations.append(
                f"{req.name}=={version} is outside payments-py's {req.specifier}"
            )
    assert violations == [], (
        "payments-py could not be installed next to these pins (pip would refuse at image "
        "build): " + "; ".join(violations)
    )


# ---------------------------------------------------------------------------
# 10. A manifest-only change still builds and boots the image
# ---------------------------------------------------------------------------


def test_a_manifest_only_change_runs_the_required_image_boot():
    """`verify-non-root` is a required check on `dev` and the only required one
    that builds and boots the backend image. On a PR it runs the boot only when
    a changed path matches its filter. Every pin change used to edit the
    Dockerfile, which the filter matched; a Dependabot bump now edits only the
    manifest, so the manifest must match too, or the bump merges unbuilt."""
    workflow = yaml.safe_load(CONTAINER_SECURITY.read_text(encoding="utf-8"))
    manifest = IMAGE_MANIFEST.relative_to(REPO).as_posix()

    # PyYAML reads the bare `on:` key as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert manifest in triggers["push"]["paths"], (
        f"container-security.yml's push.paths does not list {manifest}: a pin change pushed "
        "to dev would not rebuild the image"
    )

    steps = workflow["jobs"]["verify-non-root"]["steps"]
    detect = next(step for step in steps if step.get("id") == "changes")
    filters = re.findall(r"grep -qE '([^']+)'", detect["run"])
    assert len(filters) == 1, (
        "the change-detection step no longer has exactly one `grep -qE '<regex>'` filter; "
        "re-check how it decides whether the image boot runs"
    )
    # The filter is a POSIX ERE; this one uses no syntax Python reads differently.
    assert re.search(filters[0], manifest), (
        f"verify-non-root's change filter does not match {manifest}, so a PR that changes only "
        "the image's pins self-skips the required image build and boot"
    )
    assert not re.search(filters[0], "src/backend/main.py"), (
        "the change filter now matches all of src/backend/: only the manifest changes the image's "
        "installed packages"
    )
