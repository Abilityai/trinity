"""Per-leg verdicts for the nightly PR sweeps, computed where PR code never ran.

abilityai/trinity-enterprise#1125. `backend-unit-nightly.yml` and
`integration-nightly.yml` run each open PR's merged tree in a `test` job. That
job's output is the PR's own work: anything it wrote (its status JSON, its
JUnit XML, the artifact itself) is data from the code under test. This script
runs in a separate `verdict` job that checked out only this workflow's commit
and installed nothing, and it turns that data into the status files the
`comment` job publishes.

Rules, each one a reason this file exists:

  * Leg identity (PR number, seed, head SHA) comes only from the trusted
    `discover` matrix, and is validated before any path is built from it.
  * The artifact supplies exactly one fact, `merge_conflict`, which must be a
    JSON boolean. A `regression` field in it is ignored: the regression verdict
    is recomputed here from the two JUnit XMLs with `diff-pytest-failures.py`,
    loaded from this script's own directory.
  * A file is read only if it is a regular file (not a symlink), lies inside
    its leg directory, and is under a size cap. Otherwise it counts as absent.
  * `download-artifact` puts a lone matched artifact directly in the target
    directory. That flat root is read only when the matrix has exactly one
    leg, so one surviving artifact can never answer for several legs.
  * A crash of the diff (for example an XML declaring an unknown encoding) is
    "no verdict": no status is written and the comment job reports the PR as
    unverified. Only the diff's own exit codes mean clean (0) or regression
    (1); a whole side missing stays fail-closed, as before.
  * `--base-artifacts` with `--base-digests` (unit only): the base side is
    the `base` job's runs, never the PR leg's own artifact, which ran the PR
    and cannot supply the baseline it is judged against. A base run counts
    only if its SHA-256 equals the digest the `base` job reported for its seed
    (`{"sha256_<seed>": "<hex>"}`, a job output no PR leg can set); any PR leg
    can upload an artifact under the base runs' pattern, so the name proves
    nothing. Every PR leg is diffed against the union of all verified base
    runs. A base run that is missing (no digest, or nothing downloaded) is
    left out and the diff reports itself degraded. Fewer base runs can only
    add failures, so a clean verdict still holds, but a regression does not:
    it may be a failure `dev` shows only under the lost seed, so that leg
    gets no status (unverified). With no base run left, no leg that needs a
    diff gets a status. A base run that does not match its digest was
    replaced after upload: then no leg gets a pass or a regression that
    night, only "unverified" (a merge conflict needs no base and is still
    reported), and the exit code is 3.

Writes `status-pr<N>[-<seed>].json` and `diff-pr<N>[-<seed>].md` into --out.
Exits 0 when it could judge the matrix (whatever the verdicts), 2 when the
trusted matrix itself is unusable, 3 when it judged the matrix but a base run
failed its digest check. Stdlib only; run it with `python -I`.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import NamedTuple

MAX_STATUS_BYTES = 64 * 1024
MAX_XML_BYTES = 50 * 1024 * 1024

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_SEED_RE = re.compile(r"[0-9]{1,20}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def warn(msg: str) -> None:
    print(f"::warning::{msg}", flush=True)


def _load_diff():
    """`diff()` from the diff script beside this file (never from sys.path)."""
    path = Path(__file__).resolve().parent / "diff-pytest-failures.py"
    name = "_nightly_leg_verdict_dpf"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    # @dataclass resolves its module through sys.modules while the class body
    # runs; registered only for the load, so nothing is left behind.
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    return mod.diff


def _is_pos_int(v) -> bool:
    return type(v) is int and v > 0


def _leg_names(kind: str, pr: int, seed: str | None) -> tuple[str, str]:
    """(artifact name, file suffix), exactly as the `test` job names them."""
    if kind == "unit":
        return f"nightly-pr-{pr}-seed-{seed}", f"pr{pr}-{seed}"
    return f"integration-pr-{pr}", f"pr{pr}"


def _inside(child: Path, parent: Path) -> bool:
    try:
        Path(os.path.realpath(child)).relative_to(os.path.realpath(parent))
        return True
    except ValueError:
        return False


def _real_dir(p: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(p).st_mode)
    except OSError:
        return False


def _safe_file(leg_dir: Path, name: str, cap: int) -> Path | None:
    p = leg_dir / name
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        warn(f"{name}: not a regular file, ignored")
        return None
    if not _inside(p, leg_dir):
        warn(f"{name}: resolves outside its leg directory, ignored")
        return None
    if st.st_size > cap:
        warn(f"{name}: {st.st_size} bytes is over the {cap}-byte cap, ignored")
        return None
    return p


class BaseRuns(NamedTuple):
    verified: list      # paths whose bytes match the reported digest
    lost: list          # seeds with no digest or no downloaded run
    tampered: list      # seeds whose downloaded run does not match its digest


def base_runs(base_root: Path, digests: dict, seeds: list) -> BaseRuns:
    """The `base` job's runs for these seeds, checked against its digests."""
    verified, lost, tampered = [], [], []
    for seed in seeds:
        want = digests.get(f"sha256_{seed}")
        if not (isinstance(want, str) and _DIGEST_RE.fullmatch(want)):
            warn(f"base seed {seed}: the base job reported no digest, this base run is left out")
            lost.append(seed)
            continue
        name = f"junit-base-{seed}.xml"
        # `verdict` downloads each run by this exact name into a directory of
        # the same name; nothing is read from anywhere else.
        art = base_root / f"nightly-base-seed-{seed}-{want}"
        found = None
        if os.path.lexists(art):
            if _real_dir(art) and _inside(art, base_root):
                found = _safe_file(art, name, MAX_XML_BYTES)
            else:
                warn(f"base seed {seed}: artifact directory is not a plain directory, ignored")
        if found is None:
            warn(f"base seed {seed}: no base run was downloaded, this base run is left out")
            lost.append(seed)
            continue
        if hashlib.sha256(found.read_bytes()).hexdigest() != want:
            print(f"::error::base seed {seed}: the downloaded base run does not match the digest "
                  "the base job reported; it was replaced after upload", flush=True)
            tampered.append(seed)
            continue
        verified.append(found)
    return BaseRuns(verified, lost, tampered)


