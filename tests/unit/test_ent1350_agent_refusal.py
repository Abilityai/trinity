"""trinity-enterprise#1350 item D: the source's own refusal is read first.

The source answers a lasting refusal with 403 and a sentence that ends in its
code. OpenCode prints it as one `error` event. Read as a bad credential it
would answer 503, count on the dispatch breaker and start a credential switch;
read here it is the same `model_source_refused` 400 the Claude Code path gives.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import OTHER_KEY, Container, error_event, managed_baseline, step  # noqa: E402
from agent_server.models import ExecutionMetadata  # noqa: E402
from agent_server.services import error_classifier, result_callback  # noqa: E402

pytestmark = pytest.mark.unit

SENTENCE = "Your allowance is used up until Friday."
CODE = "allowance_used_up"
BODY = {"type": "error", "error": {"type": "permission_error", "message": f"{SENTENCE} [{CODE}]"}}


@pytest.fixture
def managed(monkeypatch, tmp_path):
    return Container(monkeypatch, tmp_path, managed_baseline())


async def _refusal(c, lines, *, rc=1, stderr="", chat=False):
    c.out = {"stdout": lines, "stderr": stderr, "rc": rc}
    with pytest.raises(HTTPException) as exc:
        await (c.runtime.execute("hello") if chat else c.run())
    return exc.value


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [False, True])
@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_a_coded_refusal_is_the_sources_own_answer(managed, chat, status):
    exc = await _refusal(managed, [error_event(f"{SENTENCE} [{CODE}]", status, BODY)], chat=chat,
                         stderr="Unauthorized: 401 rate limit")
    assert exc.status_code == 400
    assert exc.detail == {
        "message": f"Model source refused the call ({status}, {CODE}): {SENTENCE}",
        "error_code": "model_source_refused",
        "source_status": status,
        "source_code": CODE,
    }


@pytest.mark.asyncio
async def test_it_is_the_claude_code_paths_answer(managed):
    exc = await _refusal(managed, [error_event(f"{SENTENCE} [{CODE}]", 403)])
    printed = ExecutionMetadata()
    printed.error_message = f"Failed to authenticate. API Error: 403 {SENTENCE} [{CODE}]"
    claude = error_classifier.model_source_refusal(printed)
    assert exc.detail == error_classifier.model_source_refusal_detail(claude)


@pytest.mark.asyncio
async def test_the_code_is_read_from_the_body_when_the_message_lacks_it(managed):
    exc = await _refusal(managed, [error_event("Forbidden", 403, BODY)])
    assert (exc.status_code, exc.detail["source_code"]) == (400, CODE)
    assert exc.detail["message"].endswith(SENTENCE)


@pytest.mark.asyncio
async def test_a_refusal_in_the_middle_of_a_turn_is_read_too(managed):
    exc = await _refusal(managed, [*step("working"), error_event(f"{SENTENCE} [{CODE}]", 403)])
    assert exc.detail["source_code"] == CODE


@pytest.mark.asyncio
async def test_a_refusal_with_exit_zero_and_no_answer_is_read_too(managed):
    exc = await _refusal(managed, [error_event(f"{SENTENCE} [{CODE}]", 403)], rc=0)
    assert exc.detail["source_code"] == CODE


@pytest.mark.asyncio
async def test_a_refusal_opencode_recovered_from_does_not_fail_the_turn(managed):
    managed.out = {"stdout": [error_event(f"{SENTENCE} [{CODE}]", 429), *step("done")], "stderr": "", "rc": 0}
    assert (await managed.run())[0] == "done"


# What must stay exactly as on `dev`: `test_ent1350_agent_unmanaged.py` holds
# the unmanaged answers; here, the same answers on a managed agent.
@pytest.mark.asyncio
@pytest.mark.parametrize("line,status,start", [
    (error_event("Not today. [some_new_code]", 403), 503, "OpenCode authentication failure"),
    (error_event("Bad key", 401), 503, "OpenCode authentication failure"),
    (error_event("Slow down", 429), 429, "OpenCode rate limit"),
    (error_event(f"See [{CODE}] in the docs", 500), 500, "OpenCode execution failed"),
    (error_event("Broken", 500, "not json"), 500, "OpenCode execution failed"),
    (error_event("Broken", 500, ["a", "list"]), 500, "OpenCode execution failed"),
])
async def test_an_uncoded_or_unlisted_error_reads_as_before(managed, line, status, start):
    exc = await _refusal(managed, [line])
    assert exc.status_code == status and exc.detail.startswith(start)


@pytest.mark.asyncio
async def test_text_the_model_wrote_is_not_a_refusal(managed):
    """Only OpenCode's own `error` event is read."""
    exc = await _refusal(managed, step(f"{SENTENCE} [{CODE}]"), stderr=f"{SENTENCE} [{CODE}]")
    assert exc.status_code == 500


@pytest.mark.asyncio
async def test_no_list_of_codes_means_no_code(monkeypatch, tmp_path):
    c = Container(monkeypatch, tmp_path, managed_baseline(TRINITY_MODEL_SOURCE_CODES=None))
    exc = await _refusal(c, [error_event(f"{SENTENCE} [{CODE}]", 403)])
    assert exc.status_code == 503


@pytest.mark.asyncio
async def test_the_async_callback_carries_it(managed):
    exc = await _refusal(managed, [error_event(f"{SENTENCE} [{CODE}]", 403)])
    envelope = json.dumps(result_callback._envelope_from_http_exception(exc))
    assert "model_source_refused" in envelope and CODE in envelope


@pytest.mark.asyncio
async def test_an_unmanaged_agent_reads_no_code(monkeypatch, tmp_path):
    c = Container(monkeypatch, tmp_path, {"AGENT_RUNTIME": "opencode", "ANTHROPIC_API_KEY": OTHER_KEY})
    c.out = {"stdout": [error_event(f"{SENTENCE} [{CODE}]", 403)], "stderr": "", "rc": 1}
    with pytest.raises(HTTPException) as exc:
        await c.run("anthropic/claude-sonnet-5")
    assert exc.value.status_code == 503
