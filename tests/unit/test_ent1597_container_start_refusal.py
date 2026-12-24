"""
A container start the managed model source refuses — every route
(abilityai/trinity-enterprise#1597, review finding 4).

Target: ``error_handlers.model_source_unavailable`` and its registration in
``main.py``. The start route maps the refusal itself; every other route that
builds a container (recreate on a settings change, a restart, a start through
another service) lets ``ModelSourceUnavailable`` propagate, and the app-level
handler answers 409 with the provider's code and sentence — never a 500.
"""
import ast
import os
from pathlib import Path

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

pytestmark = pytest.mark.unit

_MAIN = Path(__file__).resolve().parents[2] / "src" / "backend" / "main.py"


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from error_handlers import model_source_unavailable
    from services.model_source_provider import ModelSourceUnavailable

    app = FastAPI()
    # Registered exactly as main.py does — pinned by the AST test below.
    app.add_exception_handler(ModelSourceUnavailable, model_source_unavailable)

    @app.post("/named")
    def _named():
        raise ModelSourceUnavailable("This agent's allowance is used up.", code="ceiling_reached")

    @app.post("/unnamed")
    def _unnamed():
        raise ModelSourceUnavailable("The model source could not be reached.")

    return TestClient(app, raise_server_exceptions=False)


def test_a_named_refusal_is_409_with_the_providers_code_and_sentence(client):
    r = client.post("/named")
    assert r.status_code == 409
    assert r.json() == {"detail": {"code": "ceiling_reached",
                                   "message": "This agent's allowance is used up."}}
    assert r.headers.get("X-Trinity-Error-Code") == "ceiling_reached"


def test_an_unnamed_failure_is_409_with_the_generic_code(client):
    r = client.post("/unnamed")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "model_source_unavailable"


def test_main_registers_the_handler():
    """The live consumer is the app's handler table (wiring, not behaviour)."""
    tree = ast.parse(_MAIN.read_text())
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "add_exception_handler"]
    pairs = {(ast.unparse(c.args[0]), ast.unparse(c.args[1])) for c in calls if len(c.args) == 2}
    assert ("_ModelSourceUnavailable", "_model_source_unavailable") in pairs


# --- the recreate / rebuild env: a held row is asked on every runtime ----------

class _Refusal(Exception):
    def __init__(self, status_code, code, message):
        self.status_code, self.code, self.message = status_code, code, message
        super().__init__(message)


class _Provider:
    def __init__(self, managed):
        self.managed = set(managed)

    def agent_env(self, agent_name, runtime):
        if agent_name not in self.managed:
            return None
        raise _Refusal(422, "made_up_runtime_refusal", "Not for this runtime.")

    def is_managed(self, agent_name):
        return agent_name in self.managed


@pytest.fixture
def lifecycle():
    import services.model_source_provider as msp
    from services.agent_service import lifecycle as lc
    msp.clear_provider()
    yield lc, msp
    msp.clear_provider()


def test_a_recreate_of_a_non_claude_agent_holding_a_row_is_refused(lifecycle):
    lc, msp = lifecycle
    msp.register_provider(_Provider({"a1"}))
    env = {"ANTHROPIC_API_KEY": "own-key"}
    with pytest.raises(msp.ModelSourceUnavailable) as e:
        lc.apply_claude_auth_env("a1", env, "gemini-cli")
    assert e.value.code == "made_up_runtime_refusal"
    assert str(e.value) == "Not for this runtime."


@pytest.mark.parametrize("registered", [False, True])
def test_a_non_claude_agent_without_a_row_keeps_its_own_key(lifecycle, registered):
    lc, msp = lifecycle
    if registered:
        msp.register_provider(_Provider(set()))
    env = {"ANTHROPIC_API_KEY": "own-key"}
    lc.apply_claude_auth_env("a1", env, "gemini-cli")
    assert env == {"ANTHROPIC_API_KEY": "own-key"}
