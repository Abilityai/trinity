"""Every CI job has a timeout, and pull-request runs cancel only each other (#5467).

The live consumer of these shapes is GitHub Actions, which this suite cannot
run. So the tests read the workflow files and evaluate the two concurrency
expressions for the events that matter:

  * Every job in every workflow carries `timeout-minutes`, except the one listed
    below with its reason. A job without one holds a runner for up to six hours
    when it hangs, and runners are this repo's bottleneck. A stale exception
    fails too.
  * In the workflows that cancel a pull request's older run, two pushes to one
    pull request share a group and cancel. Any other event gets a group of its
    own run, so a push to `dev`, a schedule or a dispatch on the same SHA is
    never cancelled and never waits. (A run cancelled on the dev tip now reads
    as a timeout in dev-ci-status, so a push run cancelled by concurrency
    would raise a false alarm.)
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WF = REPO / ".github" / "workflows"

# (workflow, job) -> why it has no timeout-minutes.
NO_TIMEOUT = {
    ("deploy-dev.yml", "notify-failure"): (
        "a diff to deploy-dev.yml is never a merge-train member and merges alone "
        "(merge-train rule); its timeout lands in its own PR"
    ),
}

# The workflows whose pull-request runs cancel each other (#5467).
PR_CANCELLING = [
    "backend-image-smoke.yml", "codeql.yml", "container-security.yml",
    "enterprise-docs-guard.yml", "frontend-build.yml", "helper-mcp-test.yml",
    "mcp-server-test.yml", "pg-migrations.yml", "requirements-structure-guard.yml",
    "schema-parity.yml", "screenshot-guard.yml", "secret-scan.yml",
]


def _workflows():
    return sorted(p for p in WF.glob("*.y*ml"))


def _eval(expr: str, ctx: dict):
    """Evaluate the small expression language these groups use: a dotted
    context path, a quoted literal, `==`, and `||`, inside `${{ }}`."""

    def term(t: str):
        t = t.strip()
        if "==" in t:
            a, b = t.split("==", 1)
            return term(a) == term(b)
        if t.startswith("'") and t.endswith("'"):
            return t[1:-1]
        return ctx.get(t)

    def expression(e: str):
        value = None
        for part in e.split("||"):
            value = term(part)
            if value:
                return value
        return value

    if not isinstance(expr, str):
        return expr
    out = re.sub(r"\$\{\{(.*?)\}\}", lambda m: str(expression(m.group(1))), expr)
    if out in ("True", "False") and expr.strip().startswith("${{") and expr.strip().endswith("}}"):
        return out == "True"
    return out


def _pr(number: int, run_id: int) -> dict:
    return {"github.event_name": "pull_request", "github.event.pull_request.number": number,
            "github.sha": "a" * 40, "github.ref": f"refs/pull/{number}/merge", "github.run_id": run_id}


def _event(name: str, run_id: int, sha: str = "b" * 40) -> dict:
    return {"github.event_name": name, "github.event.pull_request.number": None,
            "github.sha": sha, "github.ref": "refs/heads/dev", "github.run_id": run_id}


class TestEveryJobHasATimeout:
    def test_every_job_has_a_timeout(self):
        missing = []
        for path in _workflows():
            for name, job in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
                if "uses" in job:  # a reusable-workflow call cannot take timeout-minutes
                    continue
                if "timeout-minutes" not in job and (path.name, name) not in NO_TIMEOUT:
                    missing.append(f"{path.name}:{name}")
        assert not missing, f"jobs without timeout-minutes: {missing}"

    def test_the_exceptions_are_not_stale(self):
        for (wf, name), reason in NO_TIMEOUT.items():
            job = yaml.safe_load((WF / wf).read_text())["jobs"].get(name)
            assert job is not None and "timeout-minutes" not in job, (
                f"{wf}:{name} is listed without a timeout but has one or is gone; drop it from NO_TIMEOUT")

    def test_timeouts_are_positive_and_below_the_platform_cap(self):
        for path in _workflows():
            for name, job in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
                t = job.get("timeout-minutes")
                if t is None or isinstance(t, str):  # an expression is checked by Actions
                    continue
                assert 0 < t < 360, f"{path.name}:{name} timeout-minutes={t}"


@pytest.mark.parametrize("wf", PR_CANCELLING)
class TestPullRequestRunsCancelOnlyEachOther:
    def _conc(self, wf):
        conc = yaml.safe_load((WF / wf).read_text()).get("concurrency")
        assert conc, f"{wf} has no concurrency block"
        return conc

    def test_a_new_push_to_a_pull_request_cancels_its_older_run(self, wf):
        conc = self._conc(wf)
        g1, g2 = _eval(conc["group"], _pr(7, 100)), _eval(conc["group"], _pr(7, 101))
        assert g1 == g2, (g1, g2)
        assert _eval(conc["cancel-in-progress"], _pr(7, 101)) is True
        assert _eval(conc["group"], _pr(8, 102)) != g1, "two pull requests never share a group"

    @pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule"])
    def test_any_other_run_is_never_cancelled_and_never_waits(self, wf, event):
        conc = self._conc(wf)
        assert _eval(conc["cancel-in-progress"], _event(event, 200)) is False
        # Same SHA, two runs (a push and a dispatch, or two dispatches): two groups.
        a, b = _eval(conc["group"], _event("push", 200)), _eval(conc["group"], _event(event, 201))
        assert a != b, f"{wf}: a {event} run on a SHA that already has a push run would wait behind it"
