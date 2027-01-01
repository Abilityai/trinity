"""#5155 — a slow `gemini --version` must not report the CLI as missing.

`GeminiRuntime.is_available()` ran `gemini --version` with a 5 s timeout and
treated the timeout as "not installed". On a loaded host the command takes
6-11 s, so most Gemini turns failed with "Gemini CLI is not available in this
container" although the CLI was installed.

Module under test: docker/base-image/agent_server/services/gemini_runtime.py
"""
from __future__ import annotations

import subprocess

import pytest

from agent_server.services import gemini_runtime

pytestmark = pytest.mark.unit


def _runtime():
    return gemini_runtime.GeminiRuntime.__new__(gemini_runtime.GeminiRuntime)


def test_slow_version_check_still_reports_available(monkeypatch):
    def slow(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(gemini_runtime.subprocess, "run", slow)
    assert _runtime().is_available() is True


def test_missing_cli_is_not_available(monkeypatch):
    def missing(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(gemini_runtime.subprocess, "run", missing)
    assert _runtime().is_available() is False


def test_failing_version_check_is_not_available(monkeypatch):
    monkeypatch.setattr(
        gemini_runtime.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, "", "boom"),
    )
    assert _runtime().is_available() is False
