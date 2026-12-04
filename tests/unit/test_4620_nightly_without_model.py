"""The big nightly job runs without a model credential and leaves out what cannot pass there (#4620).

``dev-nightly.yml``'s live job reports ABSOLUTE failures, so a test that cannot
pass on the job's own stack is red every night. The job booted that stack with
the literal ``ANTHROPIC_API_KEY=placeholder``: a provider key that is present
and invalid. No model turn can succeed on such a stack, and two groups of tests
were red on it every night, each for a reason that is deliberate where it lives:

* a ``requires_model`` test fails as soon as its turn does, and the provider
  preflight (#2889) then fails every later one of the session. With no
  credential at all the preflight fails each of them up front. It cannot skip,
  because a skip there would skip every dependent. So this group cannot pass on
  either stack;
* a keyed journey runs and fails, because the journey gate (#2812) asks the
  instance whether it holds a credential and cannot see that the value is a
  placeholder. With no credential it skips with its audited reason.

Ten of the eleven red tests of the 2026-12-01 night were these two groups, six
and four. Nothing in this job can make them pass, so they held the alarm red
around the eleventh, which was a real defect.

Pinned here, for the live job only:

* its stack boots with NO provider credential, the shape ``journey-smoke.yml``
  already uses, so a keyed journey skips with its own audited reason
  (``test_2812_journey_model_gate.py`` owns that behaviour). No provider
  credential is named anywhere in the job, however it would be spelled;
* its selection leaves out ``requires_model``. The expression is evaluated by
  pytest's own parser, not compared as text.

Both groups need a job that holds a real credential. That job does not exist
yet (#3373); until it does, neither group has a nightly verdict on ``dev``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

# pytest's own marker-expression parser. The module is private and is used on
# purpose: the other choice is a second parser that can disagree with the one
# the job runs. If this import breaks after a pytest upgrade, the import needs
# updating; the workflow did not change.
from _pytest.mark.expression import Expression

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "dev-nightly.yml"
START_SH = REPO / "scripts" / "deploy" / "start.sh"
ENV_EXAMPLE = REPO / ".env.example"
ROOT_CONFTEST = REPO / "tests" / "conftest.py"

LIVE_JOB = "integration"
MODEL_MARKER = "requires_model"

#: ``echo "NAME=value" >> .env`` — how the step adds to the file it boots from.
_APPENDS_TO_ENV = re.compile(
    r'^\s*echo\s+"([A-Za-z_][A-Za-z0-9_]*)=([^"]*)"\s*>>\s*\.env\s*$', re.M
)


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _live_job() -> dict:
    return _workflow()["jobs"][LIVE_JOB]


def _suite_step() -> dict:
    steps = [s for s in _live_job()["steps"] if "python -m pytest" in str(s.get("run", ""))]
    assert len(steps) == 1, "the live job runs pytest in exactly one step"
    return steps[0]


def _selection() -> str:
    found = re.findall(r'python -m pytest\b[^\n]*?\s-m\s+"([^"]+)"', _suite_step()["run"])
    assert len(found) == 1, f"one -m expression on the live job's pytest line, found {found}"
    return found[0]


def _runs_a_test_marked(markers: set) -> bool:
    """Would the live job run a test that carries exactly these markers? pytest decides."""
    return Expression.compile(_selection()).evaluate(lambda name, /, **kwargs: name in markers)


def _provider_credential_pattern() -> re.Pattern:
    """``start.sh``'s own definition of "this .env names a model credential" (#39)."""
    found = re.findall(r"grep -qE '(\^\([A-Z0-9_|]+\)=\.\+)' \.env", START_SH.read_text())
    assert len(found) == 1, "start.sh's model-key check was not found; this test reads its pattern"
    return re.compile(found[0], re.M)


def _provider_credential_names() -> set:
    names = set(re.findall(r"[A-Z][A-Z0-9_]+", _provider_credential_pattern().pattern))
    assert names, "no credential names were read out of start.sh's pattern"
    return names


