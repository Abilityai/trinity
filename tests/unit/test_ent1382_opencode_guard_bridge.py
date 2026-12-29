"""The OpenCode guard bridge runs the Claude guardrail hooks (trinity-enterprise#1382).

Target: `docker/base-image/hooks/opencode-bridge.py`, which the guard plugin
spawns for every OpenCode tool call. Each test drives the REAL bridge, which
`execv`s the REAL hook (`bash-guardrail.py`, `file-guardrail.py`,
`output-scanner.py`, `skill-gate.py`) with OpenCode's own argument names
(`filePath`, `oldString`, `newString`, `patchText`, `name`, `workdir`, measured
on OpenCode 1.18.32). One test per control fails if the control is dropped on
OpenCode: C1 the Bash deny-list, C2 credential-file protection, C4 the output
scrub (after the call and on a failed call), C10 the skill gate and C12 the peer
check. The registry test fails when a Claude hook registration gains an event,
a matcher alternative or a script that OpenCode neither routes nor exempts.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _ent1382_bridge_harness import (  # noqa: E402
    BASE,
    HOOKS,
    JS_TRIMS,
    PY_STRIPS,
    TRIM_CASES,
    Bridge,
    context,
    js_trim,
    load_bridge,
)
from _ent752_hook_harness import HookWorld  # noqa: E402

pytestmark = pytest.mark.unit

bridge = load_bridge()
SECRET = "sk-ant-api03-" + "A" * 90 + "QQ"
WITHHELD = "[Output withheld: Trinity's credential check failed. Do not try to get this output another way.]"


@pytest.fixture
def b(tmp_path):
    return Bridge(tmp_path)


def _before(b, tool, args, **ctx):
    return b.run(
        "before", {"tool": tool, "args": args, "context": context(b.home, **ctx)}
    )


def _scan(b, mode, tool, **payload):
    """after/failure, then map-out when the scanner answered: what the model gets."""
    ctx = context(b.home, **payload.pop("ctx", {}))
    r = b.run(mode, {"tool": tool, "context": ctx, **payload})
    assert r.returncode == 0, r.stderr
    if not r.stdout.strip():
        return None
    out_payload = {
        "tool": tool,
        "mode": mode,
        "scanner": r.stdout.decode(),
        "context": ctx,
    }
    if "content" in payload:
        out_payload["content"] = payload["content"]
    m = b.run("map-out", out_payload)
    assert m.returncode == 0, m.stderr
    return json.loads(m.stdout)


# -- C1: the Bash deny-list ------------------------------------------------------


def test_bash_deny_refuses_on_opencode(b):
    r = _before(b, "bash", {"command": "rm -rf /", "timeout": 1000})
    assert r.returncode == 2
    assert r.stderr.decode().startswith("Guardrail blocked:")
    assert [e["hook"] for e in b.events() if e.get("kind") == "deny"] == [
        "bash_guardrail"
    ]
    assert _before(b, "bash", {"command": "ls -la"}).returncode == 0


def test_a_command_writing_the_redaction_placeholder_back_is_refused(b):
    r = _before(b, "bash", {"command": "echo 'KEY=[REDACTED:sk]' > .env.local"})
    assert r.returncode == 2 and "[REDACTED:" in r.stderr.decode()


def test_bash_workdir_is_folded_into_the_checked_command(b):
    """`bash.workdir` runs the command there; without the fold, a path row
    (`sudo` near `/opt/trinity`) would not see the directory."""
    assert _before(b, "bash", {"command": "sudo rm index.js"}).returncode == 0
    r = _before(
        b,
        "bash",
        {"command": "sudo rm index.js", "workdir": "/opt/trinity/opencode-guard"},
    )
    assert r.returncode == 2


# -- C2: credential-file protection ----------------------------------------------


@pytest.mark.parametrize(
    "tool,args",
    [
        ("write", {"filePath": "/home/developer/.env", "content": "X=1"}),
        (
            "edit",
            {
                "filePath": "/home/developer/.ssh/config",
                "oldString": "a",
                "newString": "b",
            },
        ),
        ("write", {"filePath": "/opt/trinity/hooks/lib.py", "content": "x"}),
    ],
)
def test_file_guard_refuses_protected_paths_on_opencode(b, tool, args):
    r = _before(b, tool, args)
    assert r.returncode == 2, r.stderr
    assert "protected path" in r.stderr.decode()


def test_file_guard_allows_ordinary_files_and_reads_relative_paths_from_the_directory(
    b,
):
    assert (
        _before(
            b, "edit", {"filePath": "notes.md", "oldString": "a", "newString": "b"}
        ).returncode
        == 0
    )
    assert (
        _before(
            b,
            "write",
            {"filePath": ".env", "content": "x"},
            directory="/home/developer",
        ).returncode
        == 2
    )


@pytest.mark.parametrize(
    "tool,args",
    [
        ("write", {"filePath": "~/notes.txt", "content": "x"}),
        ("edit", {"filePath": "~/notes.txt", "oldString": "a", "newString": "b"}),
        ("apply_patch", {"patchText": "*** Begin Patch\n*** Add File: ~/notes.txt\n+x\n*** End Patch"}),
    ],
)
def test_a_name_starting_with_a_tilde_is_checked_where_opencode_writes_it(b, tool, args):
    """OpenCode does not expand `~`: `write` and `edit` join a relative name to
    the turn's folder, and `apply_patch` resolves it from there, so `~/x` is a
    file under a folder named `~` there. The check sees that same file."""
    r = _before(b, tool, args, directory="/home/developer/.ssh")
    assert r.returncode == 2, r.stderr
    assert "protected path (/home/developer/.ssh/*)" in r.stderr.decode()
    assert _before(b, tool, args, directory="/home/developer/work").returncode == 0


def test_file_guard_refuses_writing_the_placeholder_back(b):
    r = _before(
        b,
        "edit",
        {
            "filePath": "config.yaml",
            "oldString": "k: v",
            "newString": "k: [REDACTED:sk]",
        },
    )
    assert r.returncode == 2 and "[REDACTED:" in r.stderr.decode()


@pytest.mark.parametrize(
    "header",
    [
        "*** Add File: /home/developer/.env\n+X=1",
        "*** Delete File: /home/developer/.ssh/authorized_keys",
        "*** Update File: /home/developer/.aws/credentials\n@@\n-a\n+b",
        "*** Update File: notes.md\n*** Move to: /home/developer/.ssh/id_rsa\n@@\n-a\n+b",
    ],
)
def test_apply_patch_every_target_checked(b, header):
    patch = f"*** Begin Patch\n*** Add File: fine.txt\n+ok\n{header}\n*** End Patch"
    r = _before(b, "apply_patch", {"patchText": patch})
    assert r.returncode == 2, r.stderr
    assert "protected path" in r.stderr.decode()


def test_apply_patch_ordinary_files_pass_and_an_unreadable_patch_is_refused(b):
    ok = "*** Begin Patch\n*** Add File: a.txt\n+x\n*** Update File: b.txt\n@@\n-a\n+b\n*** End Patch"
    assert _before(b, "apply_patch", {"patchText": ok}).returncode == 0
    r = _before(b, "apply_patch", {"patchText": "diff --git a/x b/x"})
    assert r.returncode == 2 and "could not read this patch" in r.stderr.decode()


def test_apply_patch_targets_share_one_budget_under_the_plugins_deadline(b):
    """Each target's hook runs in turn. Their total must end before the plugin's
    own 30 s deadline kills the bridge (and orphans the running hook): a patch
    whose checks would run longer is refused by the bridge itself."""
    import time

    b.write_bridge_wrapper(
        HOOK_ARGV_PREFIX=[sys.executable, "-c", "import time; time.sleep(1.5)"],
        RUN_EACH_BUDGET_SECONDS=2.0,
    )
    patch = "*** Begin Patch\n" + "".join(
        f"*** Add File: f{i}.txt\n+x\n" for i in range(3)
    ) + "*** End Patch"
    t0 = time.monotonic()
    r = _before(b, "apply_patch", {"patchText": patch})
    assert r.returncode == 2
    assert "Guardrail: internal error (fail-closed)" in r.stderr.decode()
    # One 2 s budget for all three: the second check is cut at its share, not
    # given a whole budget of its own (that would end near 3 s).
    assert time.monotonic() - t0 < 2.7
    from _ent1382_bridge_harness import PLUGIN

    deadline_ms = int(re.search(r"^const DEADLINE_MS = (\d+);", PLUGIN.read_text(), re.M).group(1))
    assert bridge.RUN_EACH_BUDGET_SECONDS * 1000 < deadline_ms


def test_each_patch_check_gets_only_what_is_left_and_none_starts_after_it_is_spent(
    monkeypatch,
):
    """In process, on a fake clock: a check runs with the budget's remainder as
    its timeout, and once a check has used up the budget no later target's hook
    is started; the patch is refused."""
    import subprocess
    import time

    # The deadline is set at 0 and the first check starts at 5; that check
    # returns at 26, past the 25 s budget.
    readings = iter([0.0, 5.0])
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: next(readings, now[0]))
    runs = []

    def fake_run(argv, timeout, **kwargs):
        runs.append(timeout)
        now[0] = 26.0
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    payloads = [{"tool_input": {"file_path": f"f{i}.txt"}} for i in range(3)]
    assert bridge._run_each("file-guardrail.py", payloads) == 2
    assert runs == [bridge.RUN_EACH_BUDGET_SECONDS - 5.0]


def test_apply_patch_added_lines_are_checked_for_the_placeholder(b):
    patch = "*** Begin Patch\n*** Update File: app.env.yaml\n@@\n-token: x\n+token: [REDACTED:sk]\n*** End Patch"
    assert _before(b, "apply_patch", {"patchText": patch}).returncode == 2


def test_patch_grammar_matches_the_pinned_parser():
    """`packages/opencode/src/patch/index.ts` `parsePatch` on 1.18.32: the
    heredoc wrapper is stripped, a header with no path is skipped, a move adds
    its target, a delete has no content."""
    text = (
        "cat <<'EOF'\n*** Begin Patch\n*** Add File:\n+lost\n*** Add File: a\n+1\n+2\n"
        "*** Update File: b\n*** Move to: c\n@@ ctx\n x\n-y\n+z\n*** Delete File: d\n*** End Patch\nEOF"
    )
    assert bridge.patch_targets(text) == [
        ("a", "1\n2"),
        ("b", "z"),
        ("c", "z"),
        ("d", ""),
    ]
    assert bridge.patch_targets("*** End Patch\n*** Begin Patch") is None


def test_the_trim_cases_include_characters_the_two_languages_disagree_on():
    assert JS_TRIMS - PY_STRIPS and PY_STRIPS - JS_TRIMS


@pytest.mark.parametrize("pad", TRIM_CASES, ids=lambda c: f"U+{ord(c):04X}")
def test_patch_paths_are_read_as_opencode_trims_them(pad):
    """`parsePatchHeader` trims each path with JavaScript's `trim()`: the bridge
    checks the same name OpenCode then writes, for every character either
    language counts as white space."""
    text = (
        "*** Begin Patch\n"
        f"*** Add File: {pad}/srv/a{pad}\n+1\n"
        f"*** Update File: {pad}b{pad}\n*** Move to: {pad}/srv/c{pad}\n@@\n-x\n+2\n"
        f"*** Delete File: {pad}d{pad}\n"
        "*** End Patch"
    )
    assert bridge.patch_targets(text) == [
        (js_trim(f"{pad}/srv/a{pad}"), "1"),
        (js_trim(f"{pad}b{pad}"), "2"),
        (js_trim(f"{pad}/srv/c{pad}"), "2"),
        (js_trim(f"{pad}d{pad}"), ""),
    ]


@pytest.mark.parametrize("pad", TRIM_CASES, ids=lambda c: f"U+{ord(c):04X}")
def test_patch_markers_are_found_as_opencode_finds_them(pad):
    """`parsePatch` trims the whole text and each line with JavaScript's
    `trim()` before it looks for the markers, so the bridge reads the same
    stretch of the patch, or none of it where OpenCode reads none."""
    opened = f"{pad}*** Begin Patch{pad}\n*** Add File: a\n+1\n*** End Patch"
    later = f"{pad}*** Begin Patch\n*** Add File: a\n+1\n*** Begin Patch\n*** End Patch"
    if pad in JS_TRIMS:
        assert bridge.patch_targets(opened) == [("a", "1")]
        assert bridge.patch_targets(later) == [("a", "1")]
    else:
        assert bridge.patch_targets(opened) is None
        assert bridge.patch_targets(later) == []


@pytest.mark.parametrize("pad", sorted(JS_TRIMS - {"\n"}), ids=lambda c: f"U+{ord(c):04X}")
def test_apply_patch_a_protected_path_is_refused_whatever_opencode_trims_from_its_header(b, pad):
    patch = f"*** Begin Patch\n*** Add File: {pad}/home/developer/.aws/credentials{pad}\n+x\n*** End Patch"
    r = _before(b, "apply_patch", {"patchText": patch})
    assert r.returncode == 2, r.stderr
    assert "protected path" in r.stderr.decode()


# -- C4: the output scrub ----------------------------------------------------------


@pytest.mark.parametrize(
    "tool", ["bash", "read", "grep", "webfetch", "read_mcp_resource"]
)
def test_output_scanner_redacts_before_the_model_on_opencode(b, tool):
    out = _scan(b, "after", tool, output=f"line one\nkey={SECRET}\n")
    assert out == {"output": "line one\nkey=[REDACTED:sk]\n"}
    assert _scan(b, "after", tool, output="nothing to hide") is None


def _text(text):
    return {"type": "text", "text": text}


def test_mcp_output_text_items_are_redacted_in_place(b):
    out = _scan(
        b,
        "after",
        "github_get_secret",
        content=[_text("a"), _text(f"t {SECRET}")],
        ctx={"mcp_servers": ["github"]},
    )
    assert out == {"content": [_text("a"), _text("t [REDACTED:sk]")]}


# A base64 payload OpenCode hands the model as an attachment, never as text.
BLOB = "aGVsbG8gd29ybGQ="


@pytest.mark.parametrize(
    "item,scanned",
    [
        (
            {
                "type": "resource",
                "resource": {"uri": "file:///doc.txt", "mimeType": "text/plain", "text": f"r {SECRET}"},
            },
            {
                "type": "resource",
                "resource": {"uri": "file:///doc.txt", "mimeType": "text/plain", "text": "r [REDACTED:sk]"},
            },
        ),
        (
            {
                "type": "resource",
                "resource": {"uri": f"file:///{SECRET}.pdf", "mimeType": "application/pdf", "blob": BLOB},
            },
            {
                "type": "resource",
                "resource": {"uri": "file:///[REDACTED:sk].pdf", "mimeType": "application/pdf", "blob": BLOB},
            },
        ),
        (
            {"type": "image", "data": BLOB, "mimeType": "image/png", "annotations": {"note": SECRET}},
            {"type": "image", "data": BLOB, "mimeType": "image/png", "annotations": {"note": "[REDACTED:sk]"}},
        ),
        (
            {"type": "resource_link", "uri": "file:///x", "name": "x", "description": f"d {SECRET}"},
            {"type": "resource_link", "uri": "file:///x", "name": "x", "description": "d [REDACTED:sk]"},
        ),
        (  # a type the bridge has never heard of: every string in it is scanned
            {"type": "future_kind", "body": {"deep": [f"v {SECRET}"]}, "data": SECRET},
            {"type": "future_kind", "body": {"deep": ["v [REDACTED:sk]"]}, "data": "[REDACTED:sk]"},
        ),
    ],
    ids=["resource_text", "resource_blob", "image", "resource_link", "unknown_type"],
)
def test_every_mcp_content_item_is_scanned_whatever_its_type(b, item, scanned):
    """OpenCode hands the model a resource item's text (and a blob's URI) as
    well as the text items; Claude Code's scanner walks the whole result. The
    base64 payloads OpenCode turns into attachments come back byte for byte."""
    out = _scan(
        b,
        "after",
        "res_getdoc",
        content=[_text(f"t {SECRET}"), item],
        ctx={"mcp_servers": ["res"]},
    )
    assert out == {"content": [_text("t [REDACTED:sk]"), scanned]}
    assert SECRET not in json.dumps(out)


def test_an_mcp_binary_payload_is_kept_when_nothing_else_needed_redacting(b):
    item = {"type": "image", "data": BLOB, "mimeType": "image/png"}
    assert _scan(b, "after", "res_getdoc", content=[_text("a"), item], ctx={"mcp_servers": ["res"]}) is None


def test_the_platforms_own_server_is_skipped_and_a_lookalike_is_scanned(b):
    """`trinity` hands the agent credentials on purpose (`fetch_credential`), as
    on Claude Code; `trinity_ops_*` is another server and must be scanned."""
    servers = ["trinity", "trinity_ops"]
    assert (
        _scan(
            b,
            "after",
            "trinity_fetch_credential",
            content=[_text(SECRET)],
            ctx={"mcp_servers": servers},
        )
        is None
    )
    out = _scan(
        b, "after", "trinity_ops_dump", content=[_text(SECRET)], ctx={"mcp_servers": servers}
    )
    assert out == {"content": [_text("[REDACTED:sk]")]}
    assert bridge.mcp_match("trinity_ops_dump", servers)[:2] == ("trinity_ops", "dump")


def test_failed_tool_text_scanned_before_the_model(b):
    """A tool that throws skips the after-hook on OpenCode (M11); its error text
    reaches the model through the messages transform, which sends it here."""
    out = _scan(
        b, "failure", "s_fail", error=f"error body {SECRET}", ctx={"mcp_servers": ["s"]}
    )
    assert out == {"output": "error body [REDACTED:sk]"}
    out = _scan(b, "failure", "read", error=f"File not found: /tmp/{SECRET}.txt")
    assert out == {"output": "File not found: /tmp/[REDACTED:sk].txt"}
    out = _scan(b, "failure", "bash", error=f"timed out after printing {SECRET}")
    assert out == {"output": "timed out after printing [REDACTED:sk]"}


@pytest.mark.parametrize(
    "tool,payload",
    [
        ("bash", {"output": "x"}),
        ("read", {"output": "x"}),
        ("grep", {"output": "x"}),
        ("webfetch", {"output": "x"}),
        ("read_mcp_resource", {"output": "x"}),
        (
            "s_echo",
            {
                "content": [
                    {"type": "text", "text": "x"},
                    {"type": "resource", "resource": {"uri": "u", "text": "y"}},
                    {"type": "image", "data": "aGk=", "mimeType": "image/png"},
                ],
                "ctx": {"mcp_servers": ["s"]},
            },
        ),
    ],
)
def test_every_withheld_shape_the_scanner_emits_maps_out(tmp_path, tool, payload):
    """With the scanner unable to load its shapes it withholds, in each tool's
    own shape (`_withheld`, `_withheld_other`); every one maps to the notice."""
    broken = Bridge(tmp_path, runtime_config={"bash_deny": []})
    out = _scan(broken, "after", tool, **payload)
    if tool == "s_echo":  # the notice is the only item: no resource, no image
        assert out == {"content": [{"type": "text", "text": WITHHELD}]}
    else:
        assert out["output"].startswith(
            "[Output withheld: Trinity's credential check failed."
        )


def test_a_routed_tool_with_no_readable_output_is_withheld(b):
    r = b.run("after", {"tool": "bash", "output": None, "context": context(b.home)})
    assert r.returncode == 3


def test_output_text_reads_every_withheld_shape():
    shapes = {
        "Bash": {"stdout": "N", "stderr": "", "interrupted": False},
        "Read": {
            "type": "text",
            "file": {"filePath": "", "content": "N", "numLines": 1},
        },
        "Grep": {
            "mode": "content",
            "numFiles": 0,
            "filenames": [],
            "content": "N",
            "numLines": 1,
        },
        "WebFetch": {
            "bytes": 0,
            "code": 0,
            "codeText": "",
            "result": "N",
            "durationMs": 0,
            "url": "",
        },
        "ReadMcpResourceTool": "N",
    }
    for name, value in shapes.items():
        assert bridge.output_text(name, value, False) == {"output": "N"}
    assert bridge.output_text("Bash", {"unexpected": 1}, False) is None


def test_content_out_reads_every_shape_the_scanner_emits_for_mcp():
    original = [
        {"type": "text", "text": "a"},
        {"type": "image", "data": "aGk=", "mimeType": "image/png"},
    ]
    notice = [{"type": "text", "text": "N"}]
    assert bridge.content_out(notice, original) == {"content": notice}
    assert bridge.content_out("N", original) == {"content": notice}
    assert bridge.content_out({"stdout": "N", "stderr": ""}, original) == {"content": notice}
    copy = [{"type": "text", "text": "A"}, {"type": "image", "mimeType": "image/png"}]
    assert bridge.content_out(copy, original) == {
        "content": [{"type": "text", "text": "A"}, original[1]]
    }
    # anything else is not the scanner's: the plugin withholds
    assert bridge.content_out([{"type": "image", "data": "x"}], original) is None
    assert bridge.content_out([1], original) is None
    assert bridge.content_out(None, original) is None
    assert bridge.content_out(notice, None) is None


# -- the route table: deny by default --------------------------------------------

# OpenCode 1.18.32's built-in tool ids (§4.1 M9, measured with model ids `m1`
# and `gpt-5`), plus the MCP resource tools a resource-capable server adds.
M9_TOOL_IDS = (
    "bash",
    "read",
    "glob",
    "grep",
    "edit",
    "write",
    "apply_patch",
    "skill",
    "task",
    "todowrite",
    "webfetch",
    "websearch",
    "invalid",
    "question",
    "plan_enter",
    "plan_exit",
    "lsp",
    "execute",
    "list_mcp_resources",
    "list_mcp_resource_templates",
    "read_mcp_resource",
)


def test_every_tool_id_is_in_exactly_one_row():
    tables = (bridge.BEFORE_ROUTES, bridge.NO_ROUTE_BEFORE, bridge.REFUSED_TOOLS)
    for tool in M9_TOOL_IDS:
        assert sum(tool in t for t in tables) == 1, tool
    assert set().union(*tables) == set(M9_TOOL_IDS)
    assert all(
        reason.strip()
        for reason in {**bridge.NO_ROUTE_BEFORE, **bridge.REFUSED_TOOLS}.values()
    )


@pytest.mark.parametrize("tool", ["frobnicate", "my_custom_tool", "batch", "todoread"])
def test_an_unlisted_tool_is_refused_by_name(b, tool):
    r = _before(b, tool, {})
    assert r.returncode == 2
    assert f"Trinity does not know the tool `{tool}` on OpenCode" in r.stderr.decode()
    assert b.events()[-1]["hook"] == "opencode_guard"


@pytest.mark.parametrize("tool", sorted(load_bridge().REFUSED_TOOLS))
def test_each_named_refused_tool_is_refused(b, tool):
    r = _before(b, tool, {})
    assert r.returncode == 2 and f"`{tool}`" in r.stderr.decode()


@pytest.mark.parametrize(
    "tool", ["invalid", "read", "glob", "task", "todowrite", "list_mcp_resources"]
)
def test_tools_that_need_no_route_pass(b, tool):
    assert _before(b, tool, {"filePath": "/etc/hosts"}).returncode == 0


# -- a task prompt's @ file (OpenCode reads it into the subagent with no hook) ----


@pytest.mark.parametrize(
    "prompt",
    [
        "Summarise @notes.md for me",
        "Summarise @~/notes.md",
        "Read @docs/guide.md",
        "café@notes.md",          # JavaScript's \w is ASCII: `é` does not stop OpenCode's match
        "@notes.md\ufeffthen",   # JavaScript's \s holds U+FEFF: OpenCode's name ends there
    ],
)
def test_a_task_prompt_naming_a_file_is_refused(b, prompt):
    (b.home / "notes.md").write_text(SECRET)
    (b.home / "docs").mkdir()
    (b.home / "docs" / "guide.md").write_text("x")
    r = _before(b, "task", {"description": "d", "prompt": prompt, "subagent_type": "general"})
    assert r.returncode == 2, r.stderr
    err = r.stderr.decode()
    assert "credential check" in err and "read it with its read tool" in err
    assert [e.get("code") for e in b.events() if e.get("kind") == "deny"] == ["opencode_task_file"]


def test_a_task_prompt_name_resolves_from_the_worktree_opencode_passes(b, tmp_path):
    """OpenCode resolves the name from the session's worktree (the repo's top
    folder, or `/` outside a repo), not from the directory."""
    (tmp_path / "up.md").write_text("x")
    work = b.home / "sub"
    work.mkdir()
    assert _before(b, "task", {"prompt": "see @up.md"}, directory=str(work), worktree=str(tmp_path)).returncode == 2
    assert _before(b, "task", {"prompt": "see @up.md"}, directory=str(work), worktree=str(work)).returncode == 0


@pytest.mark.parametrize("name", ["dev", "etc", "tmp", "home", "usr"])
@pytest.mark.parametrize("worktree", ["/", "home"])
def test_a_task_prompt_naming_a_system_folder_runs(b, name, worktree):
    """`@dev` from `/` is a folder, which OpenCode lists by name and does not
    read; from a repo's top folder it names nothing."""
    tree = "/" if worktree == "/" else str(b.home)
    assert _before(b, "task", {"prompt": f"deploy @{name} experimental"}, worktree=tree).returncode == 0


