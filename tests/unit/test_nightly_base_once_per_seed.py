"""backend-unit-nightly: the base suite runs once per seed, not once per PR.

Every `test` leg used to run two full unit suites back to back: plain `dev`
(base) and the PR merged into `dev` (head). The base half was the same work in
every leg, one `dev` commit and one seed, repeated for every open PR. Once one
suite took 20-31 minutes (~50,000 tests, depending on the runner), legs that
drew slow runners were cut at the 60-minute cap with the head suite at ~98%:
no test hung, the work no longer fitted.

The sweep now pins one `dev` commit in `discover`, runs the base suite once
per seed in its own `base` job, and has each `test` leg merge into that commit
and run one suite. `verdict` diffs each PR leg against the union of the base
runs whose bytes match the digests `base` reported. Pinned here:

  S1  `discover` lists the PRs, THEN resolves `dev` to one commit; `base` and
      `test` both check out that commit; a `test` leg merges the PR head
      `discover` listed, and a head rewritten since is not judged;
  S2  the base runs live in their own job, which never touches PR code or a
      cache, runs exactly as `test` does, and reports one digest per seed as
      a job output; `verdict` waits for it, downloads each base run by the
      exact name `base` reported, and reads those digests;
  S3  a leg runs ONE suite: no second run, no `git switch` back to `dev`;
  S4  the verdict helper uses a base run only if it matches its digest, never
      a PR leg's own artifact; it diffs against the union of the verified
      base runs; with a base run lost a clean verdict stands and a regression
      is withheld (unverified), no verified base run at all leaves every PR
      unverified, and a base run that fails its digest check leaves every PR
      unverified that night and fails the `verdict` job after its upload.

The `discover`, merge and digest `run:` blocks are executed under bash, and the
verdict helper against artifacts laid out as download-artifact lays them out.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO / ".github" / "workflows" / "backend-unit-nightly.yml"
_HELPER = _REPO / "scripts" / "ci" / "nightly-leg-verdict.py"

_SHA = "a" * 40
_DEV_SHA = "c" * 40


def _doc() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _steps(job: dict) -> list[dict]:
    return [s for s in job.get("steps") or [] if isinstance(s, dict)]


def _uncommented(text: str) -> str:
    return "\n".join(line for line in str(text).splitlines() if not line.strip().startswith("#"))


def _action(step: dict) -> str:
    return str(step.get("uses", "")).split("@", 1)[0]


def _seeds() -> list[str]:
    return _doc()["env"]["NIGHTLY_SEEDS"].split()


# ---------------------------------------------------------------------------
# S1-S3 — the workflow's shape
# ---------------------------------------------------------------------------


def test_every_leg_checks_out_the_pinned_commit():
    jobs = _doc()["jobs"]
    assert jobs["discover"]["outputs"]["base_sha"] == "${{ steps.list.outputs.base_sha }}"
    for name in ("base", "test"):
        checkouts = [s for s in _steps(jobs[name]) if _action(s) == "actions/checkout"]
        assert len(checkouts) == 1, name
        assert checkouts[0]["with"]["ref"] == "${{ needs.discover.outputs.base_sha }}", (
            f"{name} checks out a moving ref: the base would not be the commit the PR legs merged into"
        )


def test_the_base_runs_in_its_own_job_that_never_touches_pr_code():
    """The digest is only worth trusting if no PR code can write it. A matrix
    job's outputs are combined across its legs, so a base leg inside `test`
    would share an output channel with every PR leg."""
    jobs = _doc()["jobs"]
    base, test = jobs["base"], jobs["test"]
    assert base["needs"] == "discover"
    assert base["permissions"] == {"contents": "read"}
    assert base["strategy"]["matrix"] == {"seed": "${{ fromJSON(needs.discover.outputs.seeds) }}"}
    body = _uncommented(yaml.safe_dump(base))
    for banned in ("pull/", "git merge", "git fetch", "pr_number", "head_sha", "secrets."):
        assert banned not in body, f"the base job touches PR code or credentials: {banned}"
    assert all(s["with"].get("persist-credentials") is False
               for s in _steps(base) if _action(s) == "actions/checkout")
    # The PR legs: the PR matrix, no base run, no digest output.
    assert test["strategy"]["matrix"] == "${{ fromJSON(needs.discover.outputs.matrix) }}"
    assert "junit-base" not in _uncommented(yaml.safe_dump(test)), "a PR leg produces a base side again"
    assert "outputs" not in test, "the PR-code job gained job outputs"


def test_a_leg_runs_one_suite():
    jobs = _doc()["jobs"]
    for name in ("base", "test"):
        runs = [_uncommented(s.get("run", "")) for s in _steps(jobs[name])]
        pytest_runs = [r for r in runs if re.search(r"python -m pytest unit/", r)]
        assert len(pytest_runs) == 1, f"{name}: more than one step runs the suite"
        assert len(re.findall(r"python -m pytest unit/", pytest_runs[0])) == 1, (
            f"{name}: a leg runs the suite twice again: base and head back to back "
            "is what outgrew the 60-minute cap"
        )
        assert not any("git switch" in r for r in runs), f"{name}: a leg switches to another commit"


def _suite(job: dict) -> str:
    step = next(s for s in _steps(job) if "python -m pytest unit/" in str(s.get("run", "")))
    run = step["run"]
    run = run.replace("junit-base-${{ matrix.seed }}.xml", "JUNIT")
    return run.replace("junit-head-pr${{ matrix.pr_number }}-${{ matrix.seed }}.xml", "JUNIT")


def test_the_two_sides_run_alike():
    """A diff between two runs that differ in more than the PR charges the
    difference to the PR. Job-level settings (runner, cap, services, env) and
    the install and suite commands must match; only the JUnit name may not."""
    jobs = _doc()["jobs"]
    base, test = jobs["base"], jobs["test"]
    for key in ("runs-on", "timeout-minutes", "services", "env", "container"):
        assert base.get(key) == test.get(key), f"`{key}` differs between base and test"
    assert _suite(base) == _suite(test)

    def setup(job):
        return [s.get("with") for s in _steps(job) if _action(s) == "actions/setup-python"]

    def install(job):
        return [s["run"] for s in _steps(job) if "pip install" in str(s.get("run", ""))]

    def depth(job):
        return [s["with"].get("fetch-depth") for s in _steps(job) if _action(s) == "actions/checkout"]

    assert setup(base) == setup(test) and len(setup(base)) == 1
    assert install(base) == install(test) and len(install(base)) == 1
    assert depth(base) == depth(test) == [0]


def test_the_base_job_reports_one_digest_per_seed():
    """Outputs are spelled out per seed (a matrix combines outputs only when
    each leg sets a different name). A seed added to NIGHTLY_SEEDS without its
    output would leave that seed's base run unverifiable every night."""
    outputs = _doc()["jobs"]["base"]["outputs"]
    assert outputs == {f"sha256_{s}": f"${{{{ steps.digest.outputs.sha256_{s} }}}}" for s in _seeds()}


