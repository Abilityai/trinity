"""abilityai/trinity-enterprise#1125 — PR code never shares a cache with a
release build, and the nightly verdict is computed where PR code never ran.

The two nightlies (`backend-unit-nightly.yml`, `integration-nightly.yml`) merge
open same-repo PR heads and run the merged tree on `schedule` /
`workflow_dispatch`. Those triggers run in the default branch's cache scope
with write access, and a tag-push release build can restore from exactly that
scope. Before this change the "trusted" regression diff also ran in the same
job, after the PR's own `pip install` and test run.

Pinned here, as structure read from the parsed YAML and as behaviour:

  G0  every job in a workflow that runs PR code holds no Actions cache access
      (`cache-mode: none`, workflow level, no job overriding it, no
      reusable-workflow call that could carry its own setting);
  G1  release/publish workflows restore and write no Actions cache, neither
      explicitly (`type=gha`, `actions/cache`) nor implicitly (setup-python /
      setup-node caches, setup-buildx's binary cache), and every action they
      use is one that was reviewed for this;
  G2  the per-leg verdict is computed in its own `verdict` job that checks out
      only this workflow's commit, installs nothing, holds no write scope, and
      hands its result to the write-token `comment` job by artifact ID;
  G3  the trusted helper `scripts/ci/nightly-leg-verdict.py` treats the PR
      job's artifact as hostile data: it ignores any `regression` claim,
      accepts `merge_conflict` only as a real boolean, never reads through a
      symlink, caps sizes, reads the flat-root fallback only for a one-leg
      matrix, and turns a crash of the diff into "no verdict", never into
      "regression".

The workflow `run:` blocks that changed are executed here as well: the PR
job's status writer under bash, the verdict step under bash with the real
helper, and the comment job's script under node against the helper's output.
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
import textwrap
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_WF_DIR = _REPO / ".github" / "workflows"
_HELPER = _REPO / "scripts" / "ci" / "nightly-leg-verdict.py"

_NIGHTLIES = ("backend-unit-nightly.yml", "integration-nightly.yml")
_PUBLISHERS = ("publish-images.yml", "publish-cli.yml", "publish-helper-mcp.yml")

_SHA = "a" * 40
_SHA2 = "b" * 40


# ---------------------------------------------------------------------------
# YAML helpers
# ---------------------------------------------------------------------------


def _doc(name_or_path) -> dict:
    p = name_or_path if isinstance(name_or_path, Path) else _WF_DIR / name_or_path
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def _on(doc: dict):
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    return doc.get("on", doc.get(True)) or {}


def _uncommented(text: str) -> str:
    return "\n".join(
        line for line in str(text).splitlines()
        if not line.strip().startswith(("#", "//"))
    )


def _runs_pr_code(text: str) -> bool:
    # Same detector as test_3103: fetches PR heads AND installs the merged tree.
    code = _uncommented(text)
    return "pull/" in code and "pip install" in code


def _pr_code_workflows() -> list[str]:
    detected = {p.name for p in _WF_DIR.glob("*.yml") if _runs_pr_code(p.read_text())}
    # Union with the names: a detector can be evaded, the names cannot.
    return sorted(detected | set(_NIGHTLIES))


def _steps(job: dict) -> list[dict]:
    return [s for s in job.get("steps") or [] if isinstance(s, dict)]


def _uses(step: dict) -> str:
    return str(step.get("uses", ""))


def _action(step: dict) -> str:
    return _uses(step).split("@", 1)[0]


# ---------------------------------------------------------------------------
# G0 — a job that runs PR code has no Actions cache access
# ---------------------------------------------------------------------------


def test_both_nightlies_are_detected_as_running_pr_code():
    detected = {p.name for p in _WF_DIR.glob("*.yml") if _runs_pr_code(p.read_text())}
    assert set(_NIGHTLIES) <= detected, detected


@pytest.mark.parametrize("wf", _pr_code_workflows())
def test_a_workflow_that_runs_pr_code_has_no_cache_access(wf):
    doc = _doc(wf)
    assert doc.get("cache-mode") == "none", (
        f"{wf}: workflow-level `cache-mode: none` is missing. Its triggers "
        "(`schedule`, `workflow_dispatch`) write into the default branch's "
        "cache scope, which release builds can restore."
    )
    for name, job in doc["jobs"].items():
        assert job.get("cache-mode", "none") == "none", (
            f"{wf}:{name} raises its cache access above `none`"
        )
        assert "uses" not in job, (
            f"{wf}:{name} calls a reusable workflow; its cache access is not "
            "pinned by this file"
        )


# ---------------------------------------------------------------------------
# G1 — release/publish workflows restore and write no Actions cache
# ---------------------------------------------------------------------------


def _writes(perms) -> bool:
    return isinstance(perms, dict) and (
        perms.get("packages") == "write" or perms.get("id-token") == "write"
    )


def _has_tag_trigger(doc: dict) -> bool:
    push = _on(doc).get("push") if isinstance(_on(doc), dict) else None
    return isinstance(push, dict) and "tags" in push


def _release_workflows() -> list[str]:
    out = []
    for p in sorted(_WF_DIR.glob("*.yml")):
        doc = _doc(p)
        if (_has_tag_trigger(doc) or _writes(doc.get("permissions"))
                or any(_writes(j.get("permissions")) for j in doc["jobs"].values())):
            out.append(p.name)
    return out


def _tag_release_workflows() -> list[str]:
    return sorted(set(_PUBLISHERS) | {w for w in _release_workflows() if _has_tag_trigger(_doc(w))})


# Every action a release workflow uses today, each checked for an implicit
# Actions-cache restore. A new one fails here so it gets the same look.
_REVIEWED_RELEASE_ACTIONS = {
    "actions/checkout",
    "actions/setup-python",       # caches only with `cache:` (no default)
    "actions/setup-node",         # caches by default -> package-manager-cache: false
    "pypa/gh-action-pypi-publish",
    "docker/setup-buildx-action",  # cache-binary defaults to true -> false
    "docker/login-action",
    "docker/metadata-action",
    "docker/build-push-action",   # caches only with cache-from / cache-to
    "google-github-actions/auth",
    "google-github-actions/setup-gcloud",  # runner tool cache, not Actions cache
}


def test_the_release_set_covers_every_publisher():
    """If detection goes blind, every G1 test below passes vacuously."""
    assert set(_PUBLISHERS) <= set(_release_workflows()), _release_workflows()


@pytest.mark.parametrize("wf", _tag_release_workflows())
def test_a_release_build_has_no_cache_access(wf):
    doc = _doc(wf)
    assert doc.get("cache-mode") == "none", (
        f"{wf}: workflow-level `cache-mode: none` is missing on a release build"
    )
    for name, job in doc["jobs"].items():
        assert job.get("cache-mode", "none") == "none", f"{wf}:{name} overrides cache-mode"


def _flat_values(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _flat_values(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _flat_values(v)
    else:
        yield str(obj)


@pytest.mark.parametrize("wf", _release_workflows())
def test_a_release_workflow_restores_no_actions_cache(wf):
    doc = _doc(wf)
    for name, job in doc["jobs"].items():
        assert "uses" not in job, f"{wf}:{name} calls a reusable workflow"
        for step in _steps(job):
            where = f"{wf}:{name}:{step.get('name') or _uses(step) or 'run'}"
            action = _action(step)
            w = step.get("with") or {}
            if not action:
                continue
            assert not action.startswith("./"), f"{where}: local action"
            assert not action.startswith("actions/cache"), f"{where}: actions/cache"
            assert action in _REVIEWED_RELEASE_ACTIONS, (
                f"{where}: `{action}` has not been checked for an implicit "
                "Actions-cache restore; check it, then add it to the list"
            )
            for v in _flat_values(w):
                assert "type=gha" not in v.replace(" ", "").lower(), f"{where}: type=gha"
            if action == "docker/build-push-action":
                assert "cache-from" not in w and "cache-to" not in w, where
            if action in ("actions/setup-python", "actions/setup-node"):
                assert "cache" not in w, f"{where}: setup cache enabled"
            if action == "actions/setup-node":
                assert str(w.get("package-manager-cache")).lower() == "false", (
                    f"{where}: setup-node caches by default when package.json "
                    "names a packageManager"
                )
            if action == "docker/setup-buildx-action":
                assert str(w.get("cache-binary")).lower() == "false", (
                    f"{where}: setup-buildx restores a cached buildx binary by default"
                )


# ---------------------------------------------------------------------------
# G2 — the verdict job runs no PR code and holds no write scope
# ---------------------------------------------------------------------------

_KIND = {"backend-unit-nightly.yml": "unit", "integration-nightly.yml": "integration"}
_PATTERN = {"backend-unit-nightly.yml": "nightly-pr-*", "integration-nightly.yml": "integration-pr-*"}


def _status_writer(job: dict) -> dict:
    for s in _steps(job):
        if "status-pr" in str(s.get("run", "")) and "jq" in str(s.get("run", "")):
            return s
    pytest.fail("no step writes status-pr*.json")


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_pr_code_job_computes_no_verdict(wf):
    test = _doc(wf)["jobs"]["test"]
    for s in _steps(test):
        body = _uncommented(s.get("run", "")) + _uses(s)
        assert "diff-pytest-failures" not in body and "nightly-leg-verdict" not in body, (
            f"{wf}: the regression diff runs in the job that ran PR code"
        )
    assert "regression" not in _uncommented(_status_writer(test)["run"]), (
        f"{wf}: the PR job still claims a regression verdict"
    )


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_pr_code_job_uploads_raw_inputs_only(wf):
    test = _doc(wf)["jobs"]["test"]
    up = next(s for s in _steps(test) if _action(s) == "actions/upload-artifact")
    paths = str(up["with"]["path"])
    assert "status-pr" in paths
    assert "junit-" in paths, f"{wf}: the junit XMLs must reach the verdict job"
    assert "diff-pr" not in paths, f"{wf}: the PR job no longer renders a diff"


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_verdict_job_runs_no_pr_code(wf):
    jobs = _doc(wf)["jobs"]
    assert "verdict" in jobs, f"{wf}: no separate verdict job"
    v = jobs["verdict"]
    assert set(v["needs"]) >= {"discover", "test"}
    assert v["if"] == "always() && needs.discover.outputs.has_prs == 'true'"
    assert v.get("permissions") == {"contents": "read"}, v.get("permissions")
    assert "secrets." not in str(v)
    assert "strategy" not in v, "one verdict job, not a matrix PR code could share"

    allowed = {"actions/checkout", "actions/setup-python",
               "actions/download-artifact", "actions/upload-artifact"}
    for s in _steps(v):
        if _uses(s):
            assert _action(s) in allowed, f"{wf}: verdict uses {_uses(s)}"
        assert "working-directory" not in s
        code = _uncommented(s.get("run", ""))
        for banned in ("pull/", "git merge", "git fetch", "git switch", "git checkout",
                       "pip install", "npm ", "docker", "start.sh"):
            assert banned not in code, f"{wf}: verdict step runs `{banned}`"
        # Running the suite, not the name `diff-pytest-failures.py`.
        assert not re.search(r"(^|[\s;&|(])(python3? (-I )?-m )?pytest(\s|$)", code), (
            f"{wf}: verdict step runs pytest"
        )

    checkouts = [s for s in _steps(v) if _action(s) == "actions/checkout"]
    assert len(checkouts) == 1
    w = checkouts[0]["with"]
    assert w == {
        "ref": "${{ github.sha }}", "fetch-depth": 1, "persist-credentials": False,
        "sparse-checkout": "scripts/ci", "sparse-checkout-cone-mode": False,
    }, w

    for s in _steps(v):
        if _action(s) == "actions/setup-python":
            assert "cache" not in (s.get("with") or {})

    dl = [s for s in _steps(v) if _action(s) == "actions/download-artifact"]
    want = [{"pattern": _PATTERN[wf], "path": "${{ runner.temp }}/untrusted"}]
    if _KIND[wf] == "unit":
        # The `base` job's runs, each by its exact reported name, into its own directory.
        for seed in _doc(wf)["env"]["NIGHTLY_SEEDS"].split():
            name = f"nightly-base-seed-{seed}-${{{{ needs.base.outputs.sha256_{seed} }}}}"
            want.append({"name": name, "path": f"${{{{ runner.temp }}}}/untrusted-base/{name}"})
    assert [s["with"] for s in dl] == want

    runs = [s for s in _steps(v) if "nightly-leg-verdict.py" in str(s.get("run", ""))]
    assert len(runs) == 1
    code = _uncommented(runs[0]["run"])
    assert re.search(r"(^|\s)python -I scripts/ci/nightly-leg-verdict\.py", code), code
    assert f"--kind {_KIND[wf]}" in code
    assert '--matrix "$MATRIX"' in code
    if _KIND[wf] == "unit":
        assert '--base-artifacts "$RUNNER_TEMP/untrusted-base"' in code
        assert '--base-digests "$BASE_DIGESTS"' in code
        assert runs[0]["env"]["BASE_DIGESTS"] == "${{ toJSON(needs.base.outputs) }}"
    assert runs[0]["env"]["MATRIX"] == "${{ needs.discover.outputs.matrix }}"
    assert "${{" not in runs[0]["run"], "values reach the shell through env only"

    up = [s for s in _steps(v) if _action(s) == "actions/upload-artifact"]
    assert len(up) == 1 and up[0].get("id") == "up"
    assert up[0]["with"]["path"] == "${{ runner.temp }}/verdicts"
    assert up[0]["with"].get("overwrite") is True, (
        "a name pre-uploaded by a PR leg must be replaced, not kept"
    )
    assert v["outputs"]["artifact_id"] == "${{ steps.up.outputs.artifact-id }}"


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_comment_job_reads_only_the_trusted_artifact(wf):
    c = _doc(wf)["jobs"]["comment"]
    assert "verdict" in c["needs"]
    dls = [s for s in _steps(c) if _action(s) == "actions/download-artifact"]
    assert len(dls) == 1, f"{wf}: the write-token job downloads more than the verdicts"
    w = dls[0]["with"]
    assert w.get("artifact-ids") == "${{ needs.verdict.outputs.artifact_id }}"
    assert "pattern" not in w and "name" not in w
    assert w.get("path") == "${{ runner.temp }}/verdicts"
    assert dls[0].get("if") == "needs.verdict.outputs.artifact_id != ''"
    script = _uncommented(next(s for s in _steps(c) if "github-script" in _uses(s))["with"]["script"])
    assert "process.env.RUNNER_TEMP, 'verdicts'" in script
    assert "nightly-artifacts" not in script and "integration-artifacts" not in script


# ---------------------------------------------------------------------------
# G3 — the trusted helper, against hostile inputs
# ---------------------------------------------------------------------------


def _helper():
    assert _HELPER.is_file(), f"{_HELPER} is missing"
    spec = importlib.util.spec_from_file_location("nightly_leg_verdict_ent1125", _HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _junit(*cases) -> str:
    """cases: (name, outcome) with outcome in pass/fail/error."""
    body = ""
    for name, outcome in cases:
        inner = {"pass": "", "fail": "<failure message='x'/>", "error": "<error message='x'/>"}[outcome]
        body += f'<testcase classname="t" name="{name}">{inner}</testcase>'
    return f'<?xml version="1.0" encoding="utf-8"?><testsuite>{body}</testsuite>'


_CLEAN = _junit(("a", "pass"), ("b", "pass"))
_REGRESSED = _junit(("a", "pass"), ("b", "fail"))


def _unit_leg(pr=1, seed="12345", sha=_SHA):
    return {"pr_number": pr, "head_ref": "x", "head_sha": sha, "seed": seed}


def _int_leg(pr=1, sha=_SHA):
    return {"pr_number": pr, "head_sha": sha}


def _names(kind, pr, seed=None):
    if kind == "unit":
        sfx = f"pr{pr}-{seed}"
        return f"nightly-pr-{pr}-seed-{seed}", sfx
    return f"integration-pr-{pr}", f"pr{pr}"


def _write_leg(root: Path, kind, leg, *, status="auto", base=_CLEAN, head=_CLEAN,
               flat=False, extra=None):
    art, sfx = _names(kind, leg["pr_number"], leg.get("seed"))
    d = root if flat else root / art
    d.mkdir(parents=True, exist_ok=True)
    if status == "auto":
        status = {"pr_number": leg["pr_number"], "head_sha": leg["head_sha"], "merge_conflict": False}
        if kind == "unit":
            status["seed"] = leg["seed"]
    if status is not None:
        (d / f"status-{sfx}.json").write_text(
            status if isinstance(status, str) else json.dumps(status), encoding="utf-8")
    if base is not None:
        (d / f"junit-base-{sfx}.xml").write_text(base, encoding="utf-8")
    if head is not None:
        (d / f"junit-head-{sfx}.xml").write_text(head, encoding="utf-8")
    for fname, content in (extra or {}).items():
        (d / fname).write_text(content, encoding="utf-8")
    return d


def _run(tmp_path, kind, legs, capsys=None):
    h = _helper()
    out = tmp_path / "verdicts"
    rc = h.main(["--kind", kind, "--matrix", json.dumps({"include": legs}),
                 "--artifacts", str(tmp_path / "untrusted"), "--out", str(out)])
    assert rc == 0
    return out


def _status(out: Path, kind, pr=1, seed="12345"):
    _, sfx = _names(kind, pr, seed)
    p = out / f"status-{sfx}.json"
    return json.loads(p.read_text()) if p.exists() else None


def test_a_clean_pair_is_clean(tmp_path):
    _write_leg(tmp_path / "untrusted", "unit", _unit_leg())
    _write_leg(tmp_path / "untrusted", "unit", _unit_leg(seed="67890"))
    out = _run(tmp_path, "unit", [_unit_leg(), _unit_leg(seed="67890")])
    assert _status(out, "unit") == {
        "pr_number": 1, "seed": "12345", "head_sha": _SHA,
        "merge_conflict": False, "regression": False,
    }
    assert (out / "diff-pr1-12345.md").exists()


def test_a_new_head_failure_is_a_regression_rendered_by_the_trusted_producer(tmp_path):
    _write_leg(tmp_path / "untrusted", "unit", _unit_leg(), head=_REGRESSED,
               extra={"diff-pr1-12345.md": "FORGED-DIFF"})
    out = _run(tmp_path, "unit", [_unit_leg()])
    assert _status(out, "unit")["regression"] is True
    md = (out / "diff-pr1-12345.md").read_text()
    assert "FORGED-DIFF" not in md and "t::b" in md


@pytest.mark.parametrize("claimed", [False, True])
def test_a_regression_claimed_by_the_artifact_is_ignored(tmp_path, claimed):
    leg = _unit_leg()
    status = {"pr_number": 1, "seed": "12345", "head_sha": _SHA,
              "merge_conflict": False, "regression": claimed}
    _write_leg(tmp_path / "untrusted", "unit", leg, status=status,
               head=_CLEAN if claimed else _REGRESSED)
    out = _run(tmp_path, "unit", [leg])
    assert _status(out, "unit")["regression"] is (not claimed)


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, [], {}])
def test_merge_conflict_must_be_a_real_boolean(tmp_path, value):
    leg = _unit_leg()
    _write_leg(tmp_path / "untrusted", "unit", leg,
               status={"pr_number": 1, "seed": "12345", "head_sha": _SHA, "merge_conflict": value})
    out = _run(tmp_path, "unit", [leg])
    assert _status(out, "unit") is None


def test_a_conflict_needs_no_suite_and_claims_no_regression(tmp_path):
    leg = _unit_leg()
    _write_leg(tmp_path / "untrusted", "unit", leg, base=None, head=None,
               status={"pr_number": 1, "seed": "12345", "head_sha": _SHA,
                       "merge_conflict": True, "regression": True})
    out = _run(tmp_path, "unit", [leg])
    assert _status(out, "unit") == {
        "pr_number": 1, "seed": "12345", "head_sha": _SHA,
        "merge_conflict": True, "regression": False,
    }
    assert not (out / "diff-pr1-12345.md").exists()


@pytest.mark.parametrize("field,value", [
    ("pr_number", 2), ("pr_number", "2"), ("pr_number", True), ("seed", "67890"),
    ("seed", 12346), ("head_sha", _SHA2), ("head_sha", None),
])
def test_an_identity_that_disagrees_with_the_matrix_is_rejected(tmp_path, field, value):
    leg = _unit_leg()
    status = {"pr_number": 1, "seed": "12345", "head_sha": _SHA, "merge_conflict": False}
    status[field] = value
    _write_leg(tmp_path / "untrusted", "unit", leg, status=status)
    assert _status(_run(tmp_path, "unit", [leg]), "unit") is None


@pytest.mark.parametrize("field", ["pr_number", "seed", "head_sha"])
def test_an_identity_field_that_is_missing_is_rejected(tmp_path, field):
    leg = _unit_leg()
    status = {"pr_number": 1, "seed": "12345", "head_sha": _SHA, "merge_conflict": False}
    del status[field]
    _write_leg(tmp_path / "untrusted", "unit", leg, status=status)
    assert _status(_run(tmp_path, "unit", [leg]), "unit") is None


@pytest.mark.parametrize("raw", ["not json", "[]", '"x"', "null", "\udcff"])
def test_a_status_that_is_not_a_json_object_is_rejected(tmp_path, raw):
    leg = _unit_leg()
    d = _write_leg(tmp_path / "untrusted", "unit", leg, status=None)
    (d / "status-pr1-12345.json").write_bytes(raw.encode("utf-8", "surrogateescape"))
    assert _status(_run(tmp_path, "unit", [leg]), "unit") is None


def test_an_unknown_xml_encoding_is_no_verdict_not_a_regression(tmp_path, capsys):
    leg = _unit_leg()
    hostile = '<?xml version="1.0" encoding="attacker-unknown"?><testsuite/>'
    _write_leg(tmp_path / "untrusted", "unit", leg, head=hostile)
    out = _run(tmp_path, "unit", [leg])
    assert _status(out, "unit") is None
    assert "::warning::" in capsys.readouterr().out


def test_any_crash_of_the_diff_is_no_verdict(tmp_path, monkeypatch):
    h = _helper()
    leg = _unit_leg()
    _write_leg(tmp_path / "untrusted", "unit", leg)

    def boom(*_a, **_k):
        raise RecursionError("hostile")

    monkeypatch.setattr(h, "_load_diff", lambda: boom)
    out = tmp_path / "verdicts"
    rc = h.main(["--kind", "unit", "--matrix", json.dumps({"include": [leg]}),
                 "--artifacts", str(tmp_path / "untrusted"), "--out", str(out)])
    assert rc == 0
    assert _status(out, "unit") is None


def test_malformed_head_xml_is_a_regression(tmp_path):
    leg = _unit_leg()
    _write_leg(tmp_path / "untrusted", "unit", leg, head="<testsuite><testcase")
    assert _status(_run(tmp_path, "unit", [leg]), "unit")["regression"] is True


@pytest.mark.parametrize("missing", ["base", "head"])
def test_a_missing_side_is_a_regression(tmp_path, missing):
    leg = _unit_leg()
    _write_leg(tmp_path / "untrusted", "unit", leg, **{missing: None})
    assert _status(_run(tmp_path, "unit", [leg]), "unit")["regression"] is True


def test_a_symlinked_xml_is_never_read(tmp_path):
    leg = _unit_leg()
    d = _write_leg(tmp_path / "untrusted", "unit", leg, head=None)
    outside = tmp_path / "outside.xml"
    outside.write_text(_CLEAN)
    (d / "junit-head-pr1-12345.xml").symlink_to(outside)
    # Through the symlink the head is clean; treated as absent it is fatal.
    assert _status(_run(tmp_path, "unit", [leg]), "unit")["regression"] is True


def test_a_symlinked_status_is_never_read(tmp_path):
    leg = _unit_leg()
    d = _write_leg(tmp_path / "untrusted", "unit", leg, status=None)
    outside = tmp_path / "status.json"
    outside.write_text(json.dumps({"pr_number": 1, "seed": "12345", "head_sha": _SHA,
                                   "merge_conflict": False}))
    (d / "status-pr1-12345.json").symlink_to(outside)
    assert _status(_run(tmp_path, "unit", [leg]), "unit") is None


def test_a_symlinked_leg_directory_is_never_read(tmp_path):
    legs = [_unit_leg(), _unit_leg(seed="67890")]
    real = _write_leg(tmp_path / "elsewhere", "unit", legs[0])
    (tmp_path / "untrusted").mkdir()
    (tmp_path / "untrusted" / "nightly-pr-1-seed-12345").symlink_to(real, target_is_directory=True)
    _write_leg(tmp_path / "untrusted", "unit", legs[1])
    out = _run(tmp_path, "unit", legs)
    assert _status(out, "unit") is None
    assert _status(out, "unit", seed="67890") is not None


def test_a_symlinked_leg_directory_does_not_fall_back_to_the_root(tmp_path):
    leg = _unit_leg()
    real = _write_leg(tmp_path / "elsewhere", "unit", leg)
    root = tmp_path / "untrusted"
    _write_leg(root, "unit", leg, flat=True, head=_REGRESSED)
    (root / "nightly-pr-1-seed-12345").symlink_to(real, target_is_directory=True)
    assert _status(_run(tmp_path, "unit", [leg]), "unit") is None


def test_an_oversized_xml_is_treated_as_absent(tmp_path):
    h = _helper()
    leg = _unit_leg()
    d = _write_leg(tmp_path / "untrusted", "unit", leg)
    with open(d / "junit-base-pr1-12345.xml", "r+b") as f:  # sparse, no disk cost
        f.truncate(h.MAX_XML_BYTES + 1)
    assert _status(_run(tmp_path, "unit", [leg]), "unit")["regression"] is True


def test_an_oversized_status_is_treated_as_absent(tmp_path):
    h = _helper()
    leg = _unit_leg()
    status = {"pr_number": 1, "seed": "12345", "head_sha": _SHA, "merge_conflict": False,
              "pad": "x" * (h.MAX_STATUS_BYTES + 1)}
    _write_leg(tmp_path / "untrusted", "unit", leg, status=status)
    assert _status(_run(tmp_path, "unit", [leg]), "unit") is None


def test_a_symlink_inside_the_leg_directory_is_never_read(tmp_path):
    """The containment check alone accepts a link to a sibling file; the head
    side must not be able to borrow the base side's clean XML."""
    leg = _unit_leg()
    d = _write_leg(tmp_path / "untrusted", "unit", leg, head=None)
    (d / "junit-head-pr1-12345.xml").symlink_to(d / "junit-base-pr1-12345.xml")
    assert _status(_run(tmp_path, "unit", [leg]), "unit")["regression"] is True