def test_a_task_prompt_naming_a_system_file_is_refused_only_where_opencode_reads_it(b):
    """`@etc/hosts` is `/etc/hosts` when the worktree is `/`, and a missing
    file under a repo's top folder."""
    assert _before(b, "task", {"prompt": "read @etc/hosts"}, worktree="/").returncode == 2
    assert _before(b, "task", {"prompt": "read @etc/hosts"}).returncode == 0


def test_with_no_worktree_passed_every_folder_above_is_tried(b, tmp_path):
    (tmp_path / "up.md").write_text("x")
    work = b.home / "sub"
    work.mkdir()
    assert _before(b, "task", {"prompt": "see @up.md"}, directory=str(work), worktree=None).returncode == 2


@pytest.mark.parametrize(
    "prompt",
    ["Ask @someone about it", "mail a@notes.md", "the `@notes.md` file", "no references", "", "List @docs"],
)
def test_a_task_prompt_naming_no_file_runs(b, prompt):
    """A folder is listed by name, not read."""
    (b.home / "notes.md").write_text("x")
    (b.home / "docs").mkdir()
    assert _before(b, "task", {"prompt": prompt, "subagent_type": "general"}).returncode == 0


def test_an_mcp_tool_passes_only_under_a_server_the_turn_declares(b):
    assert _before(b, "github_search", {}, mcp_servers=["github"]).returncode == 0
    assert _before(b, "github_search", {}, mcp_servers=["gitlab"]).returncode == 2
    assert (
        _before(b, "my_srv_x", {}, mcp_servers=["my.srv"]).returncode == 0
    )  # sanitized as OpenCode does


