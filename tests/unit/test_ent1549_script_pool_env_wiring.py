"""
The script runner's pool size reaches the backend container (trinity-enterprise#1549).

`script_playbook_service._pool_size()` resolves `script_runner_pool_size`
system_settings row -> `SCRIPT_RUNNER_POOL_SIZE` env -> 8. The env leg was read
in code but forwarded by no compose file and named nowhere in `.env.example`,
so an operator who set it in `.env` changed nothing (the #1039/#1056
packaging class).

It is wired the way the ent#671 fallbacks are: forwarded by every compose
file that launches the backend with an EMPTY default, so an unset variable
reaches the container unset and the code default answers, and commented out
in `.env.example`, which `start.sh` copies to `.env` on a fresh install.

The compose and `.env.example` reads are over raw files whose live consumer is
`docker compose` itself; the `_pool_size()` cases execute the reader on the
value an empty-default forward delivers.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_VAR = "SCRIPT_RUNNER_POOL_SIZE"
_BACKEND_COMPOSE = ("docker-compose.yml", "docker-compose.prod.yml", "docker-compose.hosted.yml")


@pytest.mark.parametrize("compose", _BACKEND_COMPOSE)
def test_every_backend_compose_forwards_it_with_an_empty_default(compose):
    text = (_ROOT / compose).read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if re.match(rf"^\s*-\s*{_VAR}=", ln)]
    assert len(lines) == 1, f"{compose}: expected one `- {_VAR}=...` line, found {lines}"
    assert re.match(rf"^\s*-\s*{_VAR}=\$\{{{_VAR}:-\}}(\s|$)", lines[0]), lines[0]


def test_env_example_names_it_commented_out():
    lines = (_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert any(re.match(rf"^#\s*{_VAR}=8\s*$", ln) for ln in lines), (
        f".env.example must name {_VAR} commented out, so a fresh .env leaves it unset")
    assert not any(re.match(rf"^\s*{_VAR}=", ln) for ln in lines)


@pytest.fixture
def svc(monkeypatch):
    from database import db
    from services import script_playbook_service
    monkeypatch.setattr(db, "get_setting_value", lambda key, default=None: None, raising=False)
    return script_playbook_service


def test_an_empty_forwarded_value_reads_as_unset(svc, monkeypatch):
    monkeypatch.setenv(_VAR, "")
    assert svc._pool_size() == svc.DEFAULT_POOL_SIZE == 8


def test_a_value_set_in_env_is_the_pool_size(svc, monkeypatch):
    monkeypatch.setenv(_VAR, "16")
    assert svc._pool_size() == 16


def test_the_settings_row_wins_over_env(svc, monkeypatch):
    from database import db
    monkeypatch.setenv(_VAR, "16")
    monkeypatch.setattr(db, "get_setting_value",
                        lambda key, default=None: "4" if key == "script_runner_pool_size" else None,
                        raising=False)
    assert svc._pool_size() == 4