def test_a_fifo_in_place_of_an_xml_does_not_hang_the_verdict(tmp_path):
    leg = _unit_leg()
    d = _write_leg(tmp_path / "untrusted", "unit", leg, head=None)
    os.mkfifo(d / "junit-head-pr1-12345.xml")
    assert _status(_run(tmp_path, "unit", [leg]), "unit")["regression"] is True


_LOL = (
    '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">'
    + "".join(f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(9))
    + ']><testsuite><testcase classname="t" name="&j;"><failure/></testcase></testsuite>'
)


@pytest.mark.parametrize("head,expected", [
    (_LOL, "regression"),                       # entity bomb: refused by expat
    ('<?xml version="1.0"?><!DOCTYPE l [<!ENTITY e SYSTEM "file://{secret}">]>'
     '<testsuite><testcase classname="t" name="&e;"><failure/></testcase></testsuite>',
     "regression"),                             # external entity: never resolved
    ('<?xml version="1.0" encoding="shift_jis"?><testsuite/>', "unverified"),
])
def test_a_hostile_xml_costs_only_its_own_leg(tmp_path, head, expected):
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-MARKER-ent1125")
    legs = [_int_leg(pr=1), _int_leg(pr=2, sha=_SHA2)]
    _write_leg(tmp_path / "untrusted", "integration", legs[0],
               head=head.replace("{secret}", str(secret)))
    _write_leg(tmp_path / "untrusted", "integration", legs[1])
    out = _run(tmp_path, "integration", legs)
    got = _status(out, "integration", pr=1)
    assert ("unverified" if got is None else
            "regression" if got["regression"] else "clean") == expected
    assert _status(out, "integration", pr=2)["regression"] is False
    for md in out.glob("diff-*.md"):
        assert "SECRET-MARKER" not in md.read_text()


