#!/usr/bin/env python3
"""Zero-test floor for a `node --test` run (#2363).

    python3 scripts/ci/node_test_floor.py npm test

`node --test` exits 0 when its file globs match nothing: it prints `tests 0`
and reports success. A CI job built on it therefore stays green after the
suite has stopped running — a renamed folder, a script edit, a glob the shell
no longer expands — which is the one failure a test gate exists to rule out.

This wrapper runs the command, passes its output through unchanged, and then:

  * exits with the command's own code when that is non-zero (a red suite stays
    red, with the code it chose);
  * exits 1 when the run's summary reports zero tests;
  * exits 1 when the summary reports failed or cancelled tests although the
    command exited 0 — something between the runner and this wrapper discarded
    the exit code (`|| true` in the package's `test` script, for one);
  * exits 1 when tests ran and none passed (every test skipped);
  * exits 1 when it finds no summary line at all. Failing closed is the point:
    if a Node release or a reporter flag changes the summary's shape, the job
    goes red and names this file, instead of passing unread.

It is a wrapper rather than `npm test | tee log; grep log` because a GitHub
`run:` step without an explicit `shell:` is `bash -e` with no `pipefail` — the
pipe would replace the suite's exit code with `tee`'s and turn every failure
green.

The summary lines are `# tests N` / `# pass N` / `# fail N` under the tap
reporter (what Node 22 prints when stdout is not a terminal) and `ℹ tests N`
… under spec (what Node 24 prints there). A test's own stdout can contain a
line of the same shape, so for each field the LAST match wins: the runner
prints its summary after everything else.

The floor is "more than zero ran and passed", not "the expected number": a
test file that defines no test still counts as one passing test. Which files
the globs reach is checked statically by
tests/unit/test_2363_node_version_parity.py, which also runs this script
against every output shape above.

Stdlib only; runs on the runner's own python3.
"""
from __future__ import annotations

import re
import subprocess
import sys

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# `# tests 341` (tap) / `ℹ tests 341` (spec), at column zero, nothing after.
_SUMMARY_RE = re.compile(r"^(?:#|ℹ) (tests|pass|fail|cancelled) (\d+)\s*$")


def summary_field(line: str) -> tuple[str, int] | None:
    """(field, count) if `line` is one of the runner's summary lines, else None."""
    match = _SUMMARY_RE.match(_ANSI_RE.sub("", line).rstrip("\r\n"))
    return (match.group(1), int(match.group(2))) if match else None


def _fail(message: str) -> None:
    print(f"::error::node_test_floor: {message}", file=sys.stderr, flush=True)


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: node_test_floor.py <command> [args...]", file=sys.stderr)
        return 2

    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as exc:
        _fail(f"could not run {argv[0]!r}: {exc}")
        return 127

    counts: dict[str, int] = {}
    out = sys.stdout.buffer
    assert proc.stdout is not None
    for raw in proc.stdout:
        out.write(raw)
        out.flush()
        found = summary_field(raw.decode("utf-8", "replace"))
        if found is not None:
            counts[found[0]] = found[1]

    code = proc.wait()
    if code:
        # A child killed by signal N reports -N; the shell convention is 128+N.
        return code if code > 0 else 128 - code
    count = counts.get("tests")
    if count is None:
        _fail(
            "the command exited 0 but printed no `tests N` summary line, so the "
            "number of tests it ran is unknown. If the reporter's output changed, "
            "teach scripts/ci/node_test_floor.py the new line."
        )
        return 1
    if count == 0:
        _fail(
            "the command exited 0 after running ZERO tests. The test globs match "
            "nothing — a green run here would prove nothing."
        )
        return 1
    failed, cancelled = counts.get("fail", 0), counts.get("cancelled", 0)
    if failed or cancelled:
        _fail(
            f"the command exited 0 but its summary reports {failed} failed and "
            f"{cancelled} cancelled tests. Something is discarding the suite's "
            "exit code — look for `|| true`, `; exit 0` or a pipe in the test script."
        )
        return 1
    if counts.get("pass") == 0:
        _fail(
            f"the command ran {count} tests and passed none of them — every "
            "test was skipped."
        )
        return 1
    print(f"node_test_floor: {count} tests ran", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
