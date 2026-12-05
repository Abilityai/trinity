"""trinity-enterprise#1512 — agents get run limits that fit their job.

A `run_limits:` block (`max_turns_task`, `max_turns_chat`,
`execution_timeout_sec`) may be declared on a manifest member. One validator
(`services.run_limits`) holds the bounds the guardrails route enforces, so the
route and the manifest can never disagree. A value outside the bounds refuses
the build with a reason that names the member, the field and the range.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

pytest.importorskip("docker", reason="backend venv required (system_service chain)")

from services import run_limits, system_service  # noqa: E402


def _manifest(block: str) -> str:
    return (
        "name: dev-team\n"
        "agents:\n"
        "  engineer:\n"
        "    template: local:scout\n"
        f"{block}"
    )


class TestManifestRunLimits:
    def test_declared_limits_are_parsed_onto_the_member(self):
        m = system_service.parse_manifest(_manifest(
            "    run_limits:\n"
            "      max_turns_task: 500\n"
            "      max_turns_chat: 200\n"
            "      execution_timeout_sec: 7200\n"))
        assert m.agents["engineer"].run_limits == {
            "max_turns_task": 500, "max_turns_chat": 200, "execution_timeout_sec": 7200}
        # A recognised key: never reported as unknown.
        assert m.unknown_agent_keys == {}

    def test_absent_block_leaves_the_platform_default(self):
        m = system_service.parse_manifest(_manifest(""))
        assert m.agents["engineer"].run_limits is None

    @pytest.mark.parametrize("field,value,lo,hi", [
        ("max_turns_task", 501, 1, 500),
        ("max_turns_task", 0, 1, 500),
        ("max_turns_chat", 1000, 1, 500),
        ("execution_timeout_sec", 59, 60, 7200),
        ("execution_timeout_sec", 7201, 60, 7200),
    ])
    def test_out_of_range_refuses_with_a_named_reason(self, field, value, lo, hi):
        with pytest.raises(ValueError) as e:
            system_service.parse_manifest(_manifest(
                f"    run_limits:\n      {field}: {value}\n"))
        msg = str(e.value)
        assert "run_limits_out_of_range" in msg
        assert "'engineer'" in msg and field in msg and f"{lo} and {hi}" in msg

    @pytest.mark.parametrize("block", [
        "    run_limits: 500\n",
        "    run_limits:\n      max_turns_task: lots\n",
        "    run_limits:\n      max_turns_task: true\n",
        "    run_limits:\n      max_turns_task: 2.5\n",
    ])
    def test_wrong_shape_refuses_with_a_named_reason(self, block):
        with pytest.raises(ValueError) as e:
            system_service.parse_manifest(_manifest(block))
        assert "run_limits_invalid" in str(e.value)

    def test_unknown_field_refuses_and_lists_the_known_ones(self):
        with pytest.raises(ValueError) as e:
            system_service.parse_manifest(_manifest(
                "    run_limits:\n      max_turns: 300\n"))
        msg = str(e.value)
        assert "run_limits_unknown_field" in msg and "max_turns_task" in msg


class TestOneSetOfBounds:
    def test_route_and_validator_share_the_bounds(self):
        from routers import agent_config
        for field, bounds in run_limits.BOUNDS.items():
            assert agent_config._GUARDRAILS_NUMBER_BOUNDS[field] == bounds

    def test_runtime_sanitiser_agrees(self):
        """The agent image clamps with its own literal bounds (it cannot import
        the backend, Invariant #5); its live consumer is the container, so this
        pins the vendored numbers against the one source of truth."""
        import re
        src = (Path(__file__).resolve().parents[2] / "docker" / "base-image" / "hooks"
               / "write-runtime-config.py").read_text()
        for field, (lo, hi) in run_limits.BOUNDS.items():
            assert re.search(
                rf'_sanitise_number\(\s*override\["{field}"\],\s*{lo},\s*{hi}\s*\)', src), field