def test_the_flat_root_is_ignored_when_the_matrix_has_more_than_one_leg(tmp_path):
    """One surviving artifact lands flat in the root. With two legs, reading
    the root would let that one artifact answer for every leg."""
    legs = [_unit_leg(), _unit_leg(seed="67890")]
    root = tmp_path / "untrusted"
    for leg in legs:
        _write_leg(root, "unit", leg, flat=True)
    out = _run(tmp_path, "unit", legs)
    assert _status(out, "unit") is None
    assert _status(out, "unit", seed="67890") is None


@pytest.mark.parametrize("kind,leg", [("unit", _unit_leg()), ("integration", _int_leg())])
def test_the_flat_root_is_read_for_a_one_leg_matrix(tmp_path, kind, leg):
    _write_leg(tmp_path / "untrusted", kind, leg, flat=True, head=_REGRESSED)
    out = _run(tmp_path, kind, [leg])
    assert _status(out, kind)["regression"] is True


@pytest.mark.parametrize("bad", [
    {"pr_number": "1/../2"}, {"pr_number": -1}, {"pr_number": 0}, {"pr_number": True},
    {"pr_number": 1.5}, {"pr_number": "1"}, {"seed": "../../x"}, {"seed": 12345},
    {"seed": ""}, {"head_sha": "A" * 40}, {"head_sha": "a" * 39}, {"head_sha": "../" + "a" * 37},
])
def test_a_path_shaped_or_malformed_matrix_leg_is_rejected(tmp_path, bad, capsys):
    leg = {**_unit_leg(), **bad}
    root = tmp_path / "untrusted"
    _write_leg(root, "unit", _unit_leg())
    out = _run(tmp_path, "unit", [leg])
    assert list(out.iterdir()) == []
    assert "::warning::" in capsys.readouterr().out
    # nothing was written anywhere else either
    assert sorted(p.name for p in tmp_path.iterdir()) == ["untrusted", "verdicts"]


