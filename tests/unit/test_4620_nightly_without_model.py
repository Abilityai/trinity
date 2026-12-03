"""The big nightly job runs without a model credential and leaves out what cannot pass there (#4620).

``dev-nightly.yml``'s live job reports ABSOLUTE failures, so a test that cannot
pass on the job's own stack is red every night. The job booted that stack with
the literal ``ANTHROPIC_API_KEY=placeholder``: a provider key that is present
and invalid. On such a stack every test that needs a real model turn fails, each
for a reason that is deliberate where it lives:

* a ``requires_model`` test fails at the provider preflight (#2889), which
  cannot skip, because a skip there would skip every dependent;
* a keyed journey runs and fails, because the journey gate (#2812) asks the
  instance whether it holds a credential and cannot see that the value is a
  placeholder.

Ten of the eleven red tests of the 2026-12-01 night were these two groups, six
and four. Nothing in this job can make them pass, so they held the alarm red
around the eleventh, which was a real defect.

Pinned here, for the live job only:

* its stack boots with NO provider credential, the shape ``journey-smoke.yml``
  already uses, so a keyed journey skips with its own audited reason
  (``test_2812_journey_model_gate.py`` owns that behaviour);
* its selection leaves out ``requires_model``. The expression is evaluated by
  pytest's own parser, not compared as text.

Both groups belong to a job that holds a real credential.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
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


def _env_file_the_step_boots_from() -> str:
    run = _suite_step()["run"]
    assert "cp .env.example .env" in run, "the step starts from .env.example"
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


def test_the_live_job_hands_no_provider_credential_to_the_test_process():
    names = set(re.findall(r"[A-Z][A-Z0-9_]+", _provider_credential_pattern().pattern))
    assert names, "no credential names were read out of start.sh's pattern"
    scopes = {
        "the workflow": _workflow().get("env") or {},
        "the live job": _live_job().get("env") or {},
        "the suite step": _suite_step().get("env") or {},
    }
    named = {scope: sorted(names & set(env)) for scope, env in scopes.items() if names & set(env)}
    assert not named, f"a provider credential is named in the environment of {named}"