def _run_digest(tmp_path: Path, seed: str, xml: str | None):
    step = next(s for s in _steps(_doc()["jobs"]["base"]) if s.get("id") == "digest")
    assert step["env"]["SEED"] == "${{ matrix.seed }}"
    assert "${{" not in step["run"], "values reach the shell through env only"
    if xml is not None:
        (tmp_path / f"junit-base-{seed}.xml").write_text(xml)
    out = tmp_path / "out"
    out.write_text("")
    proc = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path,
                          env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SEED": seed,
                               "GITHUB_OUTPUT": str(out)},
                          capture_output=True, text=True, timeout=30)
    return proc, out.read_text()


@pytest.mark.skipif(shutil.which("sha256sum", path="/usr/bin:/bin") is None,
                    reason="sha256sum required on the PATH the step runs with")
def test_the_digest_step_reports_the_xmls_sha256(tmp_path):
    xml = "<testsuite/>\n"
    proc, out = _run_digest(tmp_path, "12345", xml)
    assert proc.returncode == 0, proc.stderr
    want = hashlib.sha256(xml.encode()).hexdigest()
    assert out.splitlines() == [f"sha256={want}", f"sha256_12345={want}"]


def test_a_base_run_with_no_xml_reports_no_digest(tmp_path):
    proc, out = _run_digest(tmp_path, "12345", None)
    assert proc.returncode == 0, proc.stderr
    assert out == ""
    assert "::warning::" in proc.stdout