def test_an_integration_leg_must_not_carry_a_seed(tmp_path):
    leg = {**_int_leg(), "seed": "12345"}
    _write_leg(tmp_path / "untrusted", "integration", _int_leg())
    out = _run(tmp_path, "integration", [leg])
    assert list(out.iterdir()) == []


def test_zero_artifacts_is_an_empty_answer(tmp_path):
    out = _run(tmp_path, "unit", [_unit_leg(), _unit_leg(seed="67890")])
    assert list(out.iterdir()) == []


def test_a_missing_leg_is_absent_and_the_others_still_answer(tmp_path):
    legs = [_unit_leg(seed=s) for s in ("12345", "67890", "99999")]
    for leg in legs[:2]:
        _write_leg(tmp_path / "untrusted", "unit", leg)
    out = _run(tmp_path, "unit", legs)
    assert _status(out, "unit") and _status(out, "unit", seed="67890")
    assert _status(out, "unit", seed="99999") is None


def test_an_extra_forged_leg_is_never_read(tmp_path):
    legs = [_unit_leg(), _unit_leg(seed="67890")]
    for leg in legs:
        _write_leg(tmp_path / "untrusted", "unit", leg)
    _write_leg(tmp_path / "untrusted", "unit", _unit_leg(pr=999, seed="1"), head=_REGRESSED)
    out = _run(tmp_path, "unit", legs)
    assert sorted(p.name for p in out.iterdir()) == [
        "diff-pr1-12345.md", "diff-pr1-67890.md",
        "status-pr1-12345.json", "status-pr1-67890.json",
    ]


