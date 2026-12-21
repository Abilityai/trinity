"""trinity-enterprise#1350 — the create path: default-runtime hook (D8),
`require_ready` that knows the source will pay (D9), and an OpenCode agent's
level for a turn that names none (E4).

D8  `runtime_catalog.get_default_runtime`: stored admin row → the registered
    default-runtime provider → Claude Code. A provider answering None, an
    unknown runtime or raising leaves the public default. No provider: dev.
D9  `crud._check_runtime` on OpenCode with nothing connected: refused 400 as
    on dev unless the provider says the create will be on the source.
E4  `agent_model_service` gives a managed OpenCode agent its level; any other
    OpenCode agent gets dev's answer.

Related flow: docs/memory/feature-flows/agent-lifecycle.md
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_harness`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_harness import REAL_MODULES, Provider, msp, real_catalog, real_crud, settings  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    for name, module in REAL_MODULES.items():
        monkeypatch.setitem(sys.modules, name, module)
    msp.clear_provider()
    real_catalog.clear_default_runtime_provider()
    yield
    msp.clear_provider()
    real_catalog.clear_default_runtime_provider()


def _stored(monkeypatch, value):
    db = SimpleNamespace(get_setting_value=lambda key, default=None: value)
    monkeypatch.setattr(real_catalog, "db", db)


# --------------------------------------------------------------------------- #
# D8 — the default-runtime hook
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("stored,expected", [(None, "claude-code"), ("codex", "codex"), ("bogus", "claude-code")])
def test_no_provider_default_is_devs(monkeypatch, stored, expected):
    _stored(monkeypatch, stored)
    assert real_catalog.get_default_runtime() == expected


def test_the_provider_answers_when_no_row_is_stored(monkeypatch):
    _stored(monkeypatch, None)
    real_catalog.register_default_runtime_provider(lambda: "opencode")
    assert real_catalog.get_default_runtime() == "opencode"


def test_an_admin_row_still_wins(monkeypatch):
    _stored(monkeypatch, "claude-code")
    real_catalog.register_default_runtime_provider(lambda: "opencode")
    assert real_catalog.get_default_runtime() == "claude-code"


@pytest.mark.parametrize("answer", [lambda: None, lambda: "not-a-runtime", lambda: 1 / 0])
def test_no_answer_an_unknown_one_or_a_failure_leaves_the_public_default(monkeypatch, answer):
    _stored(monkeypatch, None)
    real_catalog.register_default_runtime_provider(answer)
    assert real_catalog.get_default_runtime() == "claude-code"


@pytest.mark.asyncio
async def test_a_create_asks_the_provider_off_the_event_loop_first(monkeypatch):
    import threading

    asked = []
    await real_catalog.warm_derived_default()  # no provider: nothing to ask
    real_catalog.register_default_runtime_provider(lambda: asked.append(threading.current_thread()))
    await real_catalog.warm_derived_default()
    assert len(asked) == 1 and asked[0] is not threading.current_thread()

    def _boom():
        raise RuntimeError("away")

    real_catalog.register_default_runtime_provider(_boom)
    await real_catalog.warm_derived_default()  # never fails a create


def test_a_create_naming_no_runtime_takes_the_derived_default(monkeypatch):
    _stored(monkeypatch, None)
    real_catalog.register_default_runtime_provider(lambda: "opencode")
    msp.register_provider(Provider(wm=True))
    settings(monkeypatch, openrouter="", base_url="")
    config = SimpleNamespace(name="scout", runtime=None, runtime_model=None)
    real_crud._check_runtime(config)
    assert config.runtime == "opencode"


# Ruling (review I1): the derived default runtime does not apply to a ghost.
# A ghost naming no runtime gets what it gets on dev: the admin's row, else
# Claude Code; never the derived OpenCode default, never a key.
def test_a_ghost_naming_no_runtime_never_takes_the_derived_default(monkeypatch):
    _stored(monkeypatch, None)
    real_catalog.register_default_runtime_provider(lambda: "opencode")
    p = Provider(wm=True)
    msp.register_provider(p)
    settings(monkeypatch, openrouter="", base_url="")
    config = SimpleNamespace(name="ghost", runtime=None, runtime_model=None,
                             ephemeral=SimpleNamespace(ttl_seconds=60))
    real_crud._check_runtime(config)          # not refused: dev's create succeeds
    assert config.runtime == "claude-code"
    assert not [c for c in p.calls if c[0] == "would_manage"]


def test_a_ghost_still_takes_the_admins_stored_default(monkeypatch):
    _stored(monkeypatch, "codex")
    real_catalog.register_default_runtime_provider(lambda: "opencode")
    config = SimpleNamespace(name="ghost", runtime=None, runtime_model=None,
                             ephemeral=SimpleNamespace(ttl_seconds=60))
    real_crud._check_runtime(config)
    assert config.runtime == "codex"


def test_the_default_without_the_derived_answer_is_devs(monkeypatch):
    _stored(monkeypatch, None)
    real_catalog.register_default_runtime_provider(lambda: "opencode")
    assert real_catalog.get_default_runtime(derived=False) == "claude-code"
    assert real_catalog.get_default_runtime() == "opencode"


# --------------------------------------------------------------------------- #
# D9 — require_ready knows the source pays
# --------------------------------------------------------------------------- #
def _check(runtime="opencode", model=None):
    config = SimpleNamespace(name="scout", runtime=runtime, runtime_model=model)
    real_crud._check_runtime(config)
    return config


def test_nothing_connected_no_provider_is_refused_as_on_dev(monkeypatch):
    settings(monkeypatch, openrouter="", base_url="")
    with pytest.raises(HTTPException) as exc:
        _check()
    assert exc.value.status_code == 400 and exc.value.detail["code"] == "runtime_not_configured"


def test_nothing_connected_provider_says_no_is_refused(monkeypatch):
    settings(monkeypatch, openrouter="", base_url="")
    msp.register_provider(Provider(wm=False))
    with pytest.raises(HTTPException) as exc:
        _check()
    assert exc.value.detail["code"] == "runtime_not_configured"


def test_nothing_connected_on_the_source_proceeds(monkeypatch):
    settings(monkeypatch, openrouter="", base_url="")
    p = Provider(wm=True)
    msp.register_provider(p)
    assert _check().runtime == "opencode"
    assert ("would_manage", "scout", "opencode") in p.calls


async def _ask(runtime="opencode", **fields):
    """The two steps of a create, in its order."""
    config = SimpleNamespace(name="scout", runtime=runtime, **{"runtime_model": None, **fields})
    real_crud._check_runtime(config)
    return await real_crud._ask_model_source(config, None)


def _changing_its_mind(monkeypatch, prepared):
    provider = Provider(wm=True)

    async def prepare_create(agent_name, runtime, request):
        return prepared

    provider.prepare_create = prepare_create
    msp.register_provider(provider)


@pytest.mark.asyncio
async def test_a_source_that_then_does_not_manage_ends_as_on_dev(monkeypatch):
    settings(monkeypatch, openrouter="", base_url="")
    _changing_its_mind(monkeypatch, prepared=False)
    with pytest.raises(HTTPException) as exc:
        await _ask()
    assert exc.value.status_code == 400 and exc.value.detail["code"] == "runtime_not_configured"


@pytest.mark.asyncio
async def test_a_source_that_then_does_not_manage_leaves_a_connected_create_alone(monkeypatch):
    settings(monkeypatch, openrouter="or-key-placeholder", base_url="")
    _changing_its_mind(monkeypatch, prepared=False)
    assert await _ask(runtime_model="openrouter/vendor/model-x") is False


@pytest.mark.asyncio
async def test_a_prepared_source_or_a_templates_runtime_is_not_checked_again(monkeypatch):
    settings(monkeypatch, openrouter="", base_url="")
    _changing_its_mind(monkeypatch, prepared=True)
    assert await _ask() is True
    _changing_its_mind(monkeypatch, prepared=False)
    assert await _ask(_runtime_from_template=True) is False  # as on dev
    assert await _ask(runtime="codex") is False


def test_the_provider_is_not_asked_for_another_runtime(monkeypatch):
    p = Provider(wm=True)
    msp.register_provider(p)
    _check(runtime="codex")
    assert not [c for c in p.calls if c[0] == "would_manage"]


def test_require_ready_managed_skips_only_the_provider_gap(monkeypatch):
    settings(monkeypatch, openrouter="", base_url="")
    real_catalog.require_ready("opencode", "openrouter/x", managed=True)  # no raise
    with pytest.raises(HTTPException):
        real_catalog.require_ready("opencode", "openrouter/x")


# --------------------------------------------------------------------------- #
# E4 — an OpenCode agent's level for a blank turn
# --------------------------------------------------------------------------- #
def _resolve(agent="scout"):
    from services import agent_model_service as ams

    st = SimpleNamespace(get_platform_default_model=lambda runtime=None: "openrouter/some-model")
    return ams.resolve_default_model(agent, runtime="opencode", settings=st)


def test_opencode_not_on_the_source_gets_devs_answer():
    assert _resolve().model == "openrouter/some-model"


def test_a_managed_opencode_agent_runs_at_its_level():
    msp.register_provider(Provider(tier="level-b"))
    assert _resolve().model == "level-b"
    msp.register_provider(Provider(managed=()))
    assert _resolve().model == "openrouter/some-model"