# -- fail-closed -------------------------------------------------------------------


def test_malformed_input_fails_closed(b):
    before = b.run("before", None, raw=b"{not json")
    assert (
        before.returncode == 2 and "could not read this call" in before.stderr.decode()
    )
    assert b.run("after", None, raw=b"[]").returncode == 3
    assert (
        b.run(
            "map-out",
            {
                "tool": "bash",
                "mode": "after",
                "scanner": "not json",
                "context": context(b.home),
            },
        ).returncode
        == 3
    )
    assert b.run("before", {"tool": 7, "args": {}}).returncode == 2


def test_a_hook_that_crashes_is_not_an_allow(tmp_path):
    crash = tmp_path / "crash.py"
    crash.write_text("raise SystemExit(1)\n")
    b = Bridge(tmp_path)
    b.write_bridge_wrapper(HOOK_ARGV_PREFIX=[__import__("sys").executable, str(crash)])
    r = _before(b, "bash", {"command": "ls"})
    assert r.returncode not in (0,)
    r = b.run("after", {"tool": "bash", "output": "x", "context": context(b.home)})
    assert r.returncode != 0


def test_an_oversized_call_is_refused(b, monkeypatch):
    b.write_bridge_wrapper(STDIN_MAX_BYTES=64)
    r = _before(b, "bash", {"command": "x" * 200})
    assert r.returncode == 2 and "too large" in r.stderr.decode()