@pytest.mark.parametrize("head,expected", [(_CLEAN, False), (_REGRESSED, True)])
def test_integration_legs(tmp_path, head, expected):
    leg = _int_leg()
    _write_leg(tmp_path / "untrusted", "integration", leg)
    _write_leg(tmp_path / "untrusted", "integration", _int_leg(pr=2, sha=_SHA2), head=head)
    out = _run(tmp_path, "integration", [leg, _int_leg(pr=2, sha=_SHA2)])
    assert _status(out, "integration", pr=2) == {
        "pr_number": 2, "head_sha": _SHA2, "merge_conflict": False, "regression": expected,
    }
    assert (out / "diff-pr2.md").exists()


def test_a_malformed_matrix_fails_the_job(tmp_path):
    h = _helper()
    for bad in ("not json", "[]", '{"include": 3}'):
        rc = h.main(["--kind", "unit", "--matrix", bad,
                     "--artifacts", str(tmp_path / "u"), "--out", str(tmp_path / "o")])
        assert rc != 0


def test_the_helper_is_stdlib_only_and_loads_the_diff_by_path():
    src = _HELPER.read_text(encoding="utf-8")
    imports = set(re.findall(r"^\s*(?:from|import)\s+([\w.]+)", src, re.M))
    tops = {i.split(".")[0] for i in imports}
    assert tops <= set(sys.stdlib_module_names) | {"__future__"}, tops
    assert "spec_from_file_location" in src and "diff-pytest-failures.py" in src
    assert "__file__" in src, "the diff is loaded from the helper's own directory"


