"""dev-ci-status verdicts, executed (#5467 review, #5554, #5556).

These tests run the real "Wait for Tier 2" script, read out of
`.github/workflows/dev-ci-status.yml`, under bash. `gh`, `date` and `sleep` are
stubs on PATH: `gh` answers from a scripted timeline of workflow runs, `sleep`
advances a fake clock and `date +%s` reads it. Nothing in the workflow knows it
is under test.

Each test pins one case:

  * A cancelled run used to mean "superseded by a later push", always. Once a
    job has `timeout-minutes`, a hang ends `cancelled` too, so a hang on the dev
    tip was read as superseded. No status was written and no issue opened, and a
    red unit run on the same SHA was hidden as well. A cancelled run is
    superseded only when the SHA is no longer the dev tip.
  * A run that is cancelled before it reached a runner was replaced by a newer
    run in its concurrency group. It never hung, so that is no verdict either.
  * The old 65-minute deadline counted from the poller's start, including time a
    suite spent waiting for a runner. Twice on 2026-12-31 a unit run waited
    about an hour, ran 33-36 minutes and passed. The status stayed `error` and
    the P0 issue stayed open until someone re-ran the poller. A suite's
    budget now starts when its first job reaches a runner.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WF = REPO / ".github" / "workflows" / "dev-ci-status.yml"

SHA = "a" * 40
OTHER = "b" * 40
T0 = 1_800_000_000  # the fake clock's start, epoch seconds
TIME_SCALE = 15

REQUIRED = ["backend-unit-test.yml", "journey-smoke.yml", "frontend-e2e.yml",
            "deploy-dev.yml", "secret-scan.yml", "codeql.yml"]

# The gh stub is bash + one jq call so a 100-poll scenario runs in seconds. The
# scenario is a directory tree: <kind>/<key>/<offset>.json, and the file with the
# largest offset not in the future answers.
_GH_STUB = r"""#!/bin/bash
set -euo pipefail
path="$2"; expr="."
[ "${3:-}" = "--jq" ] && expr="$4"
now=$(( $(cat "$CLOCK_FILE") - T0 ))
echo "$now $path" >> "$GH_LOG"
pick() {  # pick <dir> <default-json>
  local best="" off
  if [ -d "$1" ]; then
    for f in "$1"/*.json; do
      off=$(basename "$f" .json)
      if [ "$off" -le "$now" ] && { [ -z "$best" ] || [ "$off" -gt "$(basename "$best" .json)" ]; }; then best="$f"; fi
    done
  fi
  if [ -n "$best" ]; then cat "$best"; else printf '%s' "$2"; fi
}
case "$path" in
  repos/o/r/git/ref/heads/dev) doc=$(pick "$SCENARIO/tip/dev" 'null'); doc="{\"object\":{\"sha\":$doc}}" ;;
  */actions/workflows/*) wf=${path#*/actions/workflows/}; wf=${wf%%/*}
    doc=$(pick "$SCENARIO/runs/$wf" '{"id":1,"status":"completed","conclusion":"success"}')
    doc="{\"workflow_runs\":[$doc]}"
    doc=$(jq -c '.workflow_runs |= map(select(. != null) | . + {event:"push"})' <<<"$doc") ;;
  */actions/runs/*/jobs*) rid=${path#*/actions/runs/}; rid=${rid%%/*}
    doc="{\"jobs\":$(pick "$SCENARIO/jobs/$rid" '[]')}" ;;
  *) echo "gh stub: unexpected path $path" >&2; exit 2 ;;
esac
jq -r "$expr" <<<"$doc"
"""


def _wait_script() -> str:
    doc = yaml.safe_load(WF.read_text())
    for step in doc["jobs"]["status"]["steps"]:
        if step.get("name") == "Wait for Tier 2":
            return step["run"]
    raise AssertionError("no 'Wait for Tier 2' step in dev-ci-status.yml")


def _iso(offset: int) -> str:
    out = subprocess.run(["date", "-u", "-d", f"@{T0 + offset}", "+%Y-%m-%dT%H:%M:%SZ"],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run(tmp_path: Path, *, runs: dict, jobs: dict | None = None, tip=None, max_sleeps: int = 40):
    """Run the wait step; return (outputs dict, stdout+stderr, exit code)."""
    real_date = shutil.which("date")
    real_jq = shutil.which("jq")
    if not real_date or not real_jq:
        pytest.skip("needs date and jq")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    clock = tmp_path / "clock"
    clock.write_text(str(T0))
    scenario = tmp_path / "scenario"
    def _timeline(kind, key, timeline):
        d = scenario / kind / key
        d.mkdir(parents=True)
        for off, val in timeline:
            (d / f"{off}.json").write_text(json.dumps(val))
    _timeline("tip", "dev", tip if tip is not None else [[0, SHA]])
    for wf, tl in runs.items():
        _timeline("runs", wf, tl)
    for rid, tl in (jobs or {}).items():
        _timeline("jobs", rid, tl)
    _exe(bindir / "gh", _GH_STUB)
    # jq costs ~40 ms a start and the script calls it several times per workflow
    # per poll; the same (filter, input) pairs repeat every poll, so cache them.
    cache = tmp_path / "jqcache"
    cache.mkdir()
    _exe(bindir / "jq", f"""#!/bin/bash
in=$(cat)
key=$(printf '%s\\0' "$@" "$in" | sha1sum | cut -c1-40)
if [ -f "{cache}/$key" ]; then cat "{cache}/$key"; exit 0; fi
out=$(printf '%s' "$in" | {real_jq} "$@") || exit $?
printf '%s\\n' "$out" | tee "{cache}/$key"
""")
    _exe(bindir / "date", f'#!/bin/bash\nif [ "$*" = "+%s" ]; then cat "$CLOCK_FILE"; else exec {real_date} "$@"; fi\n')
    # sleep advances the fake clock TIME_SCALE times what it was asked for, so one
    # 60 s poll is 15 fake minutes and a two-hour scenario is a handful of polls.
    # A runaway loop is cut off after max_sleeps.
    _exe(bindir / "sleep", f'#!/bin/bash\nn=$(cat "$CLOCK_FILE"); echo $(( n + $1 * {TIME_SCALE} )) > "$CLOCK_FILE"\n'
         f'c=$(( $(cat "$SLEEPS" 2>/dev/null || echo 0) + 1 )); echo $c > "$SLEEPS"; [ $c -lt {max_sleeps} ] || {{ echo "runaway loop" >&2; exit 97; }}\n')
    out_file = tmp_path / "out"
    out_file.write_text("")
    script = tmp_path / "wait.sh"
    script.write_text(_wait_script())
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "CLOCK_FILE": str(clock),
        "SLEEPS": str(tmp_path / "sleeps"),
        "SCENARIO": str(scenario),
        "GH_LOG": str(tmp_path / "gh.log"),
        "GITHUB_OUTPUT": str(out_file),
        "GH_TOKEN": "x",
        "T0": str(T0),
        "REPO": "o/r",
        "SHA": SHA,
    }
    proc = subprocess.run(["bash", "-eo", "pipefail", str(script)], env=env,
                          capture_output=True, text=True, timeout=60)
    outputs = {}
    for line in out_file.read_text().splitlines():
        k, _, v = line.partition("=")
        outputs[k] = v
    return outputs, proc.stdout + proc.stderr, proc.returncode


def _done(conclusion: str, rid: int = 1):
    return [[0, {"id": rid, "status": "completed", "conclusion": conclusion}]]


def _ran_job(started_offset: int, runner: str = "GitHub Actions 7", status: str = "completed",
             name: str = "job"):
    return {"name": name, "status": status, "runner_name": runner,
            "started_at": _iso(started_offset)}


def _queued_job(name: str = "job"):
    return {"name": name, "status": "queued", "runner_name": None, "started_at": None}


class TestCancelledRunOnTheDevTip:
    def test_a_cancelled_run_on_the_tip_is_a_timeout_not_superseded(self, tmp_path):
        # CodeQL hit its timeout-minutes on the SHA that is still the dev tip.
        out, log, rc = _run(tmp_path, runs={"codeql.yml": _done("cancelled", 7)},
                            jobs={"7": [[0, [_ran_job(0)]]]})
        assert rc == 0, log
        assert out.get("verdict") == "timeout", (out, log)
        assert "codeql.yml" in out.get("detail", ""), out

    def test_a_cancelled_run_does_not_hide_a_red_unit_run_on_the_same_sha(self, tmp_path):
        # The reviewer's reproduction: cancelled CodeQL + failed unit run.
        out, log, rc = _run(tmp_path, runs={"codeql.yml": _done("cancelled", 7),
                                            "backend-unit-test.yml": _done("failure", 8)},
                            jobs={"7": [[0, [_ran_job(0)]]]})
        assert rc == 0, log
        assert out.get("verdict") == "failure", (out, log)
        assert "backend-unit-test.yml" in out["detail"] and "codeql.yml" in out["detail"], out

    def test_a_cancelled_run_is_superseded_once_dev_has_moved(self, tmp_path):
        out, log, rc = _run(tmp_path, runs={"backend-unit-test.yml": _done("cancelled", 8)},
                            jobs={"8": [[0, [_ran_job(0)]]]}, tip=[[0, OTHER]])
        assert rc == 0, log
        assert out.get("verdict") == "superseded", (out, log)
        assert "detail" not in out

    def test_a_run_cancelled_before_it_reached_a_runner_gets_no_verdict(self, tmp_path):
        # deploy-dev's pending run replaced by a newer run in its group: no hang.
        out, log, rc = _run(tmp_path, runs={"deploy-dev.yml": _done("cancelled", 9)},
                            jobs={"9": [[0, [{"name": "deploy", "status": "completed",
                                              "runner_name": None, "started_at": _iso(0)}]]]})
        assert rc == 0, log
        assert out.get("verdict") == "superseded", (out, log)


class TestQueueTimeIsNotAHang:
    def test_a_suite_that_waited_an_hour_for_a_runner_then_passed_is_green(self, tmp_path):
        # #5554/#5556: queued 60 min, then ran 36 min and passed.
        runs = {"backend-unit-test.yml": [
            [0, {"id": 5, "status": "queued", "conclusion": None}],
            [60 * 60, {"id": 5, "status": "in_progress", "conclusion": None}],
            [96 * 60, {"id": 5, "status": "completed", "conclusion": "success"}],
        ]}
        jobs = {"5": [[0, []], [60 * 60, [_ran_job(60 * 60, status="in_progress")]]]}
        out, log, rc = _run(tmp_path, runs=runs, jobs=jobs)
        assert rc == 0, log
        assert out.get("verdict") == "success", (out, log)

    def test_a_suite_running_past_its_budget_is_a_timeout(self, tmp_path):
        runs = {"journey-smoke.yml": [[0, {"id": 6, "status": "in_progress", "conclusion": None}]]}
        jobs = {"6": [[0, [_ran_job(0, status="in_progress")]]]}
        out, log, rc = _run(tmp_path, runs=runs, jobs=jobs)
        assert rc == 0, log
        assert out.get("verdict") == "timeout", (out, log)
        assert "journey-smoke.yml" in out["detail"], out

    def test_a_short_job_that_started_first_does_not_start_the_budget_of_a_queued_one(self, tmp_path):
        # #5468 validation: on push, backend-unit-test runs lint-sys-modules (2 min)
        # beside `absolute`, with no `needs`. Lint got a runner at once; `absolute`
        # waited 70 min, then ran 30 and passed. The budget is the running job's.
        runs = {"backend-unit-test.yml": [
            [0, {"id": 5, "status": "in_progress", "conclusion": None}],
            [100 * 60, {"id": 5, "status": "completed", "conclusion": "success"}],
        ]}
        lint_done = _ran_job(0, name="lint-sys-modules")
        jobs = {"5": [
            [0, [_ran_job(0, status="in_progress", name="lint-sys-modules"), _queued_job("absolute")]],
            [2 * 60, [lint_done, _queued_job("absolute")]],
            [70 * 60, [lint_done, _ran_job(70 * 60, status="in_progress", name="absolute")]],
            [100 * 60, [lint_done, _ran_job(70 * 60, name="absolute")]],
        ]}
        out, log, rc = _run(tmp_path, runs=runs, jobs=jobs)
        assert rc == 0, log
        assert out.get("verdict") == "success", (out, log)

    def test_the_second_job_running_past_its_budget_is_still_a_timeout(self, tmp_path):
        # The same shape, but `absolute` hangs once it has a runner.
        runs = {"backend-unit-test.yml": [[0, {"id": 5, "status": "in_progress", "conclusion": None}]]}
        lint_done = _ran_job(0, name="lint-sys-modules")
        jobs = {"5": [
            [0, [lint_done, _queued_job("absolute")]],
            [30 * 60, [lint_done, _ran_job(30 * 60, status="in_progress", name="absolute")]],
        ]}
        out, log, rc = _run(tmp_path, runs=runs, jobs=jobs)
        assert rc == 0, log
        assert out.get("verdict") == "timeout", (out, log)
        assert "backend-unit-test.yml" in out["detail"], out

    def test_a_suite_still_queued_at_the_poll_cap_is_unfinished_not_red(self, tmp_path):
        runs = {"frontend-e2e.yml": [[0, {"id": 4, "status": "queued", "conclusion": None}]]}
        out, log, rc = _run(tmp_path, runs=runs)
        assert rc == 0, log
        assert out.get("verdict") == "unfinished", (out, log)
        assert "frontend-e2e.yml" in out["detail"], out


class TestGreenStaysGreen:
    def test_all_green_is_success(self, tmp_path):
        out, log, rc = _run(tmp_path, runs={})
        assert rc == 0, log
        assert out.get("verdict") == "success", (out, log)


class TestVerdictSteps:
    """The verdicts the wait step can emit each reach the steps after it."""

    def test_unfinished_writes_a_pending_status_and_no_issue(self):
        steps = {s.get("name"): s for s in yaml.safe_load(WF.read_text())["jobs"]["status"]["steps"]}
        publish = steps["Publish verdict as the dev-ci commit status"]
        assert "'unfinished'" in publish["if"]
        assert "unfinished) state=pending" in publish["run"]
        assert "unfinished" not in steps["Upsert the red-dev tracking issue"]["if"]

    def test_the_poll_cap_fits_inside_the_job_timeout(self):
        job = yaml.safe_load(WF.read_text())["jobs"]["status"]
        script = _wait_script()
        cap = int(script.split("POLL_CAP_MIN=")[1].split()[0])
        assert cap + 5 <= job["timeout-minutes"], "the verdict steps must get to run"


class TestRequestBudget:
    def test_a_finished_workflow_is_not_polled_again(self, tmp_path):
        # Two hours of polling sixteen workflows every minute would pass the
        # GITHUB_TOKEN limit of 1,000 requests an hour; a settled one is asked once.
        runs = {"frontend-e2e.yml": [[0, {"id": 4, "status": "queued", "conclusion": None}]]}
        out, log, rc = _run(tmp_path, runs=runs)
        assert out.get("verdict") == "unfinished", (out, log)
        calls = (tmp_path / "gh.log").read_text().splitlines()
        codeql = [c for c in calls if "/workflows/codeql.yml/" in c]
        e2e = [c for c in calls if "/workflows/frontend-e2e.yml/" in c]
        assert len(codeql) == 1, codeql
        assert len(e2e) > 1, "the pending workflow is still polled"

    def test_a_backlog_stays_inside_the_hourly_request_limit(self, tmp_path):
        # #5468 validation: every required suite and two path-filtered ones queued
        # for the whole two hours, the other eight path-filtered ones with no run.
        # Polling once a minute, the steady-state calls per poll times 60 must stay
        # well under GITHUB_TOKEN's 1,000 requests an hour, which every other
        # workflow in the repository shares.
        queued = [[0, {"id": 3, "status": "queued", "conclusion": None}]]
        runs = {wf: queued for wf in REQUIRED + ["pg-migrations.yml", "schema-parity.yml"]}
        for wf in ["backend-image-smoke.yml", "frontend-build.yml", "container-security.yml",
                   "build-without-submodule.yml", "mcp-server-test.yml", "helper-mcp-test.yml",
                   "enterprise-docs-guard.yml", "requirements-structure-guard.yml"]:
            runs[wf] = [[0, None]]
        out, log, rc = _run(tmp_path, runs=runs)
        assert out.get("verdict") == "unfinished", (out, log)
        per_poll: dict[str, int] = {}
        for line in (tmp_path / "gh.log").read_text().splitlines():
            t = line.split()[0]
            per_poll[t] = per_poll.get(t, 0) + 1
        steady = max(n for t, n in per_poll.items() if int(t) >= 30 * 60)
        assert steady * 60 <= 600, (steady, per_poll)

    def test_a_path_filtered_run_that_appears_in_the_first_minutes_is_still_judged(self, tmp_path):
        # A run that shows up shortly after the push still counts.
        runs = {"pg-migrations.yml": [[0, None],
                                      [5 * 60, {"id": 2, "status": "completed", "conclusion": "failure"}]],
                "backend-unit-test.yml": [[0, {"id": 5, "status": "queued", "conclusion": None}],
                                          [20 * 60, {"id": 5, "status": "completed", "conclusion": "success"}]]}
        out, log, rc = _run(tmp_path, runs=runs)
        assert rc == 0, log
        assert out.get("verdict") == "failure", (out, log)
        assert "pg-migrations.yml" in out["detail"], out
