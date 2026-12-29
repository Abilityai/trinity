"""trinity-enterprise#1350 — the managed model source seam carries OpenCode.

T-O1  With no provider registered, create, recreate, rebuild and the matcher
      produce exactly `dev`'s env for both Claude Code and OpenCode: compared
      byte for byte with a golden captured from unmodified `dev` code
      (`fixtures/ent1350_no_provider_env_golden.json`).
T-O2  A provider + an OpenCode agent on the source: the generic names, the
      marker, the other payers' keys blanked, no instance provider env — at
      create, recreate and rebuild, and all three agree.
T-O3  The matcher accepts that container (no recreate loop), and sees drift
      when the instance's OpenRouter key comes back into it.
T-O4  Leaving the source gives the agent back the env a create builds for it
      off the source, and the next starts recreate nothing.
T-O5  A provider + a Claude Code agent with a row is still refused.
T-O6  `would_manage`: False with no provider / no hook / the system agent / a
      raising provider; the provider's answer otherwise.

Related flow: docs/memory/feature-flows/agent-lifecycle.md
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_harness`

import pytest  # noqa: E402

from _ent1350_harness import (  # noqa: E402
    OLLAMA, OR_KEY, PLATFORM_KEY, REAL_MODULES, SUB_TOKEN, Provider, create_env, matches, msp,
    opencode_managed_env, rebuild_env, recreate_env, settings,
)

pytestmark = pytest.mark.unit

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "ent1350_no_provider_env_golden.json").read_text())
STALE = {"ANTHROPIC_API_KEY": "stale-a", "CLAUDE_CODE_OAUTH_TOKEN": "stale-o",
         "OPENROUTER_API_KEY": "stale-or", "KEEP": "1"}


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    for name, module in REAL_MODULES.items():
        monkeypatch.setitem(sys.modules, name, module)
    msp.clear_provider()
    settings(monkeypatch)
    # "No provider" here is the install without the edition: with the edition
    # present it is refused instead (test_ent1893_model_source_kept.py).
    monkeypatch.setattr(msp, "_edition_present", lambda: False)
    yield
    msp.clear_provider()


# --------------------------------------------------------------------------- #
# T-O1 — no provider: byte-identical to dev, both runtimes
# --------------------------------------------------------------------------- #
_DB = [{"platform": True}, {"platform": False}, {"subscription": "sub-1"}]


@pytest.mark.parametrize("runtime", ["claude-code", "opencode"])
@pytest.mark.parametrize("db_kw", _DB, ids=["platform", "none", "sub"])
def test_rebuild_and_recreate_without_provider_are_devs(monkeypatch, runtime, db_kw):
    key = json.dumps(db_kw)
    assert rebuild_env(monkeypatch, "scout", runtime, start=STALE, **db_kw) == GOLDEN[f"rebuild|{runtime}|{key}"]
    got = recreate_env(monkeypatch, "scout", dict(STALE, AGENT_RUNTIME=runtime), **db_kw)
    assert got == GOLDEN[f"recreate|{runtime}|{key}"]


@pytest.mark.parametrize("runtime", ["claude-code", "opencode"])
@pytest.mark.parametrize("auto", [True, False])
def test_create_without_provider_is_devs(monkeypatch, runtime, auto):
    env, assigned = create_env(monkeypatch, "scout", runtime, auto_sub=auto)
    assert {"env": env, "assigned": assigned} == GOLDEN[f"create|{runtime}|{auto}"]


@pytest.mark.parametrize("runtime,env", [
    ("claude-code", {"ANTHROPIC_API_KEY": PLATFORM_KEY}),
    ("opencode", {"OPENROUTER_API_KEY": OR_KEY}),
])
def test_matcher_without_provider_is_devs(monkeypatch, runtime, env):
    assert matches(monkeypatch, env, runtime, platform=True) is GOLDEN[f"match|{runtime}"]


def test_no_provider_would_manage_is_false():
    assert msp.would_manage("scout", "opencode", None) is False


# --------------------------------------------------------------------------- #
# T-O2 — OpenCode on the source: one payer, three sites agree
# --------------------------------------------------------------------------- #
_SOURCE_NAMES = set(opencode_managed_env()) | {"OPENCODE_DEFAULT_PROVIDER_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"}


def _source_part(env):
    return {k: v for k, v in env.items() if k in _SOURCE_NAMES}


def test_create_puts_an_opencode_agent_on_the_source(monkeypatch):
    msp.register_provider(Provider())
    env, assigned = create_env(monkeypatch, "scout", "opencode", auto_sub=True)
    assert _source_part(env) == opencode_managed_env()
    assert assigned is None


@pytest.mark.parametrize("db_kw", _DB, ids=["platform", "none", "sub"])
def test_recreate_and_rebuild_agree_with_create(monkeypatch, db_kw):
    msp.register_provider(Provider())
    old = dict(STALE, AGENT_RUNTIME="opencode", OPENCODE_DEFAULT_PROVIDER_BASE_URL=OLLAMA)
    assert _source_part(recreate_env(monkeypatch, "scout", old, **db_kw)) == opencode_managed_env()
    assert _source_part(rebuild_env(monkeypatch, "scout", "opencode", start=old, **db_kw)) == opencode_managed_env()


def test_a_provider_cannot_set_the_payer_keys():
    msp.register_provider(Provider())
    env = msp.agent_env("scout", "opencode")
    assert env["OPENROUTER_API_KEY"] == "" and env["ANTHROPIC_API_KEY"] == ""


# --------------------------------------------------------------------------- #
# T-O3 — the matcher converges, and sees the instance key coming back
# --------------------------------------------------------------------------- #
def test_matcher_accepts_the_managed_opencode_container(monkeypatch):
    msp.register_provider(Provider())
    env, _ = create_env(monkeypatch, "scout", "opencode")
    assert matches(monkeypatch, env, "opencode", platform=True) is True


@pytest.mark.parametrize("name,value", [
    ("OPENROUTER_API_KEY", OR_KEY), ("ANTHROPIC_API_KEY", PLATFORM_KEY),
    ("OPENCODE_DEFAULT_PROVIDER_BASE_URL", OLLAMA), ("CLAUDE_CODE_OAUTH_TOKEN", SUB_TOKEN),
])
def test_matcher_sees_another_payer_in_a_managed_container(monkeypatch, name, value):
    msp.register_provider(Provider())
    env = dict(opencode_managed_env(), **{name: value})
    assert matches(monkeypatch, env, "opencode", platform=True) is False


def test_matcher_sees_a_level_change(monkeypatch):
    msp.register_provider(Provider(tier="level-c"))
    assert matches(monkeypatch, opencode_managed_env("level-b"), "opencode") is False


# --------------------------------------------------------------------------- #
# T-O4 — leaving restores the instance provider env
# --------------------------------------------------------------------------- #
def test_leaving_restores_the_instance_provider_env(monkeypatch):
    msp.register_provider(Provider(managed=()))
    old = dict(opencode_managed_env(), AGENT_RUNTIME="opencode")
    env = recreate_env(monkeypatch, "scout", old, platform=True)
    assert env["OPENROUTER_API_KEY"] == OR_KEY
    assert env["OPENCODE_DEFAULT_PROVIDER_BASE_URL"] == OLLAMA
    assert not any(k.startswith("TRINITY_MODEL_SOURCE") for k in env)
    assert env["ANTHROPIC_API_KEY"] == PLATFORM_KEY


_PAYERS = ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "OPENCODE_DEFAULT_PROVIDER_BASE_URL",
           "CLAUDE_CODE_OAUTH_TOKEN")


@pytest.mark.parametrize("anthropic,openrouter", [
    (PLATFORM_KEY, ""), ("", OR_KEY), (PLATFORM_KEY, OR_KEY), ("", "")],
    ids=["anthropic", "openrouter", "both", "neither"])
@pytest.mark.parametrize("use_platform", [True, False], ids=["platform", "own"])
def test_join_leave_then_starts_recreate_nothing(monkeypatch, anthropic, openrouter, use_platform):
    import _ent1350_harness as harness

    monkeypatch.setattr(harness, "PLATFORM_KEY", anthropic)
    settings(monkeypatch, openrouter=openrouter, base_url="")

    def start(env):
        """One start: a recreate when the matcher sees drift, as `start_agent_internal`."""
        if matches(monkeypatch, env, "opencode", platform=use_platform):
            return env, False
        return recreate_env(monkeypatch, "scout", env, platform=use_platform), True

    created = dict(create_env(monkeypatch, "scout", "opencode")[0], AGENT_RUNTIME="opencode")
    provider = Provider()
    msp.register_provider(provider)
    joined, recreated = start(created)
    assert recreated and _source_part(joined) == opencode_managed_env()
    assert start(joined) == (joined, False)

    provider.managed.clear()
    left, recreated = start(joined)
    assert recreated and not msp.has_leftover(left)
    expected = {k: created[k] for k in _PAYERS if k in created}
    if not use_platform:
        # The owner turned the platform key off: it is not handed back.
        expected.pop("ANTHROPIC_API_KEY")
    assert {k: left[k] for k in _PAYERS if k in left} == expected
    assert start(left) == (left, False)
    assert start(left) == (left, False)


def test_a_recreate_off_the_source_still_leaves_the_agents_own_key(monkeypatch):
    """Only a leave writes the platform key: any other recreate is `dev`'s."""
    msp.register_provider(Provider(managed=()))
    env = recreate_env(monkeypatch, "scout", {"AGENT_RUNTIME": "opencode", "ANTHROPIC_API_KEY": "own"}, platform=True)
    assert env["ANTHROPIC_API_KEY"] == "own"
    assert "ANTHROPIC_API_KEY" not in recreate_env(monkeypatch, "scout", {"AGENT_RUNTIME": "opencode"}, platform=True)


# --------------------------------------------------------------------------- #
# T-O5 — Claude Code stays refused
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("runtime", ["claude-code", "claude", None])
def test_a_claude_code_row_is_still_refused(runtime):
    msp.register_provider(Provider())
    with pytest.raises(msp.ModelSourceUnavailable):
        msp.agent_env("scout", runtime)


# --------------------------------------------------------------------------- #
# T-O6 — would_manage
# --------------------------------------------------------------------------- #
def test_would_manage_asks_the_provider():
    p = Provider(wm=True)
    msp.register_provider(p)
    assert msp.would_manage("scout", "opencode", None) is True
    assert ("would_manage", "scout", "opencode") in p.calls


def test_would_manage_is_false_for_the_system_agent_a_missing_hook_or_a_failure():
    p = Provider(wm=True)
    msp.register_provider(p)
    assert msp.would_manage("trinity-system", "opencode", None) is False

    class _NoHook(Provider):
        would_manage = None
    msp.register_provider(_NoHook())
    assert msp.would_manage("scout", "opencode", None) is False

    class _Raises(Provider):
        def would_manage(self, *a):
            raise RuntimeError("db down")
    msp.register_provider(_Raises())
    assert msp.would_manage("scout", "opencode", None) is False