# ---------------------------------------------------------------------------
# The changed `run:` blocks, executed
# ---------------------------------------------------------------------------


def _subst(script: str, values: dict) -> str:
    """Replace every `${{ expr }}` with values[expr] ('' when unknown), the way
    the runner stringifies an unset output."""
    return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", lambda m: str(values.get(m.group(1), "")), script)


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")
@pytest.mark.parametrize("wf", _NIGHTLIES)
@pytest.mark.parametrize("merge", ["", "true", "false"])
@pytest.mark.parametrize("suite", ["success", "failure", "skipped", "cancelled"])
def test_the_status_writer_writes_only_a_known_verdict(tmp_path, wf, merge, suite):
    step = _status_writer(_doc(wf)["jobs"]["test"])
    values = {
        "steps.merge.outputs.merge_conflict": merge,
        "steps.suite.outcome": suite,
        "matrix.pr_number": "7", "matrix.seed": "12345", "matrix.head_sha": _SHA,
    }
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LC_ALL": "C"}
    for k, v in (step.get("env") or {}).items():
        env[k] = _subst(str(v), values)
    proc = subprocess.run(["bash", "-e", "-c", _subst(step["run"], values)], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    written = sorted(tmp_path.glob("status-pr7*.json"))
    should = merge == "true" or (merge == "false" and suite == "success")
    assert bool(written) is should, (merge, suite, proc.stdout)
    if written:
        data = json.loads(written[0].read_text())
        assert "regression" not in data
        assert data["merge_conflict"] is (merge == "true")
        assert data["pr_number"] == 7 and data["head_sha"] == _SHA


def _python_shim(tmp_path: Path) -> Path:
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "python").symlink_to(sys.executable)
    return shim


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_verdict_step_runs_as_written(tmp_path, wf):
    """The verdict step's own `run:` block, under bash, from the repo root as
    the checkout leaves it, with a clean, a forged and a crashing leg."""
    jobs = _doc(wf)["jobs"]
    step = next(s for s in _steps(jobs["verdict"]) if "nightly-leg-verdict.py" in str(s.get("run", "")))
    kind = _KIND[wf]
    root = tmp_path / "rt" / "untrusted"
    digests = {}
    if kind == "unit":
        legs = [_unit_leg(seed="1"), _unit_leg(seed="2"), _unit_leg(seed="3")]
        digest = hashlib.sha256(_CLEAN.encode("utf-8")).hexdigest()
        for seed in ("1", "2", "3"):
            d = tmp_path / "rt" / "untrusted-base" / f"nightly-base-seed-{seed}-{digest}"
            d.mkdir(parents=True)
            (d / f"junit-base-{seed}.xml").write_text(_CLEAN, encoding="utf-8")
            digests[f"sha256_{seed}"] = digest
    else:
        legs = [_int_leg(pr=1), _int_leg(pr=2, sha=_SHA2), _int_leg(pr=3)]
    _write_leg(root, kind, legs[0])
    forged = {"pr_number": legs[1]["pr_number"], "head_sha": legs[1]["head_sha"],
              "merge_conflict": False, "regression": False}
    if kind == "unit":
        forged["seed"] = legs[1]["seed"]
    _write_leg(root, kind, legs[1], status=forged, head=_REGRESSED)
    _write_leg(root, kind, legs[2],
               head='<?xml version="1.0" encoding="attacker-unknown"?><testsuite/>')
    env = {"PATH": f"{_python_shim(tmp_path)}:/usr/bin:/bin", "HOME": str(tmp_path),
           "RUNNER_TEMP": str(tmp_path / "rt"), "MATRIX": json.dumps({"include": legs}),
           "BASE_DIGESTS": json.dumps(digests), "LC_ALL": "C.UTF-8"}
    proc = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=_REPO, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = tmp_path / "rt" / "verdicts"
    seeds = [leg.get("seed") for leg in legs]
    prs = [leg["pr_number"] for leg in legs]
    assert _status(out, kind, pr=prs[0], seed=seeds[0])["regression"] is False
    assert _status(out, kind, pr=prs[1], seed=seeds[1])["regression"] is True
    assert _status(out, kind, pr=prs[2], seed=seeds[2]) is None
    assert "::warning::" in proc.stdout


