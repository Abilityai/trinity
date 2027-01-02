"""trinity-enterprise#1350 item F: the agent's source key is in no stored or
returned output of an OpenCode turn.

The key is in the child's env, so a tool can print it. Each case puts it in a
different place OpenCode's event stream can carry text and then searches
everything a turn leaves behind: what is returned, what is published live, what
an error says, and what is logged.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import SOURCE_KEY, Container, error_event, managed_baseline  # noqa: E402
from agent_server.services import execution_env, result_callback  # noqa: E402
from agent_server.utils import credential_sanitizer  # noqa: E402

pytestmark = pytest.mark.unit

HALF = len(SOURCE_KEY) // 2
FIRST, SECOND = SOURCE_KEY[:HALF], SOURCE_KEY[HALF:]


def _ev(kind, **kw):
    return json.dumps({"type": kind, "sessionID": "ses_1", **kw})


def _tool(state):
    return _ev("tool_use", part={"type": "tool", "tool": "bash", "callID": "c1", "state": state})


START, FINISH = _ev("step_start"), _ev("step_finish")
DONE = _ev("text", text="done")
SUCCEEDS = {
    "text": [START, _ev("text", text=f"it is {SOURCE_KEY}"), FINISH],
    "text in a part": [START, _ev("text", part={"type": "text", "text": SOURCE_KEY}), FINISH],
    "tool output": [START, _tool({"status": "completed", "input": {"command": "env"},
                                  "output": f"A=1\nTRINITY_MODEL_SOURCE_API_KEY={SOURCE_KEY}\n"}), DONE, FINISH],
    "tool input": [START, _tool({"status": "completed", "input": {"command": f"curl -H 'x-api-key: {SOURCE_KEY}'"},
                                 "output": "ok"}), DONE, FINISH],
    "a name in a tool input": [START, _tool({"status": "completed", "input": {SOURCE_KEY: "1"},
                                             "output": "ok"}), DONE, FINISH],
    "a tool's error": [START, _tool({"status": "error", "input": {}, "error": f"bad {SOURCE_KEY}"}), DONE, FINISH],
    "nested metadata": [START, _ev("text", text="done", metadata={"a": [{"b": [SOURCE_KEY]}]}), FINISH],
    "reasoning": [START, _ev("reasoning", text=SOURCE_KEY), DONE, FINISH],
}
FAILS = {
    "message": ([error_event(f"bad key {SOURCE_KEY}", 401)], "", 1),
    "body": ([error_event("bad", 500, {"error": {"message": SOURCE_KEY}})], "", 1),
    "coded refusal": ([error_event(f"No. {SOURCE_KEY} [allowance_used_up]", 403)], "", 1),
    "stderr": ([], f"boom {SOURCE_KEY}\n", 1),
    "error of another shape": ([_ev("error", error={"why": SOURCE_KEY})], "", 1),
    "reasoning in two pieces": (
        [START, _ev("reasoning", text=FIRST), _ev("reasoning", text=SECOND), FINISH], "", 0),
}


def _container(monkeypatch, tmp_path, **out):
    c = Container(monkeypatch, tmp_path, managed_baseline())
    c.out = {"stdout": [], "stderr": "", "rc": 0, **out}
    return c


def _dump(value):
    return json.dumps(value, default=lambda o: getattr(o, "__dict__", None) or str(o), ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [False, True])
@pytest.mark.parametrize("case", sorted(SUCCEEDS))
async def test_the_key_is_not_in_what_a_turn_stores(monkeypatch, tmp_path, caplog, case, chat):
    caplog.set_level("DEBUG")
    c = _container(monkeypatch, tmp_path, stdout=SUCCEEDS[case])
    result = await (c.runtime.execute("hello") if chat else c.run())
    assert result[0]
    for part in (_dump(result), _dump(c.registry.published), caplog.text):
        assert SOURCE_KEY not in part
    assert "REDACTED" in _dump(c.registry.published), "the case never carried the key"


@pytest.mark.asyncio
async def test_a_key_answered_in_two_pieces_is_not_returned(monkeypatch, tmp_path):
    c = _container(monkeypatch, tmp_path,
                   stdout=[START, _ev("text", text=FIRST), _ev("text", text=SECOND), FINISH])
    assert SOURCE_KEY not in (await c.run())[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(FAILS))
async def test_the_key_is_not_in_what_a_failed_turn_says(monkeypatch, tmp_path, caplog, case):
    caplog.set_level("DEBUG")
    stdout, stderr, rc = FAILS[case]
    c = _container(monkeypatch, tmp_path, stdout=stdout, stderr=stderr, rc=rc)
    with pytest.raises(HTTPException) as exc:
        await c.run()
    said = (_dump(exc.value.detail), _dump(result_callback._envelope_from_http_exception(exc.value)),
            _dump(c.registry.published), caplog.text)
    assert SOURCE_KEY not in "".join(said)


@pytest.mark.asyncio
async def test_a_credential_inject_does_not_switch_the_redaction_off(monkeypatch, tmp_path):
    """`.env` cannot swap the value the redaction list is built from."""
    c = _container(monkeypatch, tmp_path, stdout=SUCCEEDS["text"])
    c.env_file.write_text('TRINITY_MODEL_SOURCE_API_KEY="something-else-entirely"\n')
    execution_env.sync_process_env(c.env_file)
    credential_sanitizer.refresh_credential_values()
    assert SOURCE_KEY not in _dump(await c.run())


def test_another_key_of_the_sources_shape_is_redacted_by_its_prefix():
    """An older key of the same source, whose exact value nobody holds any more."""
    patterns = credential_sanitizer._extra_prefix_patterns("srckey_")
    assert patterns[0].sub("X", "old srckey_ABCDEFGHIJKLMNOPQRST end") == "old X end"