def _same(value, expected) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    return str(value) == str(expected)


def judge_leg(kind, entry, root: Path, flat_ok: bool, out: Path, diff,
              bases: BaseRuns | None = None) -> str:
    """Write this leg's trusted status (and diff). Returns what happened."""
    pr, sha, seed = entry.get("pr_number"), entry.get("head_sha"), entry.get("seed")
    label = f"PR {pr!r}" + (f" seed {seed!r}" if seed is not None else "")
    if not _is_pos_int(pr):
        warn(f"{label}: matrix pr_number is not a positive integer, leg skipped")
        return "rejected"
    if not (isinstance(sha, str) and _SHA_RE.fullmatch(sha)):
        warn(f"{label}: matrix head_sha is not a 40-char hex SHA, leg skipped")
        return "rejected"
    if kind == "unit":
        if not (isinstance(seed, str) and _SEED_RE.fullmatch(seed)):
            warn(f"{label}: matrix seed is not a decimal string, leg skipped")
            return "rejected"
    elif "seed" in entry:
        warn(f"{label}: an integration leg carries no seed, leg skipped")
        return "rejected"

    art, sfx = _leg_names(kind, pr, seed)
    leg_dir = root / art
    if os.path.lexists(leg_dir):
        if not _real_dir(leg_dir) or not _inside(leg_dir, root):
            warn(f"{label}: artifact directory is not a plain directory, leg skipped")
            return "absent"
    elif flat_ok and _real_dir(root):
        leg_dir = root
    else:
        warn(f"{label}: no artifact, PR stays unverified")
        return "absent"

    status_path = _safe_file(leg_dir, f"status-{sfx}.json", MAX_STATUS_BYTES)
    if status_path is None:
        warn(f"{label}: no usable status, PR stays unverified")
        return "absent"
    try:
        status = json.loads(status_path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        warn(f"{label}: status does not parse ({type(exc).__name__}), leg skipped")
        return "rejected"
    if not isinstance(status, dict):
        warn(f"{label}: status is not a JSON object, leg skipped")
        return "rejected"
    expected = {"pr_number": pr, "head_sha": sha}
    if kind == "unit":
        expected["seed"] = seed
    for key, want in expected.items():
        if not _same(status.get(key), want) or (key == "pr_number" and type(status.get(key)) is not int):
            warn(f"{label}: status {key} disagrees with the matrix, leg skipped")
            return "rejected"
    conflict = status.get("merge_conflict")
    if type(conflict) is not bool:
        warn(f"{label}: merge_conflict is not a boolean, leg skipped")
        return "rejected"

    regression = False
    if not conflict:
        absent_dir = out / ".absent"  # never created: a path that does not exist
        sides = []
        for side in ("base", "head"):
            name = f"junit-{side}-{sfx}.xml"
            if side == "base" and bases is not None:
                if bases.tampered:
                    warn(f"{label}: a base run failed its digest check tonight, PR stays unverified")
                    return "absent"
                if not bases.verified:
                    warn(f"{label}: no verified base run for any seed, PR stays unverified")
                    return "absent"
                sides.append(bases.verified + [absent_dir / f"junit-base-{s}.xml" for s in bases.lost])
                continue
            sides.append([_safe_file(leg_dir, name, MAX_XML_BYTES) or absent_dir / name])
        try:
            md, rc = diff(sides[0], sides[1])
        except Exception as exc:  # noqa: BLE001 — any crash is "no verdict"
            warn(f"{label}: the diff could not run ({type(exc).__name__}), PR stays unverified")
            return "crashed"
        if rc not in (0, 1):
            warn(f"{label}: the diff returned {rc!r}, PR stays unverified")
            return "crashed"
        if rc == 1 and bases is not None and bases.lost:
            # Fewer base runs can only add failures: a clean verdict holds, a
            # regression may be a failure `dev` shows only under a lost seed.
            warn(f"{label}: regression withheld, the base run for seed(s) {', '.join(bases.lost)} "
                 "was lost and may have shown it as a dev failure; PR stays unverified")
            return "absent"
        regression = rc == 1
        (out / f"diff-{sfx}.md").write_text(md + "\n", encoding="utf-8")

    trusted = {"pr_number": pr}
    if kind == "unit":
        trusted["seed"] = seed
    trusted.update(head_sha=sha, merge_conflict=conflict, regression=regression)
    (out / f"status-{sfx}.json").write_text(json.dumps(trusted) + "\n", encoding="utf-8")
    verdict = "merge_conflict" if conflict else ("regression" if regression else "clean")
    print(f"{label}: {verdict}", flush=True)
    return verdict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kind", choices=("unit", "integration"), required=True)
    ap.add_argument("--matrix", required=True, help="the trusted discover matrix (JSON)")
    ap.add_argument("--artifacts", type=Path, required=True, help="downloaded, untrusted")
    ap.add_argument("--base-artifacts", type=Path, default=None,
                    help="unit only: the base job's runs, downloaded, untrusted")
    ap.add_argument("--base-digests", default=None,
                    help="unit only: the base job's outputs as JSON, trusted")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    if (args.base_artifacts is None) != (args.base_digests is None):
        print("::error::--base-artifacts and --base-digests go together", flush=True)
        return 2
    if args.base_artifacts is not None and args.kind != "unit":
        print("::error::--base-artifacts applies to unit legs only", flush=True)
        return 2

    try:
        matrix = json.loads(args.matrix)
        legs = matrix["include"]
        if not isinstance(legs, list) or not all(isinstance(e, dict) for e in legs):
            raise TypeError("include is not a list of objects")
    except (ValueError, KeyError, TypeError) as exc:
        print(f"::error::the discover matrix is unusable: {exc}", flush=True)
        return 2

    args.out.mkdir(parents=True, exist_ok=True)
    root = Path(os.path.abspath(args.artifacts))
    bases = None
    if args.base_artifacts is not None:
        try:
            digests = json.loads(args.base_digests)
            if not isinstance(digests, dict):
                raise TypeError("not a JSON object")
        except (ValueError, TypeError) as exc:
            print(f"::error::the base digests are unusable: {exc}", flush=True)
            return 2
        # Every seed the sweep ran, from the trusted matrix and the digests.
        seeds = sorted({e.get("seed") for e in legs
                        if isinstance(e.get("seed"), str) and _SEED_RE.fullmatch(e["seed"])}
                       | {k[len("sha256_"):] for k in digests
                          if isinstance(k, str) and re.fullmatch(r"sha256_[0-9]{1,20}", k)})
        bases = base_runs(Path(os.path.abspath(args.base_artifacts)), digests, seeds)
    diff = _load_diff()
    flat_ok = len(legs) == 1
    for entry in legs:
        judge_leg(args.kind, entry, root, flat_ok, args.out, diff, bases)
    return 3 if bases is not None and bases.tampered else 0


if __name__ == "__main__":
    sys.exit(main())
