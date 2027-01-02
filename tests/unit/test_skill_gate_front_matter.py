"""
Gated skills: the hook reads front matter as the CLI does, or says it cannot.

The hook reads a small, listed form of front matter. Whatever is outside it is
"could not tell" (`resolved` false), never "loads nothing", and the guardrails
log names the file. The expectations were taken from runs of the CLI against a
stub API. Target: the real hook module, in-process for the reader and in its own
process (`HookWorld`) for the question, the exit code and the log.
Related flow: docs/memory/feature-flows/skill-gate.md
"""
import sys
import time
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import _ent752_hook_harness as H  # noqa: E402

pytestmark = pytest.mark.unit

g = H.load_module()


def _agent(home, rel, text):
    p = home / ".claude" / "agents" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _skill(home, name, text):
    p = home / ".claude" / "skills" / name / "SKILL.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _fm(body, opener="---"):
    return f"{opener}\n{body}\n---\nYou help.\n"


def _find(home, called="finance"):
    return g.find_subagent(called, str(home), str(home))


# ---------------------------------------------------------------------------
# Which definition a call means
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("called", ["my-helper", "my_helper", "My Helper", "MYHELPER", "my\u2013helper"])
def test_a_subagent_is_found_under_every_form_the_cli_accepts(tmp_path, called):
    _agent(tmp_path, "x.md", _fm("name: my-helper\nskills: [pay-invoice]"))
    found = _find(tmp_path, called)
    assert (found.found, found.resolved, found.skills) == (True, True, ["pay-invoice"])


@pytest.mark.parametrize("called", ["acme:my-helper", "ACME:My Helper", "acme\uff1amy-helper"])
def test_a_plugin_subagent_is_found_the_same_way(tmp_path, called):
    p = tmp_path / ".claude" / "plugins" / "acme" / "agents" / "x.md"
    p.parent.mkdir(parents=True)
    p.write_text(_fm("name: my-helper\nskills: [pay-invoice]"))
    found = _find(tmp_path, called)
    assert (found.found, found.resolved, found.skills) == (True, True, ["pay-invoice"])


@pytest.mark.parametrize("folder", [".git", "node_modules"])
def test_a_definition_is_found_in_every_folder_under_agents(tmp_path, folder):
    _agent(tmp_path, f"{folder}/x.md", _fm("name: finance\nskills: [pay-invoice]"))
    assert _find(tmp_path).skills == ["pay-invoice"]


def test_a_plugins_repository_folder_is_not_searched(tmp_path):
    p = tmp_path / ".claude" / "plugins" / "acme" / ".git" / "agents" / "x.md"
    p.parent.mkdir(parents=True)
    p.write_text(_fm("name: finance\nskills: [pay-invoice]"))
    assert _find(tmp_path, "acme:finance").found is False


def test_a_very_long_name_is_unresolved_without_being_folded(tmp_path, monkeypatch):
    path = _agent(tmp_path, "x.md", _fm(f"name: {'a' * (g.MAX_NAME_LEN + 1)}\nskills: [pay-invoice]"))
    folded = []
    fold = g._agent_key
    monkeypatch.setattr(g, "_agent_key", lambda n: folded.append(len(n)) or fold(n))
    assert _find(tmp_path).unread == (str(path),)
    assert max(folded) <= g.MAX_NAME_LEN


def test_another_subagent_is_not_matched(tmp_path):
    _agent(tmp_path, "x.md", _fm("name: my-helper\nskills: [pay-invoice]"))
    assert _find(tmp_path, "my-helper-two") == g.SubagentLookup(False, [], True)


# ---------------------------------------------------------------------------
# What a definition preloads: read, or unresolved
# ---------------------------------------------------------------------------

_READ = {
    "spaces": "skills: report pay-invoice",
    "commas": "skills: report, pay-invoice",
    "spaces-in-an-item": "skills:\n  - report pay-invoice",
    "commas-in-an-item": "skills:\n  - report, pay-invoice",
    "a-tab-after-the-dash": "skills:\n-\tpay-invoice",
    "a-flow-list": "skills: [report, 'pay-invoice']  # both",
    "a-comment-under-it": "skills: pay-invoice\n  # note",
    "a-comment-between": "skills:\n  - report\n  # note\n\n  - pay-invoice",
    "a-quoted-key": '"skills": [pay-invoice]',
    "after-a-value-that-is-not-yaml": "description: when: asked\nskills: [pay-invoice]",
    "after-a-long-description": "description: |\n  First.\n\n  # Then\n  name: x\nskills: [pay-invoice]",
    "after-a-list-over-lines": "tools: [\n  Read,\n  Grep\n]\nskills: [pay-invoice]",
    "after-another-line-separator": "description: a\u2028b\nskills: [pay-invoice]",
    "a-carriage-return": "color: red\rskills: [pay-invoice]",
    "after-keys-of-other-forms": "a.b: c\nallowed tools: x\nété: x\nskills : [pay-invoice]",
}