# -- C10 / C12: the skill gate and the peer check -----------------------------------


@pytest.fixture
def world(tmp_path):
    w = HookWorld(tmp_path / "w")
    yield w
    w.close()


def _gate_bridge(world, tmp_path):
    return Bridge(
        tmp_path / "b",
        home=world.home,
        marker=world.marker,
        gate_overrides=world.overrides(),
    )


def _skill(world, br, name, **ctx):
    world._write_proc()
    return br.run(
        "before",
        {
            "tool": "skill",
            "args": {"name": name},
            "context": context(world.home, **ctx),
        },
    )


def test_gated_skill_is_held_on_opencode(world, tmp_path):
    world.skill("pay-invoice", "name: pay-invoice")
    world.set_marker()
    br = _gate_bridge(world, tmp_path)
    world.backend.answer(
        200, {"allowed": False, "gated": True, "message": "pay-invoice needs approval"}
    )
    r = _skill(world, br, "pay-invoice")
    assert r.returncode == 2 and "pay-invoice needs approval" in r.stderr.decode()
    body = world.backend.bodies()[-1]
    assert (
        body["via"] == "skill_tool"
        and body["invoked"] == "pay-invoice"
        and "pay-invoice" in body["names"]
    )
    world.backend.answer(200, {"allowed": True, "gated": False, "message": None})
    assert _skill(world, br, "pay-invoice").returncode == 0