def test_the_base_run_is_uploaded_under_its_digest():
    """A name carrying the digest cannot be taken by an upload made before the
    base suite finished, which is when a PR leg would have to make it."""
    ups = [s for s in _steps(_doc()["jobs"]["base"]) if _action(s) == "actions/upload-artifact"]
    assert len(ups) == 1
    assert ups[0]["if"] == "steps.digest.outputs.sha256 != ''"
    assert ups[0]["with"]["name"] == "nightly-base-seed-${{ matrix.seed }}-${{ steps.digest.outputs.sha256 }}"
    assert ups[0]["with"]["path"] == "junit-base-${{ matrix.seed }}.xml"


def test_the_verdict_waits_for_base_and_checks_its_digests():
    v = _doc()["jobs"]["verdict"]
    assert "base" in v["needs"]
    step = next(s for s in _steps(v) if "nightly-leg-verdict.py" in str(s.get("run", "")))
    assert step["env"]["BASE_DIGESTS"] == "${{ toJSON(needs.base.outputs) }}"
    assert '--base-digests "$BASE_DIGESTS"' in _uncommented(step["run"])


def test_the_verdict_downloads_each_base_run_by_its_exact_name():
    """By name, not by pattern: an upload under `nightly-base-seed-*` that
    `base` never reported is then never fetched, however many there are."""
    v = _doc()["jobs"]["verdict"]
    dls = [s for s in _steps(v) if _action(s) == "actions/download-artifact"
           and "untrusted-base" in str((s.get("with") or {}).get("path"))]
    want = []
    for seed in _seeds():
        name = f"nightly-base-seed-{seed}-${{{{ needs.base.outputs.sha256_{seed} }}}}"
        want.append({"name": name, "path": f"${{{{ runner.temp }}}}/untrusted-base/{name}"})
    assert [s["with"] for s in dls] == want
    # A base run that is gone fails its download; the script counts it as lost.
    assert all(s.get("continue-on-error") is True for s in dls)


def test_a_digest_mismatch_fails_the_verdict_job_after_its_upload():
    """The verdicts that could be computed still reach `comment` (which runs
    after a failed `verdict`), and the run is red either way."""
    jobs = _doc()["jobs"]
    steps = _steps(jobs["verdict"])
    compute = next(i for i, s in enumerate(steps) if "nightly-leg-verdict.py" in str(s.get("run", "")))
    up = next(i for i, s in enumerate(steps) if s.get("id") == "up")
    assert steps[compute]["id"] == "compute"
    last = steps[-1]
    assert compute < up < len(steps) - 1
    assert last["if"] == "steps.compute.outputs.base_mismatch == 'true'"
    assert re.search(r"^\s*exit 1\s*$", _uncommented(last["run"]), re.MULTILINE)
    assert "if" not in steps[up], "the upload must not depend on the mismatch"
    assert jobs["comment"]["if"].startswith("always()") and "verdict" in jobs["comment"]["needs"]


def _python_shim(tmp_path: Path) -> Path:
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "python").symlink_to(sys.executable)
    return shim


@pytest.mark.parametrize("tampered", [False, True])
def test_the_compute_step_reports_a_mismatch_and_still_succeeds(tmp_path, tampered):
    """Executed: the step exits 0 either way (so the upload runs) and sets
    `base_mismatch` only when a base run failed its digest check."""
    step = next(s for s in _steps(_doc()["jobs"]["verdict"]) if s.get("id") == "compute")
    rt = tmp_path / "rt"
    leg = _leg("1")
    _write_head(rt / "untrusted", leg)
    digest = _write_base(rt / "untrusted-base", "1", _B_FAILS if tampered else _CLEAN, named_for=_CLEAN)
    out = tmp_path / "gh_output"
    out.write_text("")
    env = {"PATH": f"{_python_shim(tmp_path)}:/usr/bin:/bin", "HOME": str(tmp_path),
           "RUNNER_TEMP": str(rt), "MATRIX": json.dumps({"include": [leg]}),
           "BASE_DIGESTS": json.dumps({"sha256_1": digest}), "GITHUB_OUTPUT": str(out),
           "LC_ALL": "C.UTF-8"}
    proc = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=_REPO, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("base_mismatch=true" in out.read_text().splitlines()) is tampered
    assert (_status(rt / "verdicts", leg) is None) is tampered


