"""#1408 — the Nevermined settle stays a capability-confined rail.

The deterministic settle gate (`services/settle_outcome.py`) is sound only while
the agent cannot reach the rail around it. A charge needs the payer's x402
access token, so the property that matters is that the token never enters an
agent turn. An NVM API key alone charges nobody. These static checks pin that:

1. the paid doors' execution bridges never see the access token;
2. no agent-side code references the NVM key or the payment-signature header;
3. the stored-config read model carries no key;
4. only the payment service calls the facilitator's settle, and only the
   paid-turn orchestrator calls the payment service's settle.

Eligibility bar and registry: `docs/memory/requirements/security.md` →
Confined irreversible rails.
"""
import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "src" / "backend"

_TOKEN_NAMES = {"access_token", "payment_signature", "x402_token"}


def _function(path: Path, name: str) -> ast.AST:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {path} — the guard lost its subject")


def _token_refs(fn: ast.AST) -> list:
    refs = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and node.id in _TOKEN_NAMES:
            refs.append(node.id)
        elif isinstance(node, ast.arg) and node.arg in _TOKEN_NAMES:
            refs.append(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and "payment-signature" in node.value.lower():
            refs.append(node.value)
    return refs


@pytest.mark.parametrize("path,name", [
    (BACKEND / "routers" / "paid.py", "_execute"),
    (BACKEND / "routers" / "a2a.py", "_run_a2a_paid_execution"),
])
def test_the_paid_execution_bridge_never_sees_the_access_token(path, name):
    refs = _token_refs(_function(path, name))
    assert not refs, f"{path.name}::{name} references the payer token: {refs}"


def test_the_token_detector_sees_a_function_that_holds_the_token():
    """Positive control: the orchestrator does hold the token, so the detector
    above is not vacuously empty."""
    assert _token_refs(_function(BACKEND / "services" / "paid_turn_service.py", "run_paid_turn"))


_AGENT_SIDE = [ROOT / "docker" / "base-image", BACKEND / "services" / "agent_service"]
_RAIL_CREDENTIAL = re.compile(r"nvm_api_key|NVM_API_KEY|payment-signature", re.IGNORECASE)


def test_no_agent_side_code_references_the_rail_credential():
    hits = []
    for base in _AGENT_SIDE:
        for f in base.rglob("*"):
            if f.is_file() and f.suffix in {".py", ".sh", ".js", ".ts", ".json", ".yaml", ".yml"}:
                for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                    if _RAIL_CREDENTIAL.search(line):
                        hits.append(f"{f.relative_to(ROOT)}:{n}")
    assert not hits, f"agent-side code references the Nevermined rail credential: {hits}"


def test_the_stored_config_read_model_carries_no_key():
    import sys
    sys.path.insert(0, str(BACKEND))
    from db_models import NeverminedConfig
    assert not [f for f in NeverminedConfig.model_fields if "key" in f.lower()]


def _callers(pattern: str) -> set:
    found = set()
    for f in BACKEND.rglob("*.py"):
        if "tests" in f.parts or "enterprise" in f.relative_to(BACKEND).parts[:1]:
            continue
        if re.search(pattern, f.read_text(errors="ignore")):
            found.add(str(f.relative_to(BACKEND)))
    return found


def test_only_the_payment_service_calls_the_facilitator_settle():
    assert _callers(r"\.settle_permissions\(") <= {"services/nevermined_payment_service.py"}


def test_only_the_paid_turn_orchestrator_drives_a_settle():
    assert _callers(r"\.settle_payment(_once)?\(") <= {
        "services/paid_turn_service.py", "services/nevermined_payment_service.py",
    }


def test_no_mcp_tool_settles():
    tools = ROOT / "src" / "mcp-server" / "src" / "tools"
    hits = [f.name for f in tools.glob("*.ts")
            if re.search(r"settle_permissions|/settle\b|settlePayment", f.read_text())]
    assert not hits, hits