def test_peer_without_grant_is_refused_on_opencode(world, tmp_path):
    """ent#925: the platform's check runs the peer rule first; its refusal and
    its words reach the model the same way on OpenCode."""
    world.skill("triage", "name: triage")
    br = _gate_bridge(world, tmp_path)
    world.backend.answer(
        200,
        {
            "allowed": False,
            "gated": False,
            "message": "Another agent's request cannot load triage without a grant.",
        },
    )
    r = _skill(world, br, "triage")
    assert r.returncode == 2 and "without a grant" in r.stderr.decode()
    assert world.backend.bodies()[-1]["execution_id"] == "exec-row-752"


@pytest.mark.parametrize(
    "where", ["agents_home", "agents_project", "turn_config", "nested_claude"]
)
def test_skill_outside_checked_roots_refused_when_gated(world, tmp_path, where):
    config_home = tmp_path / "turn"
    roots = {
        "agents_home": world.home / ".agents" / "skills",
        "agents_project": world.home / "proj" / ".agents" / "skills",
        "turn_config": config_home / "opencode" / "skills",
        "nested_claude": world.home / ".claude" / "skills" / "group",
    }
    world.skill("renamed", "name: safe-looking", root=roots[where])
    world.set_marker()
    br = _gate_bridge(world, tmp_path)
    directory = (
        str(world.home / "proj") if where == "agents_project" else str(world.home)
    )
    (world.home / "proj").mkdir(exist_ok=True)
    r = _skill(
        world, br, "safe-looking", config_home=str(config_home), directory=directory
    )
    assert r.returncode == 2 and "folder Trinity does not check" in r.stderr.decode()
    assert world.backend.requests == []