@pytest.mark.parametrize("body", _READ.values(), ids=_READ.keys())
def test_a_preload_the_cli_reads_is_found(tmp_path, body):
    _agent(tmp_path, "x.md", _fm(f"name: finance\n{body}"))
    found = _find(tmp_path)
    assert (found.found, found.resolved) == (True, True)
    assert "pay-invoice" in found.skills


_UNREADABLE = {
    "an-escape": 'skills: ["pay\\x2dinvoice"]',
    "an-escaped-key": '"skill\\x73": [pay-invoice]',
    "a-tagged-key": "!!str skills: [pay-invoice]",
    "a-merge-key": "x: &b {skills: [pay-invoice]}\n<<: *b",
    "a-question-mark-key": "? skills\n: [pay-invoice]",
    "an-alias": "x: &b [pay-invoice]\nskills: *b",
    "a-mapping": "skills:\n  pay-invoice: true",
    "a-value-under-the-key": "skills:\n  pay-invoice",
    "a-value-that-goes-on": "skills: report\n  pay-invoice",
    "a-line-that-is-not-a-key": "loose words\nskills: [pay-invoice]",
}


@pytest.mark.parametrize("body", _UNREADABLE.values(), ids=_UNREADABLE.keys())
def test_what_cannot_be_read_is_unresolved_and_named(tmp_path, body):
    path = _agent(tmp_path, "x.md", _fm(f"name: finance\n{body}"))
    found = _find(tmp_path)
    assert found.resolved is False
    assert found.unread == (str(path),)


@pytest.mark.parametrize("text", [
    "---\n  name: finance\n  skills: [pay-invoice]\n---\n",
    "---\n{name: finance, skills: [pay-invoice]}\n---\n",
    "---\nname:\n  finance\nskills: [pay-invoice]\n---\n",
    "---\nname: fin\n  ance\nskills: [pay-invoice]\n---\n",
    '---\nname: "fin\\x61nce"\nskills: [pay-invoice]\n---\n',
    "---\nname: finance\nskills: [pay-invoice]\n",
], ids=["an-indented-mapping", "a-flow-mapping", "a-name-under-its-key", "a-name-that-goes-on",
        "a-name-with-an-escape", "never-closed"])
def test_a_definition_that_may_be_the_one_asked_for_is_unresolved(tmp_path, text):
    _agent(tmp_path, "x.md", text)
    assert _find(tmp_path).resolved is False


@pytest.mark.parametrize("text", [
    _fm("name: finance\nskills: [pay-invoice]", opener="---\ufeff"),
    "---\ndescription: d\nskills: [pay-invoice]\nname: finance---x\n---\n",
    _fm("name: finance # x\nskills: [pay-invoice]"),
], ids=["the-opening-line", "the-closing-mark", "a-comment"])
def test_front_matter_begins_and_ends_where_the_cli_says(tmp_path, text):
    _agent(tmp_path, "x.md", text)
    found = _find(tmp_path)
    assert (found.found, found.resolved, found.skills) == (True, True, ["pay-invoice"])


@pytest.mark.parametrize("name", ["finance.md", "other.md"], ids=["by-file-name", "by-name"])
def test_an_unreadable_definition_beside_a_match_is_unresolved(tmp_path, name):
    """A project definition wins over a user's of the same name, readable or not."""
    _agent(tmp_path, name, _fm("name: finance\ndescription: d"))
    odd = _agent(tmp_path, "team/odd.md", _fm("name: [finance]\nskills: [pay-invoice]"))
    found = _find(tmp_path)
    assert (found.found, found.resolved, found.unread) == (True, False, (str(odd),))


def test_a_plain_name_answers_with_and_without_its_comment(tmp_path):
    _agent(tmp_path, "x.md", _fm("name: finance # x\ndescription: when: asked\nskills: [pay-invoice]"))
    assert _find(tmp_path, "finance # x").skills == _find(tmp_path).skills == ["pay-invoice"]


def test_front_matter_with_an_unread_line_has_unknown_skills():
    assert g.parse_skills_field("name: finance\n<<: *b") is None


