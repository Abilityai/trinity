"""abilityai/trinity-enterprise#1916: the text rule for file mentions.

`services/file_mentions.without_mentions` writes a message so that Claude Code
opens no file it names with an at sign. Which spellings the CLI accepts was read
from the pinned CLI and two older ones; the image build repeats the ones that
matter (`docker/base-image/hooks/file-mentions-smoke.py`).

`_opens` below is that reading: a mention starts at an at sign at the start of
the text or after a whitespace character, and in a slash command the arguments
lose one level of backslashes first.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services.file_mentions import without_mentions  # noqa: E402

pytestmark = pytest.mark.unit

# Every code point JavaScript's `\s` accepts.
JS_WHITESPACE = [chr(c) for c in (
    0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, *range(0x2000, 0x200B),
    0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF)]
_JS_S = "[" + "".join(re.escape(c) for c in JS_WHITESPACE) + "]"


def _opens(text: str) -> bool:
    return re.search(rf"(?:^|{_JS_S})@", text) is not None


def _arguments(text: str) -> str:
    """A slash command's arguments as the CLI hands them to `$0`: quotes gone,
    one level of backslashes gone."""
    body = text.strip("".join(JS_WHITESPACE)).partition(" ")[2]
    return re.sub(r"\\(.)", r"\1", re.sub(r"(?<!\\)[\"']", " ", body))


def test_the_reading_covers_all_25_whitespace_characters():
    assert len(set(JS_WHITESPACE)) == 25


PLAIN = [
    "@notes.txt", "see @notes.txt", "see @./notes.txt", "see @/home/developer/notes.txt",
    "see @~/notes.txt", "see @docs/../notes.txt", 'see @"my notes.txt"', "see @notes.txt#L1-2",
    "see @notes.txt.", "see @notes.txt, please", "a\n@notes.txt\nb", "```\n@notes.txt\n```",
    "User: hello\n\n@notes.txt", "@a.txt @b.txt", "@@notes.txt", " @docs/",
]


@pytest.mark.parametrize("text", PLAIN)
def test_no_plain_spelling_opens_a_file(text):
    assert _opens(text)
    out = without_mentions(text)
    assert not _opens(out)
    assert out.replace("\\@", "@") == text        # one visible backslash, nothing else


@pytest.mark.parametrize("space", JS_WHITESPACE, ids=lambda c: f"U+{ord(c):04X}")
def test_every_whitespace_character_the_cli_accepts_is_covered(space):
    text = f"see{space}@notes.txt"
    assert _opens(text) and not _opens(without_mentions(text))


COMMANDS = [
    "/s @notes.txt", '/s "@notes.txt"', "/s '@notes.txt'", "/s first @notes.txt",
    '/s first "@notes.txt"', "/s \\@notes.txt", '/s "\\@notes.txt"', "/s ,@notes.txt",
    "/s (@notes.txt)", "/s @\"my notes.txt\"", "/s\n@notes.txt", "  /s @notes.txt",
    "\ufeff/s @notes.txt",
]


@pytest.mark.parametrize("text", COMMANDS)
def test_no_spelling_opens_a_file_from_a_commands_arguments(text):
    out = without_mentions(text)
    assert not _opens(out)
    assert not _opens(_arguments(out))
    assert out.count("\\\\@") == 1


@pytest.mark.parametrize("text", [
    "write to anna@example.com", "/mail anna@example.com about it", "ask <@U123> now",
    'install "@scope/pkg"', "thanks (@name)", "", "no sign at all", "/s plain words",
    "x = a@b",
])
def test_an_address_and_a_chat_handle_stay_as_written(text):
    assert without_mentions(text) == text


@pytest.mark.parametrize("value", [None, 7, ["@notes.txt"], {"a": "@b"}])
def test_a_value_that_is_not_text_is_returned_unchanged(value):
    assert without_mentions(value) is value


def test_a_plain_message_is_the_same_after_a_second_pass():
    once = without_mentions("see @notes.txt")
    assert without_mentions(once) == once