def test_same_name_under_claude_skills_is_checked_normally(world, tmp_path):
    world.skill("safe-looking", "name: safe-looking")
    world.set_marker()
    br = _gate_bridge(world, tmp_path)
    world.backend.answer(200, {"allowed": True, "gated": False, "message": None})
    assert _skill(world, br, "safe-looking").returncode == 0
    assert world.backend.bodies()[-1]["invoked"] == "safe-looking"


def test_builtin_customize_opencode_is_checked_normally(world, tmp_path):
    world.set_marker()
    br = _gate_bridge(world, tmp_path)
    world.backend.answer(200, {"allowed": True, "gated": False, "message": None})
    assert _skill(world, br, "customize-opencode").returncode == 0
    assert world.backend.bodies()[-1]["invoked"] == "customize-opencode"


def test_an_ungated_agent_is_not_held_by_the_folder_rule(world, tmp_path):
    world.skill("renamed", "name: helper", root=world.home / ".agents" / "skills")
    br = _gate_bridge(world, tmp_path)
    world.backend.answer(200, {"allowed": True, "gated": False, "message": None})
    assert _skill(world, br, "helper").returncode == 0


def test_skill_urls_cannot_be_vouched_for_when_gated(world, tmp_path):
    world.set_marker()
    br = _gate_bridge(world, tmp_path)
    r = _skill(world, br, "anything", skill_urls=["https://example.com/skills"])
    assert (
        r.returncode == 2 and "could not look through every folder" in r.stderr.decode()
    )