def test_the_base_job_reads_no_cache_a_pr_leg_could_write():
    """The base side is only as trustworthy as everything `base` loads. PR legs
    run in the same cache scope; `cache-mode: none` at workflow level keeps it
    out, so `base` may neither override it nor restore a cache of its own."""
    doc = _doc()
    assert doc.get("cache-mode") == "none"
    base = doc["jobs"]["base"]
    assert "cache-mode" not in base, "the base job overrides the workflow's cache-mode"
    for s in _steps(base):
        assert "cache" not in _action(s), f"the base job uses {_action(s)}"
        assert not any("cache" in str(k) for k in (s.get("with") or {})), (
            f"the base job enables a cache in {_action(s) or s.get('name')}"
        )


# ---------------------------------------------------------------------------
# S1 — the discover step, executed
# ---------------------------------------------------------------------------


_FAKE_GH = r"""#!/usr/bin/env bash
echo "$1 $2" >> "$GH_CALLS"
case "$1 $2" in
  "pr list") cat "$FAKE_PRS" ;;
  "api repos/abilityai/trinity/commits/dev") printf '%s\n' "$FAKE_DEV_SHA" ;;
  *) echo "unexpected gh call: $*" >&2; exit 9 ;;
esac
"""


def _outputs(path: Path) -> dict:
    out, lines, i = {}, path.read_text().splitlines(), 0
    while i < len(lines):
        key, _, val = lines[i].partition("=")
        m = re.fullmatch(r"(\w+)<<(\w+)", lines[i])
        if m:
            body = []
            i += 1
            while lines[i] != m.group(2):
                body.append(lines[i])
                i += 1
            out[m.group(1)] = "\n".join(body)
        else:
            out[key] = val
        i += 1
    return out


def _run_discover(tmp_path: Path, prs: list, dev_sha: str = _DEV_SHA):
    doc = _doc()
    step = next(s for s in _steps(doc["jobs"]["discover"]) if s.get("id") == "list")
    script = re.sub(r"\$\{\{\s*github\.repository\s*\}\}", "abilityai/trinity", step["run"])
    assert "${{" not in script, "an unexpected expression reaches the discover script"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(_FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "prs.json").write_text(json.dumps(prs))
    out = tmp_path / "out"
    out.write_text("")
    calls = tmp_path / "calls"
    calls.write_text("")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "LC_ALL": "C",
        "GITHUB_OUTPUT": str(out), "ONLY_PR": "", "FAKE_PRS": str(tmp_path / "prs.json"),
        "FAKE_DEV_SHA": dev_sha, "NIGHTLY_SEEDS": doc["env"]["NIGHTLY_SEEDS"],
        "GH_CALLS": str(calls),
    }
    proc = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=30)
    return proc, _outputs(out), calls.read_text().splitlines()