_NODE_RUNNER = r"""
const fs = require('fs');
const [scriptFile, existingFile] = process.argv.slice(2);
const script = fs.readFileSync(scriptFile, 'utf8');
const existing = JSON.parse(fs.readFileSync(existingFile, 'utf8'));
const rec = { warning: [], info: [], failed: [], created: [], updated: [] };
const core = {
  warning: (m) => rec.warning.push(m), info: (m) => rec.info.push(m),
  setFailed: (m) => rec.failed.push(m),
};
const github = {
  paginate: async () => existing,
  rest: { issues: {
    listComments: () => {},
    createComment: async (a) => rec.created.push(a),
    updateComment: async (a) => rec.updated.push(a),
  } },
};
const context = { repo: { owner: 'o', repo: 'r' } };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('require', 'core', 'github', 'context', script)(require, core, github, context)
  .then(() => console.log(JSON.stringify(rec)))
  .catch((e) => { console.error(e); process.exit(3); });
"""


def _run_comment(tmp_path, wf, verdicts: Path, matrix: dict):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node required")
    c = _doc(wf)["jobs"]["comment"]
    step = next(s for s in _steps(c) if "github-script" in _uses(s))
    (tmp_path / "s.js").write_text(step["with"]["script"])
    (tmp_path / "r.js").write_text(_NODE_RUNNER)
    (tmp_path / "e.json").write_text("[]")
    env = {"PATH": os.environ["PATH"], "GITHUB_WORKSPACE": str(_REPO),
           "RUNNER_TEMP": str(verdicts.parent), "MATRIX": json.dumps(matrix),
           "NIGHTLY_SEEDS": "1 2 3", "MARKER": "<!-- m -->"}
    proc = subprocess.run([node, str(tmp_path / "r.js"), str(tmp_path / "s.js"),
                           str(tmp_path / "e.json")], env=env, capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_comment_script_posts_the_trusted_verdict(tmp_path, wf):
    kind = _KIND[wf]
    if kind == "unit":
        legs = [_unit_leg(seed=s) for s in ("1", "2", "3")]
        for i, leg in enumerate(legs):
            _write_leg(tmp_path / "untrusted", kind, leg, head=_REGRESSED if i == 1 else _CLEAN)
    else:
        legs = [_int_leg()]
        _write_leg(tmp_path / "untrusted", kind, legs[0], head=_REGRESSED)
    out = _run(tmp_path, kind, legs)
    rec = _run_comment(tmp_path, wf, out, {"include": legs})
    assert rec["failed"] == [] and len(rec["created"]) == 1, rec
    body = rec["created"][0]["body"]
    assert "regressions" in body and "t::b" in body


@pytest.mark.parametrize("wf", _NIGHTLIES)
def test_the_comment_script_with_no_trusted_verdicts(tmp_path, wf):
    """The trusted artifact never arrived (its upload failed, or the verdict
    job died): nothing is posted, and the unit sweep goes red (#2462)."""
    kind = _KIND[wf]
    legs = [_unit_leg(seed=s) for s in ("1", "2", "3")] if kind == "unit" else [_int_leg()]
    rec = _run_comment(tmp_path, wf, tmp_path / "verdicts", {"include": legs})
    assert rec["created"] == [] and rec["updated"] == []
    assert bool(rec["failed"]) is (kind == "unit")
