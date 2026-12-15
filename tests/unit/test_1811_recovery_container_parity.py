"""
Regression + drift guard for #1811 — the recovery recreate must build the same
kind of container as creation.

`recreate_missing_container` (#1559) rebuilds an agent's container spec from
scratch instead of from the creation path, and drifted: `TEMPLATE_NAME` was
never restored (so a recovered agent reported an empty `template_name` from
`/info` and skipped the local-template branch in `startup.sh:341`), and a
literal shared `encrypted-data:/data` mount existed only on the creation side.

The two builders live ~400 lines apart in different modules and share no spec,
so nothing stopped them diverging. This asserts the parity directly, by
reading the env keys each one assigns.

Deliberately source-level (AST) rather than behavioural: driving both builders
end-to-end needs the full docker/db mock harness, and the failure mode here is
"someone adds an env var to one path and not the other" — which is visible in
the source and cheap to check on every run. It is a drift guard, not a
substitute for the create-path characterization suite (#1484).

#3633: the env is now built once in `container_env`; the create-vs-recovery env
parity is driven at runtime by `test_3633_container_env_parity.py`. This file
keeps the mount/key-order guards and pins that recovery hands TEMPLATE_NAME to
the builder.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_CRUD = _BACKEND / "services" / "agent_service" / "crud.py"
_LIFECYCLE = _BACKEND / "services" / "agent_service" / "lifecycle.py"

def _call_in(path: Path, func_name: str, callee: str) -> ast.Call:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and getattr(sub.func, "id", getattr(sub.func, "attr", None)) == callee:
                    return sub
            raise AssertionError(f"{func_name} does not call {callee}")
    raise AssertionError(f"{func_name} not found in {path.name}")


def test_template_name_is_restored_on_recovery():
    """The concrete #1811 regression: recovery must set TEMPLATE_NAME.

    #3633: `_base` in container_env writes it from the context, so recovery must
    pass `template_name=` to `context_for_rebuild`."""
    call = _call_in(_LIFECYCLE, "recreate_missing_container", "context_for_rebuild")
    assert "template_name" in {kw.arg for kw in call.keywords}, (
        "recreate_missing_container must pass template_name= to context_for_rebuild — "
        "startup.sh gates local-template init on TEMPLATE_NAME and agent-server /info "
        "reports it (#1811)."
    )


def test_no_shared_encrypted_data_mount_anywhere():
    """The mount was a literal name shared rw by every agent — isolation hole.

    Removed from creation rather than copied into recovery, so this asserts it
    stays gone from BOTH paths.
    """
    for path in (_CRUD, _LIFECYCLE):
        assert "'encrypted-data'" not in path.read_text(), (
            f"{path.name} mounts the shared `encrypted-data` volume. It is a literal "
            "name, so one volume would be mounted rw into every agent at once (#1811)."
        )


def test_recovery_deactivates_superseded_keys_before_minting():
    """Order matters: deactivating AFTER the mint would kill the new key too."""
    src = _LIFECYCLE.read_text()
    func_start = src.index("async def recreate_missing_container")
    body = src[func_start:]
    deactivate_at = body.find("deactivate_agent_mcp_keys")
    mint_at = body.find("create_agent_mcp_api_key")

    assert deactivate_at != -1, "recovery must deactivate superseded MCP keys (#1811)"
    assert mint_at != -1
    assert deactivate_at < mint_at, (
        "deactivate_agent_mcp_keys must run BEFORE create_agent_mcp_api_key — "
        "it flips every agent-scoped key for the agent, so running it after the "
        "mint would deactivate the key just issued (#1811)."
    )