def _pr(n: int) -> dict:
    return {"number": n, "headRefName": f"b{n}", "headRefOid": _SHA, "isCrossRepository": False}


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")
def test_discover_pins_dev_and_lists_the_seeds(tmp_path):
    proc, out, _ = _run_discover(tmp_path, [_pr(7), _pr(8)])
    assert proc.returncode == 0, proc.stderr
    assert out["has_prs"] == "true" and out["base_sha"] == _DEV_SHA
    assert json.loads(out["seeds"]) == _seeds()
    prs = json.loads(out["matrix"])["include"]
    assert len(prs) == 2 * len(_seeds())
    assert {tuple(sorted(e)) for e in prs} == {("head_ref", "head_sha", "pr_number", "seed")}


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")
def test_dev_is_resolved_after_the_prs_are_listed(tmp_path):
    """Resolved before the list, `dev` could gain a commit that a PR then
    merges before it is listed: that PR's head would carry `dev` commits the
    base never ran, and their failures would be charged to the PR."""
    proc, _, calls = _run_discover(tmp_path, [_pr(7)])
    assert proc.returncode == 0, proc.stderr
    assert calls == ["pr list", "api repos/abilityai/trinity/commits/dev"], calls


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")
@pytest.mark.parametrize("bad", ["", "not-a-sha", "C" * 40, "c" * 39])
def test_discover_refuses_an_unresolved_dev(tmp_path, bad):
    proc, out, _ = _run_discover(tmp_path, [_pr(7)], dev_sha=bad)
    assert proc.returncode != 0
    assert "has_prs" not in out and "base_sha" not in out


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")
def test_no_prs_means_no_legs(tmp_path):
    proc, out, _ = _run_discover(tmp_path, [])
    assert proc.returncode == 0, proc.stderr
    assert out["has_prs"] == "false"
    assert json.loads(out["matrix"]) == {"include": []}


# ---------------------------------------------------------------------------
# S1 — the merge step, executed against a real repository
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _run_merge(repo: Path, head_sha: str):
    step = next(s for s in _steps(_doc()["jobs"]["test"]) if s.get("id") == "merge")
    assert step["env"]["HEAD_SHA"] == "${{ matrix.head_sha }}"
    out = repo / ".gh_output"
    out.write_text("")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1",
           "HEAD_SHA": head_sha, "GITHUB_OUTPUT": str(out)}
    proc = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=60)
    return proc, out.read_text()


@pytest.mark.skipif(shutil.which("git") is None, reason="git required")
def test_the_head_merged_is_the_one_discover_listed(tmp_path):
    """The PR moved on after `discover` (here: it merged a newer `dev`). The
    leg merges the listed head into the pinned base, so the newer `dev` commit
    the base never ran does not reach this leg's tree."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    pinned = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "pr")
    (repo / "pr.txt").write_text("pr\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pr")
    listed = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "dev")
    (repo / "later-dev.txt").write_text("later\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "later dev")
    _git(repo, "switch", "-q", "pr")
    _git(repo, "merge", "-q", "--no-edit", "dev")  # the PR's tip now carries later dev
    _git(repo, "switch", "-q", "--detach", pinned)

    proc, outputs = _run_merge(repo, listed)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "merge_conflict=false" in outputs
    assert (repo / "pr.txt").exists()
    assert not (repo / "later-dev.txt").exists(), "the leg tested a dev commit the base never ran"


@pytest.mark.skipif(shutil.which("git") is None, reason="git required")
def test_a_rewritten_head_is_not_judged(tmp_path):
    """A head force-pushed away since `discover` fails the leg (no status, so
    the PR is unverified) and says why, rather than as a generic merge failure."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    proc, outputs = _run_merge(repo, "d" * 40)
    assert proc.returncode != 0
    assert "merge_conflict" not in outputs, "a missing head was reported as a merge verdict"
    assert "::error::PR head " + "d" * 40 in proc.stdout
    assert "rewritten after discover" in proc.stdout


# ---------------------------------------------------------------------------
# S4 — the verdict helper: verified base runs only, as one union
# ---------------------------------------------------------------------------