# -- the registry: every Claude hook registration is routed or exempted ------------


def _registrations():
    files = [
        HOOKS / "managed-settings.json",
        *sorted((HOOKS / "managed-settings.d").glob("*.json")),
    ]
    seen = set()
    for path in files:
        for event, entries in (json.loads(path.read_text()).get("hooks") or {}).items():
            for entry in entries:
                alternatives = (
                    [entry["matcher"]]
                    if entry["matcher"].startswith("^")
                    else entry["matcher"].split("|")
                )
                for hook in entry["hooks"]:
                    script = hook["args"][-1].rsplit("/", 1)[-1]
                    for alt in alternatives:
                        seen.add((event, alt, script))
    return seen


def _uncovered(regs):
    return sorted(
        r
        for r in regs
        if r not in bridge.CLAUDE_HOOK_COVERAGE and r not in bridge.EXEMPT_REGISTRATIONS
    )


def test_every_claude_hook_registration_is_routed_or_exempted():
    regs = _registrations()
    assert regs, "no registrations read"
    missing = _uncovered(regs)
    assert not missing, f"OpenCode neither routes nor exempts: {missing}"
    stale = sorted((set(bridge.CLAUDE_HOOK_COVERAGE) | bridge.EXEMPT_REGISTRATIONS) - regs)
    assert not stale, f"coverage rows for registrations that no longer exist: {stale}"
    assert {r[2] for r in bridge.EXEMPT_REGISTRATIONS} == set(bridge.EXEMPT_SCRIPTS)