def _env_file_the_step_boots_from() -> str:
    run = _suite_step()["run"]
    assert "cp .env.example .env" in run, "the step starts from .env.example"
    # Fail closed on a spelling this reading does not understand: every line of
    # the step that touches .env is the copy or an append of the one known form.
    unread = [
        line.strip()
        for line in run.splitlines()
        if re.search(r"(?<![\w.-])\.env(?![\w.-])", line)
        and line.strip() != "cp .env.example .env"
        and not _APPENDS_TO_ENV.match(line)
    ]
    assert not unread, f"the step touches .env in a way this test cannot read: {unread}"
    lines = [ENV_EXAMPLE.read_text().rstrip("\n")]
    # A value the shell fills in at run time (``$NAME``) is kept as written: it
    # is non-empty text, which is what a line that names a credential must be
    # read as here.
    lines += [f"{name}={value}" for name, value in _APPENDS_TO_ENV.findall(run)]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    "markers",
    [{MODEL_MARKER}, {MODEL_MARKER, "requires_agent"}, {MODEL_MARKER, "journey"}],
    ids=["alone", "with-requires_agent", "with-journey"],
)
def test_the_live_job_leaves_out_a_test_that_needs_a_model(markers):
    assert not _runs_a_test_marked(markers), (
        f"the live job's selection {_selection()!r} runs a test marked {sorted(markers)}; "
        "its stack holds no model credential, so that test fails every night"
    )


@pytest.mark.parametrize(
    "markers",
    [set(), {"journey"}, {"requires_agent"}, {"requires_postgres"}, {"integration"}],
    ids=["unmarked", "journey", "requires_agent", "requires_postgres", "integration"],
)
def test_the_live_job_still_runs_everything_else(markers):
    assert _runs_a_test_marked(markers), (
        f"the live job's selection {_selection()!r} no longer runs a test marked {sorted(markers)}"
    )


def test_the_live_job_still_leaves_out_the_slow_tier():
    assert not _runs_a_test_marked({"slow"})


def test_the_marker_the_selection_leaves_out_is_the_one_the_preflight_keys_on():
    """A renamed marker would make the selection leave out nothing."""
    assert f'get_closest_marker("{MODEL_MARKER}")' in ROOT_CONFTEST.read_text()
    assert MODEL_MARKER in _selection()


def test_the_live_job_boots_its_stack_without_a_provider_credential():
    hit = _provider_credential_pattern().search(_env_file_the_step_boots_from())
    assert hit is None, (
        f"the live job's .env carries {hit.group(0)!r}. A credential that is present but cannot "
        "run a turn makes every keyed journey run and fail (#2812), and a real one does not "
        "belong in a job that uploads its logs: the model tests have a job of their own"
    )


def test_no_provider_credential_is_named_anywhere_in_the_live_job():
    """Not in an ``env:`` map and not in any step's shell text, under any spelling.

    The ``.env`` reading above understands one spelling. This test parses
    nothing: ``export NAME=...``, ``echo NAME=... >> "$GITHUB_ENV"``, an unquoted
    ``echo``, a ``secrets.NAME`` reference and a second step all name the
    credential, and the name is all it looks for. A YAML comment is not part of
    the parsed job. A comment inside a ``run:`` block is, so the names stay out
    of there as well.
    """
    scopes = {
        "the workflow's env": _workflow().get("env") or {},
        "the live job": _live_job(),
    }
    named = {}
    for scope, body in scopes.items():
        text = json.dumps(body, default=str)
        hits = sorted(name for name in _provider_credential_names() if name in text)
        if hits:
            named[scope] = hits
    assert not named, (
        f"a provider credential is named in {named}. The live job runs with none: a placeholder "
        "makes every keyed journey run and fail (#2812), and a real key needs a job of its own "
        "(#3373), not the one that uploads its stack logs"
    )