def _helper():
    spec = importlib.util.spec_from_file_location("nightly_leg_verdict_base_once", _HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _junit(*cases) -> str:
    body = ""
    for name, outcome in cases:
        inner = "<failure message='x'/>" if outcome == "fail" else ""
        body += f'<testcase classname="t" name="{name}">{inner}</testcase>'
    return f'<?xml version="1.0" encoding="utf-8"?><testsuite>{body}</testsuite>'


_CLEAN = _junit(("a", "pass"), ("b", "pass"), ("c", "pass"))
_B_FAILS = _junit(("a", "pass"), ("b", "fail"), ("c", "pass"))
_C_FAILS = _junit(("a", "pass"), ("b", "pass"), ("c", "fail"))


def _digest(xml: str) -> str:
    return hashlib.sha256(xml.encode("utf-8")).hexdigest()


def _leg(seed: str, pr: int = 1) -> dict:
    return {"pr_number": pr, "head_ref": "x", "head_sha": _SHA, "seed": seed}


def _write_head(root: Path, leg: dict, head: str = _CLEAN, planted_base: str | None = None,
                conflict: bool = False):
    d = root / f"nightly-pr-{leg['pr_number']}-seed-{leg['seed']}"
    d.mkdir(parents=True)
    sfx = f"pr{leg['pr_number']}-{leg['seed']}"
    (d / f"status-{sfx}.json").write_text(json.dumps(
        {"pr_number": leg["pr_number"], "seed": leg["seed"], "head_sha": _SHA, "merge_conflict": conflict}))
    (d / f"junit-head-{sfx}.xml").write_text(head)
    if planted_base is not None:
        (d / f"junit-base-{sfx}.xml").write_text(planted_base)


def _write_base(base_root: Path, seed: str, xml: str = _CLEAN, flat: bool = False,
                named_for: str | None = None) -> str:
    """Lays out a base run as download-artifact does; returns the digest the
    `base` job would have reported for it (of `named_for`, if given)."""
    digest = _digest(named_for if named_for is not None else xml)
    d = base_root if flat else base_root / f"nightly-base-seed-{seed}-{digest}"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"junit-base-{seed}.xml").write_text(xml)
    return digest


def _judge(tmp_path: Path, legs: list, digests: dict, kind: str = "unit") -> tuple[int, Path]:
    out = tmp_path / "verdicts"
    rc = _helper().main(["--kind", kind, "--matrix", json.dumps({"include": legs}),
                         "--artifacts", str(tmp_path / "untrusted"),
                         "--base-artifacts", str(tmp_path / "untrusted-base"),
                         "--base-digests", json.dumps(digests),
                         "--out", str(out)])
    return rc, out


def _status(out: Path, leg: dict):
    p = out / f"status-pr{leg['pr_number']}-{leg['seed']}.json"
    return json.loads(p.read_text()) if p.exists() else None


def _bases(tmp_path: Path, **by_seed) -> dict:
    return {f"sha256_{seed}": _write_base(tmp_path / "untrusted-base", seed, xml)
            for seed, xml in by_seed.items()}


def test_a_pr_leg_is_diffed_against_the_union_of_the_base_runs(tmp_path):
    """`b` fails on `dev` under seed 1 only (or on that base runner only): a
    PR leg on seed 2 that fails `b` is not charged with it. `c` fails under
    no base run, so a PR that fails it regresses."""
    known, new = _leg("2", pr=1), _leg("2", pr=2)
    _write_head(tmp_path / "untrusted", known, head=_B_FAILS)
    _write_head(tmp_path / "untrusted", new, head=_C_FAILS)
    digests = _bases(tmp_path, **{"1": _B_FAILS, "2": _CLEAN})
    rc, out = _judge(tmp_path, [known, new], digests)
    assert rc == 0
    assert _status(out, known)["regression"] is False
    assert _status(out, new)["regression"] is True


def test_a_pr_leg_cannot_supply_its_own_base(tmp_path):
    """The PR leg ran the PR. A base XML in its artifact that already fails
    what the head fails would make the head look clean; it must be ignored."""
    leg = _leg("1")
    _write_head(tmp_path / "untrusted", leg, head=_B_FAILS, planted_base=_B_FAILS)
    digests = _bases(tmp_path, **{"1": _CLEAN})
    rc, out = _judge(tmp_path, [leg], digests)
    assert rc == 0 and _status(out, leg)["regression"] is True


def test_a_base_run_that_fails_its_digest_leaves_every_pr_unverified(tmp_path, capsys):
    """A base run replaced after upload (here: one that fails `b`, which would
    clear a PR that breaks `b`) is never judged against, and neither is
    anything else that night: no pass, no regression. A conflict needs no
    base and is still reported."""
    breaks_b, clean, conflicted = _leg("1", pr=1), _leg("1", pr=2), _leg("1", pr=3)
    _write_head(tmp_path / "untrusted", breaks_b, head=_B_FAILS)
    _write_head(tmp_path / "untrusted", clean)
    _write_head(tmp_path / "untrusted", conflicted, conflict=True)
    digests = _bases(tmp_path, **{"2": _CLEAN})
    digests["sha256_1"] = _write_base(tmp_path / "untrusted-base", "1", _B_FAILS, named_for=_CLEAN)
    rc, out = _judge(tmp_path, [breaks_b, clean, conflicted], digests)
    assert rc == 3, "a digest mismatch must reach the workflow as its own exit code"
    assert _status(out, breaks_b) is None, "a PR was judged against a replaced base run"
    assert _status(out, clean) is None, "a PR got a pass on a night a base run was replaced"
    assert _status(out, conflicted)["merge_conflict"] is True
    assert "::error::base seed 1" in capsys.readouterr().out


