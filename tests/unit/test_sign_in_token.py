"""The text form of an MCP sign-in token and of a grant in a run row
(abilityai/trinity-enterprise#1752).

`utils/sign_in_token.py` and `src/mcp-server/src/sign-in-token.ts` read the same
text. `tests/fixtures/sign-in-tokens.json` holds the answers; the TypeScript
twin reads the same file in `sign-in-token.test.ts`.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from utils import sign_in_token as sit  # noqa: E402

pytestmark = pytest.mark.unit

VECTORS = json.loads((_REPO / "tests" / "fixtures" / "sign-in-tokens.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("row", VECTORS["tokens"], ids=lambda r: r["why"])
def test_a_token_is_read_the_same_in_both_languages(row):
    parsed = sit.parse_sign_in_token(row["token"])
    if row["kind"] is None:
        assert parsed is None
    else:
        assert (parsed.kind, parsed.grant_id) == (row["kind"], row["grant"])


@pytest.mark.parametrize("row", VECTORS["looks_like"], ids=lambda r: r["why"])
def test_the_prefix_decides_which_branch_reads_it(row):
    assert sit.looks_like_sign_in_token(row["token"]) is row["yes"]


@pytest.mark.parametrize("row", VECTORS["grant_refs"], ids=lambda r: r["why"])
def test_a_grant_is_told_from_a_key_id(row):
    assert sit.is_sign_in_grant(row["value"]) is row["yes"]


def test_nothing_and_not_text_are_not_tokens_or_grants():
    for value in (None, 7, b"trinity_sit_a_x", ["signin:x"]):
        assert sit.parse_sign_in_token(value) is None
        assert sit.looks_like_sign_in_token(value) is False
        assert sit.is_sign_in_grant(value) is False


def test_a_made_token_reads_back_and_never_repeats():
    grant = sit.new_grant_id()
    assert re.fullmatch(r"[0-9a-f]{32}", grant)
    made = {sit.new_sign_in_token(kind, grant) for kind in ("access", "refresh") for _ in range(20)}
    assert len(made) == 40
    assert {sit.parse_sign_in_token(t).grant_id for t in made} == {grant}
    assert {sit.parse_sign_in_token(t).kind for t in made} == {"access", "refresh"}


def test_a_token_is_not_made_for_a_wrong_kind_or_grant():
    with pytest.raises(ValueError):
        sit.new_sign_in_token("id", sit.new_grant_id())
    with pytest.raises(ValueError):
        sit.new_sign_in_token("access", "not-a-grant")


def test_the_run_row_form_of_a_grant():
    grant = sit.new_grant_id()
    assert sit.grant_ref(grant) == f"signin:{grant}"
    assert sit.is_sign_in_grant(sit.grant_ref(grant))


def test_a_minted_key_id_can_never_read_as_a_grant():
    """The key table's own generator, not a copy of it."""
    from db.mcp_keys import McpKeyOperations
    ids = [McpKeyOperations._generate_id() for _ in range(200)]
    assert not any(sit.is_sign_in_grant(i) or ":" in i for i in ids)
