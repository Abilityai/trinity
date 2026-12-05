"""
Claude Code chat context must count cached prompt tokens.

Anthropic's per-call ``usage`` reports DISJOINT input buckets:
``input_tokens`` is only the uncached tail of the prompt, and
``cache_read_input_tokens`` / ``cache_creation_input_tokens`` are the rest.
With prompt caching on, a real turn reports ``input_tokens=1`` next to
~139K cached tokens (fixture line 7). Before the fix the parsers copied the
raw ``input_tokens`` into ``metadata.input_tokens``, so the chat path
(``session_context_tokens`` → ``context_used``) showed 1 token of context
while the task path (``_compute_context_used``) showed ~139K for the same
call.

Modules under test:
    docker/base-image/agent_server/services/stream_parser.py
    docker/base-image/agent_server/services/jsonl_recovery.py
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_AGENT_SERVER_DIR = _PROJECT_ROOT / "docker" / "base-image" / "agent_server"
if "agent_server" not in sys.modules:
    _stub = types.ModuleType("agent_server")
    _stub.__path__ = [str(_AGENT_SERVER_DIR)]
    sys.modules["agent_server"] = _stub

from agent_server.models import ExecutionMetadata
from agent_server.services.stream_parser import (
    parse_stream_json_output,
    process_stream_line,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "issue_1870_captured_tail.jsonl"

# Real assistant message (fixture line 7): input=1, cache_read=137217,
# cache_creation=1844.
_ASSISTANT_LINE = _FIXTURE.read_text().splitlines()[6]
_EXPECTED_CONTEXT = 1 + 137_217 + 1_844


def test_streaming_parser_counts_cached_tokens_as_context():
    metadata = ExecutionMetadata()
    process_stream_line(_ASSISTANT_LINE, [], metadata, {}, [])

    assert metadata.input_tokens == _EXPECTED_CONTEXT
    assert metadata.cache_read_tokens == 137_217
    assert metadata.cache_creation_tokens == 1_844
    assert metadata.output_tokens == 6_675


def test_batch_parser_counts_cached_tokens_as_context():
    _, _, metadata = parse_stream_json_output(_ASSISTANT_LINE)

    assert metadata.input_tokens == _EXPECTED_CONTEXT
    assert metadata.cache_read_tokens == 137_217
    assert metadata.cache_creation_tokens == 1_844