def test_a_base_run_with_no_reported_digest_is_never_used(tmp_path):
    """An artifact under the base pattern that the `base` job never reported
    (a PR leg can upload one) is not a base run, however it is named. Used,
    it would clear the PR's `b`; unused, seed 1's base run is lost and the
    regression is withheld (unverified), never cleared."""
    leg = _leg("1")
    _write_head(tmp_path / "untrusted", leg, head=_B_FAILS)
    digests = _bases(tmp_path, **{"2": _CLEAN})
    _write_base(tmp_path / "untrusted-base", "1", _B_FAILS)  # uploaded, not reported
    rc, out = _judge(tmp_path, [leg], digests)
    assert rc == 0 and _status(out, leg) is None


def test_a_lost_base_run_degrades_the_diff_and_the_rest_still_judge(tmp_path):
    legs = [_leg(s) for s in ("1", "2", "3")]
    for leg in legs:
        _write_head(tmp_path / "untrusted", leg)
    digests = _bases(tmp_path, **{"1": _CLEAN, "3": _CLEAN})
    rc, out = _judge(tmp_path, legs, digests)
    assert rc == 0
    assert all(_status(out, leg)["regression"] is False for leg in legs), (
        "one lost base run cost a verdict"
    )
    md = (out / "diff-pr1-2.md").read_text()
    assert "Degraded" in md and "junit-base-2.xml" in md


def test_no_verified_base_run_leaves_every_pr_unverified(tmp_path, capsys):
    leg, conflicted = _leg("1", pr=1), _leg("1", pr=2)
    _write_head(tmp_path / "untrusted", leg)
    _write_head(tmp_path / "untrusted", conflicted, conflict=True)
    rc, out = _judge(tmp_path, [leg, conflicted], {})
    assert rc == 0
    assert _status(out, leg) is None
    assert _status(out, conflicted)["merge_conflict"] is True
    assert "no verified base run for any seed" in capsys.readouterr().out


def test_a_base_run_is_read_only_from_its_exact_name(tmp_path):
    """`verdict` downloads each base run by its exact name into a directory of
    that name, so nothing is read from anywhere else, even bytes that match."""
    leg = _leg("1")
    _write_head(tmp_path / "untrusted", leg)
    digest = _write_base(tmp_path / "untrusted-base", "1", _CLEAN, flat=True)
    rc, out = _judge(tmp_path, [leg], {"sha256_1": digest})
    assert rc == 0 and _status(out, leg) is None


# `a` fails on plain `dev` only in seed 1's test order; `c` fails nowhere on dev.
_A_FAILS = _junit(("a", "fail"), ("b", "pass"), ("c", "pass"))
_A_AND_C_FAIL = _junit(("a", "fail"), ("b", "pass"), ("c", "fail"))


def _dev_fails_a_under_seed_1(tmp_path: Path, lose_seed_1: str | None) -> dict:
    """Two unrelated PRs that change nothing `a` depends on, so each fails `a`
    under seed 1 exactly as `dev` does, and a third that breaks `c` on every
    seed. Returns the legs by PR; the base runs as `base` left them."""
    legs = {pr: [_leg(s, pr=pr) for s in ("1", "2", "3")] for pr in (1, 2, 3)}
    for pr, pr_legs in legs.items():
        for leg in pr_legs:
            if pr == 3:
                head = _A_AND_C_FAIL if leg["seed"] == "1" else _C_FAILS
            else:
                head = _A_FAILS if leg["seed"] == "1" else _CLEAN
            _write_head(tmp_path / "untrusted", leg, head=head)
    digests = _bases(tmp_path, **{"1": _A_FAILS, "2": _CLEAN, "3": _CLEAN})
    if lose_seed_1 == "timed out":  # the base leg never reported a digest
        del digests["sha256_1"]
    elif lose_seed_1 == "deleted":  # reported, but its artifact is gone
        shutil.rmtree(tmp_path / "untrusted-base" / f"nightly-base-seed-1-{digests['sha256_1']}")
    return legs, digests