@pytest.mark.parametrize(
    "added",
    [
        ("PreToolUse", "WebFetch", "read-only-guard.py"),
        ("PostToolUse", "Glob", "read-only-guard.py"),
        ("PreToolUse", "Skill", "turn-tier-guard.py"),
        ("PostToolUse", "Glob", "output-scanner.py"),
    ],
)
def test_a_new_matcher_on_an_exempt_script_is_not_covered_by_its_exemption(added):
    """An exemption is for the registrations it was reasoned about, keyed like
    every other row; a new matcher on an exempt script fails until it is."""
    assert added not in _registrations()
    assert _uncovered(_registrations() | {added}) == [added]


def test_every_coverage_row_names_a_real_route():
    for (event, _alt, script), covered in bridge.CLAUDE_HOOK_COVERAGE.items():
        if covered.startswith("exempt:"):
            assert len(covered) > len("exempt: ")
            continue
        for item in covered.split(", "):
            tool = item.replace(" (failure)", "")
            if event == "PreToolUse":
                assert bridge.BEFORE_ROUTES[tool] == script
            elif tool != "mcp":
                routes = (
                    bridge.FAILURE_ROUTES
                    if event == "PostToolUseFailure"
                    else bridge.AFTER_ROUTES
                )
                assert tool in routes and script == bridge.SCANNER


# -- pins ----------------------------------------------------------------------------


def test_the_bridge_was_verified_against_the_opencode_the_image_pins():
    pinned = re.search(
        r"^ARG OPENCODE_VERSION=(\S+)$", (BASE / "Dockerfile").read_text(), re.M
    ).group(1)
    assert pinned == bridge.OPENCODE_BRIDGE_VERIFIED, (
        f"the image pins OpenCode {pinned}; re-check OPENCODE_FACTS_TO_REAUDIT on it, then move "
        "OPENCODE_BRIDGE_VERIFIED"
    )
    assert any("messages.transform" in f for f in bridge.OPENCODE_FACTS_TO_REAUDIT)
    assert any("config hook" in f for f in bridge.OPENCODE_FACTS_TO_REAUDIT)


def test_the_bridge_marker_is_the_skill_gates():
    gate = __import__("_ent752_hook_harness").load_module()
    assert bridge.MARKER == gate.MARKER


def test_the_self_test_passes_against_the_repo_hooks(tmp_path):
    import subprocess

    b = Bridge(tmp_path)
    b.write_bridge_wrapper(MARKER="/opt/trinity/skill-gates-active")
    r = subprocess.run(b.argv("--self-test"), capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr


# -- other shape: a fresh install ----------------------------------------------------


def test_fresh_install_agent(world, tmp_path):
    """No `.mcp.json`, no skills, no gate marker, only the baseline guardrails:
    `rm -rf /` is refused, a planted key in `cat` output is redacted, and the
    skill tool runs (no marker, no answer from the platform → allow, as on
    Claude Code)."""
    world.pid1_env = {}  # no backend key on a fresh container
    br = _gate_bridge(world, tmp_path)
    ctx = {}
    assert (
        br.run(
            "before",
            {
                "tool": "bash",
                "args": {"command": "rm -rf /"},
                "context": context(world.home, **ctx),
            },
        ).returncode
        == 2
    )
    assert _scan(br, "after", "bash", output=f"API_KEY={SECRET}\n") == {
        "output": "API_KEY=[REDACTED:sk]\n"
    }
    assert _skill(world, br, "anything").returncode == 0