@pytest.mark.parametrize("body", ["\n" * 250_000, " \n" * 120_000, "name: '" + "'" * 250_000,
                                  "skills: [" + "] " * 120_000, "skills: a" + " " * 250_000 + "b",
                                  "a" + " " * 250_000, "name: " + "1" * 250_000 + "x"],
                         ids=["lines", "blank-lines", "quotes", "brackets", "spaces", "key", "digits"])
def test_a_large_file_is_read_well_inside_the_deadline(tmp_path, body):
    _agent(tmp_path, "x.md", "---\n" + body)
    _agent(tmp_path, "y.md", "---\nname: y\n" + body + "\n---\n")
    start = time.monotonic()
    _find(tmp_path, "y")
    assert time.monotonic() - start < g.DEADLINE_SECONDS / 2


def test_a_file_that_is_not_a_definition_changes_nothing(tmp_path):
    _agent(tmp_path, "README.md", "# Our agents\n\n---\nnotes\n")
    assert _find(tmp_path, "Explore") == g.SubagentLookup(False, [], True)


# ---------------------------------------------------------------------------
# A skill's own name
# ---------------------------------------------------------------------------

def _names(home, called):
    unread = []
    names, complete = g.resolve_skill_names(called, g.skill_roots(str(home), str(home)), unread)
    return names, complete, unread


@pytest.mark.parametrize("body,called", [
    ("name: settle---x", "settle"), ("name: settle # x", "settle # x"), ("name: settle # x", "settle"),
    ('name: "settle" # x', '"settle" # x'), ("name: 7", "7"), ("name: 2020-01-02", "2020-01-02"),
    ("name: 3d-print", "3d-print")])
def test_a_skill_is_found_by_the_name_the_cli_reads(tmp_path, body, called):
    _skill(tmp_path, "pay-invoice", _fm(f"description: d\n{body}"))
    names, complete, _ = _names(tmp_path, called)
    assert "pay-invoice" in names and complete


@pytest.mark.parametrize("body", ["name:\n  settle", "<<: *b", "!!str name: settle", "name: 007",
                                  "name: 1.50", "name: 0x10", "name: 1e3", "name: 0o17", "name: +5",
                                  "name: .inf", "name: 1234567890123456789"])
def test_a_skill_whose_name_cannot_be_read_is_unresolved_and_named(tmp_path, body):
    path = _skill(tmp_path, "pay-invoice", _fm(f"description: d\n{body}"))
    assert _names(tmp_path, "settle")[1:] == (False, [str(path)])


def test_a_directory_name_answers_first_in_its_own_spelling(tmp_path):
    """The CLI gives a directory its own name whatever another skill is named,
    and it compares skill names exactly."""
    _skill(tmp_path, "report", _fm("description: d"))
    _skill(tmp_path, "pay-invoice", _fm("name: [Report]"))
    assert _names(tmp_path, "report")[1] is True
    assert _names(tmp_path, "Report")[1] is False
    assert _names(tmp_path, "acme:report")[1] is False


# ---------------------------------------------------------------------------
# The question, the refusal and the log
# ---------------------------------------------------------------------------

@pytest.fixture
def world(tmp_path):
    w = H.HookWorld(tmp_path)
    yield w
    w.close()


def test_the_hook_asks_unresolved_and_logs_the_file(world):
    path = world.subagent("odd.md", "name: [odd]\nskills: [pay-invoice]")
    world.backend.answer(200, {"allowed": False, "gated": True, "message": "no"})
    assert world.run(H.agent_payload("Explore")).returncode == 2
    assert world.backend.bodies()[-1]["resolved"] is False
    assert world.log_events()[-1]["unreadable"] == [str(path)]


def test_the_hook_names_an_unreadable_skill_too(world):
    path = world.skill("pay-invoice", "name:\n  settle")
    world.run(H.skill_payload("settle"))
    assert world.backend.bodies()[-1]["resolved"] is False
    assert world.log_events()[-1]["unreadable"] == [str(path / "SKILL.md")]


def test_a_preloads_display_name_is_not_sent_as_two_skills(world):
    world.skill("weekly", "name: Weekly pay-invoice\ndescription: d")
    world.subagent("finance.md", "name: finance\nskills: [weekly]")
    world.run(H.agent_payload("finance"))
    body = world.backend.bodies()[-1]
    assert (body["names"], body["resolved"]) == (["weekly"], True)


def test_a_readable_agent_logs_no_file(world):
    world.subagent("finance.md", "name: finance\nskills: [pay-invoice]")
    world.run(H.agent_payload("finance"))
    assert "unreadable" not in world.log_events()[-1]