@pytest.mark.parametrize("how", ["timed out", "deleted"])
def test_a_lost_base_run_never_turns_into_a_regression(tmp_path, capsys, how):
    """A failure plain `dev` shows only under the lost seed would read as new
    on every PR's leg for that seed. Fewer base runs can only add failures, so
    a clean verdict still holds and a regression verdict does not: that leg is
    unverified, and the log says which seed's base run was lost."""
    legs, digests = _dev_fails_a_under_seed_1(tmp_path, lose_seed_1=how)
    every = [leg for pr_legs in legs.values() for leg in pr_legs]
    rc, out = _judge(tmp_path, every, digests)
    assert rc == 0
    for pr in (1, 2):
        seed1, seed2, seed3 = legs[pr]
        assert _status(out, seed1) is None, f"PR {pr} was charged with dev's own seed-1 failure"
        assert _status(out, seed2)["regression"] is False
        assert _status(out, seed3)["regression"] is False
    # The cost, stated: a real regression on a night a base run was lost is
    # unverified too, never cleared.
    assert all(_status(out, leg) is None for leg in legs[3])
    log = capsys.readouterr().out
    assert "::warning::PR 1 seed '1': regression withheld, the base run for seed(s) 1 was lost" in log, log


def test_with_every_base_run_present_dev_failures_are_known_and_a_real_regression_is_reported(tmp_path):
    """The mirror: the same night with no base run lost. `a` is a known `dev`
    failure, so the two unrelated PRs are clean on every seed, and the PR that
    breaks `c` reads as a regression on every seed."""
    legs, digests = _dev_fails_a_under_seed_1(tmp_path, lose_seed_1=None)
    rc, out = _judge(tmp_path, [leg for pr_legs in legs.values() for leg in pr_legs], digests)
    assert rc == 0
    for pr in (1, 2):
        assert [_status(out, leg)["regression"] for leg in legs[pr]] == [False] * 3
    assert [_status(out, leg)["regression"] for leg in legs[3]] == [True] * 3


def test_a_symlinked_base_is_never_read(tmp_path):
    leg = _leg("1")
    _write_head(tmp_path / "untrusted", leg)
    outside = tmp_path / "outside"
    digest = _write_base(outside, "1")
    name = f"nightly-base-seed-1-{digest}"
    base_root = tmp_path / "untrusted-base"
    base_root.mkdir()
    (base_root / name).symlink_to(outside / name, target_is_directory=True)
    rc, out = _judge(tmp_path, [leg], {"sha256_1": digest})
    assert rc == 0 and _status(out, leg) is None

    shutil.rmtree(base_root)
    d = base_root / name
    d.mkdir(parents=True)
    os.symlink(outside / name / "junit-base-1.xml", d / "junit-base-1.xml")
    rc, out = _judge(tmp_path, [leg], {"sha256_1": digest})
    assert rc == 0 and _status(out, leg) is None


def test_the_base_options_are_unit_only_and_go_together(tmp_path):
    rc, _ = _judge(tmp_path, [{"pr_number": 1, "head_sha": _SHA}], {}, kind="integration")
    assert rc == 2
    h = _helper()
    common = ["--kind", "unit", "--matrix", json.dumps({"include": [_leg("1")]}),
              "--artifacts", str(tmp_path / "untrusted"), "--out", str(tmp_path / "v")]
    assert h.main(common + ["--base-artifacts", str(tmp_path / "b")]) == 2
    assert h.main(common + ["--base-digests", "{}"]) == 2
    assert h.main(common + ["--base-artifacts", str(tmp_path / "b"), "--base-digests", "[]"]) == 2
