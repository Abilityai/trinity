"""abilityai/trinity-enterprise#1729 — the workflow that holds an in-app issue
out of the backlog and tells a maintainer about a burst stays in the one shape
that is safe for an `issues` workflow holding a write token.

An in-app issue's title and body are text from whoever filed the report. The
workflow must never put that text into a shell or a script, must run only the
default branch's own code, and must hold no more access than labelling and
assigning issues needs. Its decisions are executed by
`src/frontend/tests/unit/inAppReportNotice1729.spec.js`; this file pins the
workflow around them.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "in-app-report-notice.yml"
SCRIPT = REPO / "scripts" / "ci" / "in-app-report-notice.js"
SHA_PIN = re.compile(r"^[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-f]{40}$")


def _doc() -> dict[Any, Any]:
    doc: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return doc


def _triggers(doc: dict[Any, Any]) -> Any:
    # YAML 1.1 parses a bare `on:` key as the boolean True.
    return doc.get("on") if "on" in doc else doc[True]


def _job() -> dict[str, Any]:
    jobs = _doc()["jobs"]
    assert len(jobs) == 1, "one job: hold the issue, then count the burst"
    job: dict[str, Any] = next(iter(jobs.values()))
    return job


def _steps() -> list[dict[str, Any]]:
    return [s for s in _job()["steps"] if isinstance(s, dict)]


def _js_code(text: str) -> str:
    """Source with comments removed, so prose cannot satisfy or trip a check."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("//")
    )


def test_runs_only_when_an_issue_is_opened() -> None:
    assert _triggers(_doc()) == {"issues": {"types": ["opened"]}}


def test_runs_only_for_in_app_issues() -> None:
    assert (
        _job()["if"].replace(" ", "")
        == "contains(github.event.issue.labels.*.name,'source:in-app')"
    )


def test_token_can_read_code_and_write_issues_only() -> None:
    assert _doc()["permissions"] == {"contents": "read", "issues": "write"}
    assert "permissions" not in _job(), "no job may widen the token"


def test_every_action_is_pinned_to_a_full_commit() -> None:
    uses = [s["uses"] for s in _steps() if "uses" in s]
    assert uses, "the workflow runs actions"
    for ref in uses:
        assert SHA_PIN.match(ref), f"{ref} is not pinned to a full commit SHA"


def test_no_shell_step_and_no_secret() -> None:
    assert not any("run" in s for s in _steps()), "no `run:` step"
    assert "secrets." not in WORKFLOW.read_text(encoding="utf-8")


def test_nothing_from_the_event_reaches_a_script() -> None:
    for step in _steps():
        for value in [*step.get("with", {}).values(), *step.get("env", {}).values()]:
            assert "github.event" not in str(value), (
                f"step {step.get('name')!r} interpolates the event"
            )
    env = next(s for s in _steps() if "actions/github-script@" in s["uses"])["env"]
    assert env == {"IN_APP_REPORT_NOTIFY": "${{ vars.IN_APP_REPORT_NOTIFY }}"}


def test_checkout_keeps_no_credentials_and_fetches_only_the_script() -> None:
    checkout = next(s for s in _steps() if s["uses"].startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["sparse-checkout"] == "scripts/ci/in-app-report-notice.js"


def test_the_script_step_runs_the_tested_module() -> None:
    script = next(s for s in _steps() if "actions/github-script@" in s["uses"])["with"][
        "script"
    ]
    assert "scripts/ci/in-app-report-notice.js" in script
    assert SCRIPT.is_file()


def test_the_module_never_reads_the_issue_text() -> None:
    code = _js_code(SCRIPT.read_text(encoding="utf-8"))
    for field in (".title", ".body", "['title']", "['body']", '["title"]', '["body"]'):
        assert field not in code, f"the module reads {field}"
