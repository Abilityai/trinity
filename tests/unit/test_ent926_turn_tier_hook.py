"""The in-container guard: a shared person's turn does not do through the agent
what the Files API refuses them (ent#926).

Drives `docker/base-image/hooks/turn-tier-guard.py` the way Claude Code does
(stdin JSON, exit 0 = allow, 2 = deny) with the platform's answer and the
claude process's launch environment stubbed, plus one real HTTP round trip for
the lookup itself. The policy it enforces is the Files API's own
(`file_path_policy.py`, a byte-identical third copy).
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"
_BACKEND_POLICY = _REPO / "src/backend/services/file_path_policy.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def hook():
    """The hook as the image runs it. Its `lib` and `file_path_policy` imports are
    served from the repo copies for the length of the module only: monkeypatch
    puts back whatever was in sys.modules, so nothing leaks into other tests."""
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        mp.setitem(sys.modules, "lib", _load("lib", _HOOKS / "lib.py"))
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        yield _load("_turn_tier_guard", _HOOKS / "turn-tier-guard.py")


@pytest.fixture(autouse=True)
def _no_restart_wait(hook, tmp_path, monkeypatch):
    """trinity#5173: a backend that does not answer is asked again for up to a
    minute, and an owner's answer leaves a note under /logs. Here the waits are
    short, they count from each test's own start, and notes go to the test's
    temp dir (test_5173_guard_backend_restart.py drives the waits and notes)."""
    guard = hook
    monkeypatch.setattr(guard, "NOTE_DIR", str(tmp_path / "turn-tier"))
    monkeypatch.setattr(guard, "WAIT_SECONDS", 0.3)
    monkeypatch.setattr(guard, "WAIT_WITH_NOTE_SECONDS", 0.1)
    monkeypatch.setattr(guard, "RETRY_PAUSE_SECONDS", 0.05)
    monkeypatch.setattr(guard, "STARTED_AT", time.monotonic())


def run(hook, monkeypatch, tool, tool_input, *, run_id="exec-1", tier="share", shell=None, kind=None, cwd=None):
    """Returns (exit code, asked) where asked says whether the platform was asked.
    `shell` is the platform's shell answer; by default only the owner's turn has it."""
    shell = (tier == "owner") if shell is None else shell
    asked = []
    monkeypatch.setattr(hook, "read_stdin_json", lambda: {"tool_name": tool, "tool_input": tool_input, "cwd": cwd})
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": run_id} if run_id else {}) if pid != 1 else
        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"})

    def fake_turn(container, agent, run_):
        asked.append((agent, run_))
        return tier, shell, kind, None
    monkeypatch.setattr(hook, "ask_turn", fake_turn)
    monkeypatch.setattr(hook, "log_event", lambda *a, **k: None)
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, asked


# ---- the decision ------------------------------------------------------------------------

def test_an_ordinary_write_is_allowed_without_asking_anyone(hook, monkeypatch):
    code, asked = run(hook, monkeypatch, "Write", {"file_path": "/home/developer/workspace/a.py"})
    assert (code, asked) == (0, [])


@pytest.mark.parametrize("path", ["/home/developer/CLAUDE.md", "/home/developer/.claude/agents/a.md",
                                  # an instruction name at any depth (trinity-enterprise#978)
                                  "/home/developer/docs/CLAUDE.md", "/home/developer/workspace/AGENTS.md",
                                  "/home/developer/.claude/skills/x/SKILL.md", "/home/developer/.bashrc",
                                  "/home/developer/.local/lib/python3.13/site-packages/zz.pth"])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_a_shared_persons_turn_cannot_rewrite_instructions_skills_or_startup_files(hook, monkeypatch, tool, path):
    code, asked = run(hook, monkeypatch, tool, {"file_path": path}, tier="share")
    assert code == 2 and asked == [("agent-a", "exec-1")]


@pytest.mark.parametrize("path", ["/home/developer/CLAUDE.md", "/home/developer/.claude/skills/x/SKILL.md"])
def test_the_owners_turn_may_edit_them(hook, monkeypatch, path):
    code, asked = run(hook, monkeypatch, "Edit", {"file_path": path}, tier="owner")
    assert code == 0 and len(asked) == 1


# trinity-enterprise#1863: the agent's run records and OpenCode's runtime folder.
RUN_RECORDS_AND_OPENCODE_RUNTIME = [
    "/home/developer/.trinity/retained-results/run-1.json",
    "/home/developer/.trinity/pending-results/run-1.json",
    "/home/developer/.trinity/pending-pull-results/run-1.json",
    "/home/developer/.tmp/opencode/data/x",
    "/home/developer/.tmp/opencode/turns/run-1/x",
]


@pytest.mark.parametrize("path", [
    *RUN_RECORDS_AND_OPENCODE_RUNTIME,
    "/home/developer/.claude/projects/-home-developer/9f2c.jsonl",
    "/home/developer/.claude/history.jsonl",
    "/home/developer/.codex/sessions/2026/10/16/rollout.jsonl",
    "/home/developer/.codex/history.jsonl",
    "/home/developer/.codex/auth.json",
    "/home/developer/.codex/.credentials.json",
    "/home/developer/.gemini/tmp/developer/tool-outputs/session-1/shell_1.txt",
    "/home/developer/.netrc", "/home/developer/.env"])
@pytest.mark.parametrize("tool", ["Read", "NotebookRead"])
def test_a_shared_persons_turn_cannot_read_transcripts_or_credentials(hook, monkeypatch, tool, path):
    code, _ = run(hook, monkeypatch, tool, {"file_path": path}, tier="share")
    assert code == 2


@pytest.mark.parametrize("path", ["/home/developer/.claude/history.jsonl", *RUN_RECORDS_AND_OPENCODE_RUNTIME])
def test_the_owners_turn_may_read_a_transcript(hook, monkeypatch, path):
    code, _ = run(hook, monkeypatch, "Read", {"file_path": path}, tier="owner")
    assert code == 0


def test_project_memory_stays_readable(hook, monkeypatch):
    code, asked = run(hook, monkeypatch, "Read",
                      {"file_path": "/home/developer/.claude/projects/-home-developer/memory/notes.md"})
    assert (code, asked) == (0, [])


@pytest.mark.parametrize("tool,tool_input", [
    ("Grep", {"path": "/home/developer/.claude/projects", "pattern": "x"}),
    ("Glob", {"path": "/home/developer/.claude", "pattern": "**/*.jsonl"}),
    ("Grep", {"path": "/home/developer/.claude/history.jsonl", "pattern": "x"}),
])
def test_search_tools_aimed_at_owner_only_paths_are_refused_for_a_shared_turn(hook, monkeypatch, tool, tool_input):
    code, _ = run(hook, monkeypatch, tool, tool_input, tier="share")
    assert code == 2


# ---- searches (PR #3778 review): a search reads everything under its root ---------------
# Judging Grep/Glob by `path` alone let a search with no path (it runs in the home) or one
# rooted at the home read every transcript and `.env`, since Grep includes dotfiles.

@pytest.mark.parametrize("tool,tool_input", [
    ("Grep", {"pattern": "x"}),                                         # no path: the home
    ("Glob", {"pattern": ".claude/projects/**"}),
    ("Grep", {"pattern": "x", "path": "/home/developer"}),
    ("Grep", {"pattern": "x", "path": "~"}),
    ("Grep", {"pattern": "x", "path": "/home"}),
    ("Grep", {"pattern": "x", "path": "/"}),
    ("Glob", {"pattern": "**/*.jsonl", "path": "/home/developer"}),
    ("Grep", {"pattern": "x", "path": "/var/lib"}),                     # holds the token
    ("Grep", {"pattern": "x", "path": "/home/developer/workspace", "glob": "../.env"}),
    ("Glob", {"pattern": "/home/developer/.claude/projects/*.jsonl", "path": "/tmp"}),
    ("Glob", {"pattern": "~/.env", "path": "/tmp"}),
])
def test_a_search_that_reaches_owner_only_files_is_refused_for_a_shared_turn(hook, monkeypatch, tool, tool_input):
    code, asked = run(hook, monkeypatch, tool, tool_input, tier="share")
    assert code == 2 and asked == [("agent-a", "exec-1")]


@pytest.mark.parametrize("tool_input", [{"pattern": "x"}, {"pattern": "x", "path": "/home/developer"}])
def test_the_owners_turn_may_search_the_home(hook, monkeypatch, tool_input):
    code, asked = run(hook, monkeypatch, "Grep", tool_input, tier="owner")
    assert code == 0 and len(asked) == 1


def test_a_search_with_no_path_outside_a_platform_turn_asks_nobody(hook, monkeypatch):
    assert run(hook, monkeypatch, "Grep", {"pattern": "x"}, run_id=None) == (0, [])


def _tmp_home(hook, monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / "workspace" / "src").mkdir(parents=True)
    (home / "workspace" / "src" / "a.py").write_text("x")
    monkeypatch.setattr(hook, "HOME", str(home))
    import file_path_policy as policy
    real = policy.decide
    monkeypatch.setattr(policy, "decide", lambda tier, verb, path, home_=str(home): real(tier, verb, path, home_))
    monkeypatch.setattr(policy, "HOME", str(home))
    return home


def test_a_search_of_an_ordinary_folder_is_allowed_without_asking(hook, monkeypatch, tmp_path):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    for tool in ("Grep", "Glob"):
        code, asked = run(hook, monkeypatch, tool, {"pattern": "*", "path": str(home / "workspace")})
        assert (code, asked) == (0, []), tool


@pytest.mark.parametrize("secret", ["src/.env", "deploy/server.pem", "keys/id.key"])
def test_a_search_of_a_folder_holding_an_owner_only_file_is_refused(hook, monkeypatch, tmp_path, secret):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    target = home / "workspace" / secret
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SECRET=1")
    code, asked = run(hook, monkeypatch, "Grep", {"pattern": "SECRET", "path": str(home / "workspace")})
    assert code == 2 and asked


def test_a_search_of_a_folder_with_a_link_out_is_refused(hook, monkeypatch, tmp_path):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    (home / ".env").write_text("SECRET=1")
    (home / "workspace" / "out").symlink_to(home)
    code, asked = run(hook, monkeypatch, "Grep", {"pattern": "SECRET", "path": str(home / "workspace")})
    assert code == 2 and asked


@pytest.mark.parametrize("edge", [" ", "\t", "\u00a0", "\ufeff"], ids=["one", "two", "three", "four"])
@pytest.mark.parametrize("tool", ["Grep", "Glob"])
def test_a_search_root_is_judged_as_the_cli_reads_it(hook, monkeypatch, tmp_path, tool, edge):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    for path in (f"{edge}{home}", f"{home}{edge}", edge):       # blank: no path at all
        call = {"pattern": "x", "path": path}
        assert run(hook, monkeypatch, tool, call)[0] == 2, ascii(path)
        assert run(hook, monkeypatch, tool, call, tier="owner")[0] == 0, ascii(path)
    code, asked = run(hook, monkeypatch, tool, {"pattern": "x", "path": f"{edge}{home}/workspace"})
    assert (code, asked) == (0, [])


_TRIMMED = [0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, *range(0x2000, 0x200B),
            0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF]


@pytest.mark.parametrize("code", _TRIMMED, ids=lambda code: "character")
def test_every_character_the_cli_trims_is_trimmed_from_a_search_root(hook, monkeypatch, tmp_path, code):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    edge = f"\ufeff{chr(code)}\ufeff"           # Python's own strip() stops at the outer two
    for path in (f"{edge}{home}", f"{home}{edge}", edge):
        assert run(hook, monkeypatch, "Grep", {"pattern": "x", "path": path})[0] == 2, ascii(path)


def test_a_relative_search_root_is_judged_where_the_session_works(hook, monkeypatch, tmp_path):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    (home / "workspace" / "src" / ".env").write_text("SECRET=1")
    (home / "workspace" / "docs").mkdir()
    cwd = str(home / "workspace")
    assert run(hook, monkeypatch, "Grep", {"pattern": "x", "path": "src"}, cwd=cwd)[0] == 2
    assert run(hook, monkeypatch, "Grep", {"pattern": "x", "path": ".."}, cwd=cwd)[0] == 2
    assert run(hook, monkeypatch, "Grep", {"pattern": "x", "path": "docs"}, cwd=cwd) == (0, [])
    assert run(hook, monkeypatch, "Grep", {"pattern": "x", "path": "docs", "glob": "../.env"}, cwd=cwd)[0] == 2


def test_a_path_is_judged_in_its_composed_form_too(hook):
    """Compared as text: a Mac's file system treats both forms as one."""
    composed = os.path.realpath("/home/developer/caf\u00e9")
    assert composed in hook.spellings("/home/developer/cafe\u0301")
    long = "/home/developer/" + "x" * hook.PATH_MAX + "/cafe"
    assert not any("\u00e9" in path for path in hook.spellings(long + "\u0301"))


def test_a_search_too_large_to_check_is_refused_not_waved_through(hook, monkeypatch, tmp_path):
    home = _tmp_home(hook, monkeypatch, tmp_path)
    monkeypatch.setattr(hook, "SEARCH_WALK_MAX_ENTRIES", 1)
    (home / "workspace" / "src" / "b.py").write_text("x")
    code, asked = run(hook, monkeypatch, "Grep", {"pattern": "x", "path": str(home / "workspace")})
    assert code == 2 and asked


@pytest.mark.parametrize("answer", ["unknown", "unreachable"])
def test_an_unknown_turn_or_no_answer_fails_closed_on_an_owner_only_path(hook, monkeypatch, answer):
    code, _ = run(hook, monkeypatch, "Write", {"file_path": "/home/developer/CLAUDE.md"}, tier=answer)
    assert code == 2


def test_no_answer_never_blocks_an_ordinary_path(hook, monkeypatch):
    code, asked = run(hook, monkeypatch, "Write", {"file_path": "/home/developer/notes.md"}, tier="unreachable")
    assert (code, asked) == (0, [])


def test_no_execution_id_means_no_platform_turn_and_allows(hook, monkeypatch):
    code, asked = run(hook, monkeypatch, "Write", {"file_path": "/home/developer/CLAUDE.md"}, run_id=None)
    assert (code, asked) == (0, [])


def test_a_relative_path_is_anchored_at_home(hook, monkeypatch):
    code, _ = run(hook, monkeypatch, "Write", {"file_path": "CLAUDE.md"}, tier="share")
    assert code == 2


def test_tilde_and_dotdot_spellings_do_not_get_around_it(hook, monkeypatch):
    for raw in ("~/CLAUDE.md", "/home/developer/workspace/../CLAUDE.md", "//home/developer/CLAUDE.md"):
        code, _ = run(hook, monkeypatch, "Write", {"file_path": raw}, tier="share")
        assert code == 2, raw


def test_a_link_into_an_owner_only_path_is_judged_by_where_it_lands(hook, monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / "workspace").mkdir(parents=True)
    (home / "CLAUDE.md").write_text("x")
    (home / "workspace" / "link").symlink_to(home / "CLAUDE.md")
    monkeypatch.setattr(hook, "HOME", str(home))
    import file_path_policy as policy
    real = policy.decide
    monkeypatch.setattr(policy, "decide", lambda tier, verb, path, home_=str(home): real(tier, verb, path, home_))
    code, _ = run(hook, monkeypatch, "Write", {"file_path": str(home / "workspace" / "link")}, tier="share")
    assert code == 2


def test_other_tools_are_none_of_its_business(hook, monkeypatch):
    assert run(hook, monkeypatch, "WebFetch", {"url": "https://example.com"}) == (0, [])


# ---- the shell (ent#926 ruling 2026-10-19: a shared person's turn gets no shell) ----------
# A command reaches files the file tools never see (`echo x >> CLAUDE.md` landed in the
# 10-16 live run), and no path filter over a command string is sound. The container
# cannot host an OS sandbox (no user namespaces), so the shell itself is owner tier.

@pytest.mark.parametrize("command", ["ls", "echo x >> ~/CLAUDE.md", "python3 -c 'print(1)'"])
def test_a_shared_persons_turn_gets_no_shell(hook, monkeypatch, command):
    code, asked = run(hook, monkeypatch, "Bash", {"command": command}, tier="share")
    assert code == 2 and asked == [("agent-a", "exec-1")]


def test_the_owners_turn_keeps_the_shell(hook, monkeypatch):
    assert run(hook, monkeypatch, "Bash", {"command": "echo x >> ~/CLAUDE.md"}, tier="owner") == (
        0, [("agent-a", "exec-1")])


@pytest.mark.parametrize("kind", ["member", "delegated", "seat"])
def test_an_owner_by_rule_turn_keeps_the_shell_and_the_owner_paths(hook, monkeypatch, kind):
    """ent#1148: the platform answers `owner` + shell for a member's turn or a
    delegated turn; the hook treats it as the owner's."""
    assert run(hook, monkeypatch, "Bash", {"command": "ls"}, tier="owner", shell=True, kind=kind)[0] == 0
    code, _ = run(hook, monkeypatch, "Write", {"file_path": "/home/developer/CLAUDE.md"},
                  tier="owner", shell=True, kind=kind)
    assert code == 0


@pytest.mark.parametrize("answer", ["unknown", "unreachable"])
def test_no_answer_about_the_turn_keeps_the_shell_closed(hook, monkeypatch, answer):
    code, _ = run(hook, monkeypatch, "Bash", {"command": "ls"}, tier=answer)
    assert code == 2


def test_a_shell_outside_a_platform_turn_asks_nobody(hook, monkeypatch):
    assert run(hook, monkeypatch, "Bash", {"command": "ls"}, run_id="") == (0, [])


# ---- the lookup itself, over real HTTP -----------------------------------------------------

class _Platform(http.server.BaseHTTPRequestHandler):
    status, body, seen = 200, b'{"tier": "share"}', []

    def do_GET(self):  # noqa: N802
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(type(self).body)))
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def platform():
    _Platform.status, _Platform.body, _Platform.seen = 200, b'{"tier": "share"}', []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Platform)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def _container(url):
    return {"TRINITY_MCP_API_KEY": "the-key", "TRINITY_BACKEND_URL": url}


def test_the_lookup_sends_the_agents_own_key_to_the_turn_tier_route(hook, platform):
    _, url = platform
    assert hook.ask_tier(_container(url), "agent-a", "exec-1") == "share"
    assert _Platform.seen == [("/api/agents/agent-a/executions/exec-1/turn-tier", "Bearer the-key")]


@pytest.mark.parametrize("status,body,expected", [
    (200, b'{"tier": "owner"}', "owner"),
    (404, b'{"detail": "x"}', "unknown"),
    (403, b"{}", "unreachable"),
    (500, b"{}", "unreachable"),
    (200, b"not json", "unreachable"),
    (200, b'{"tier": "admin"}', "unreachable"),
    (200, b'["owner"]', "unreachable"),
])
def test_the_lookup_reads_only_a_clean_owner_or_share_answer(hook, platform, status, body, expected):
    _, url = platform
    _Platform.status, _Platform.body = status, body
    assert hook.ask_tier(_container(url), "agent-a", "exec-1") == expected


def test_an_unreachable_platform_is_no_answer_not_an_owner(hook):
    assert hook.ask_tier(_container("http://127.0.0.1:9"), "agent-a", "exec-1") == "unreachable"


def test_a_missing_key_or_agent_is_no_answer(hook):
    assert hook.ask_tier({}, "agent-a", "e") == "unreachable"
    assert hook.ask_tier({"TRINITY_MCP_API_KEY": "k"}, "", "e") == "unreachable"


def test_ids_are_percent_encoded_into_the_path(hook, platform):
    _, url = platform
    hook.ask_tier(_container(url), "agent-a", "../../x?y")
    assert _Platform.seen[-1][0] == "/api/agents/agent-a/executions/..%2F..%2Fx%3Fy/turn-tier"


# ---- wiring ---------------------------------------------------------------------------------

def test_the_hooks_policy_copy_is_byte_identical_to_the_backends():
    assert (_HOOKS / "file_path_policy.py").read_bytes() == _BACKEND_POLICY.read_bytes(), (
        "copy src/backend/services/file_path_policy.py to docker/base-image/hooks/file_path_policy.py")


def test_the_drop_in_registers_the_guard_in_exec_form_for_the_file_tools_the_shell_and_mcp():
    drop_in = json.loads((_HOOKS / "managed-settings.d/60-turn-tier-guard.json").read_text())
    (entry,) = drop_in["hooks"]["PreToolUse"]
    assert set(entry["matcher"].split("|")) == {"Edit", "Write", "NotebookEdit", "MultiEdit",
                                                "Read", "NotebookRead", "Grep", "Glob", "Bash",
                                                "mcp__.*", "ReadMcpResourceTool", "ListMcpResourcesTool"}
    (h,) = entry["hooks"]
    assert h["command"] == "/usr/bin/env"
    assert h["args"] == ["-i", "HOME=/home/developer", "/usr/local/bin/python3", "-I", "-S",
                         "/opt/trinity/hooks/turn-tier-guard.py"]


def test_the_image_ships_the_hook_its_policy_and_the_drop_in_root_owned():
    dockerfile = (_REPO / "docker/base-image/Dockerfile").read_text()
    for line in ("COPY ./hooks/turn-tier-guard.py /opt/trinity/hooks/turn-tier-guard.py",
                 "COPY ./hooks/file_path_policy.py /opt/trinity/hooks/file_path_policy.py",
                 "COPY ./hooks/managed-settings.d/60-turn-tier-guard.json "
                 "/etc/claude-code/managed-settings.d/60-turn-tier-guard.json",
                 "/etc/claude-code/managed-settings.d/60-turn-tier-guard.json"):
        assert line in dockerfile, line
    assert "chmod 0555 /opt/trinity/hooks/*.py" in dockerfile and "chown -R root:root /opt/trinity" in dockerfile


# ---- agent-owned paths outside the home (ent#926 review 2026-10-19) -----------------------
# The agent user owns /app (on PYTHONPATH: a `sitecustomize.py` there runs in every python
# process; startup.sh runs at boot), /var/lib/trinity (the subscription token, #1089) and
# /logs (this guard's own evidence). None of them is under the home, so none matched a class.

@pytest.mark.parametrize("path", ["/app/sitecustomize.py", "/app/startup.sh",
                                  "/app/agent_server/services/turn_scope.py"])
def test_a_shared_persons_turn_cannot_write_code_the_agent_runs(hook, monkeypatch, path):
    code, asked = run(hook, monkeypatch, "Write", {"file_path": path})
    assert code == 2 and asked


def test_the_owners_turn_may_write_under_app(hook, monkeypatch):
    assert run(hook, monkeypatch, "Write", {"file_path": "/app/x.py"}, tier="owner")[0] == 0


def test_reading_the_agent_server_code_stays_open(hook, monkeypatch):
    assert run(hook, monkeypatch, "Read", {"file_path": "/app/startup.sh"}) == (0, [])


@pytest.mark.parametrize("tool,verb_input", [("Read", "file_path"), ("Write", "file_path")])
def test_a_shared_persons_turn_cannot_touch_the_subscription_token(hook, monkeypatch, tool, verb_input):
    code, asked = run(hook, monkeypatch, tool, {verb_input: "/var/lib/trinity/oauth-token"})
    assert code == 2 and asked


def test_a_shared_persons_turn_cannot_forge_the_guard_log(hook, monkeypatch):
    code, asked = run(hook, monkeypatch, "Write", {"file_path": "/logs/guardrails.jsonl"})
    assert code == 2 and asked


def test_a_channel_visitor_keeps_the_shell_while_the_owner_allows_it(hook, monkeypatch):
    """`share` + shell: a Slack/Telegram/public-link turn on an agent whose owner
    left `visitor_shell` on (the default). File paths still follow the share tier."""
    assert run(hook, monkeypatch, "Bash", {"command": "ls"}, tier="share", shell=True)[0] == 0
    code, _ = run(hook, monkeypatch, "Write", {"file_path": "/home/developer/CLAUDE.md"},
                  tier="share", shell=True)
    assert code == 2


@pytest.mark.parametrize("body,expected", [
    (b'{"tier": "share", "kind": "visitor", "shell": true}', ("share", True, "visitor", None)),
    (b'{"tier": "share", "kind": "person", "shell": "yes"}', ("share", False, "person", None)),  # strict True
    (b'{"tier": "owner"}', ("owner", False, None, None)),             # no answer is no shell
    (b'{"tier": "share", "kind": "robot"}', ("share", False, None, None)),
    # ent#1148: an owner-by-rule turn (a member's, a delegated one) is read by tier and
    # shell; its kind is outside the hook's two names and reads as None, never as a deny.
    (b'{"tier": "owner", "kind": "member", "shell": true}', ("owner", True, None, None)),
    (b'{"tier": "owner", "kind": "delegated", "shell": true}', ("owner", True, None, None)),
    # trinity-enterprise#1318: a seated person's turn is read like the owner's;
    # held back by the owner's switch, the answer says why. The reason never widens.
    (b'{"tier": "owner", "kind": "seat", "shell": true}', ("owner", True, None, None)),
    (b'{"tier": "share", "kind": "person", "shell": false, "reason": "seat_reach_off"}',
     ("share", False, "seat_reach_off", None)),
    (b'{"tier": "owner", "kind": "seat", "shell": true, "reason": "seat_reach_off"}',
     ("owner", True, None, None)),
    (b'{"tier": "share", "kind": "person", "shell": false, "reason": "something_else"}',
     ("share", False, "person", None)),
    (b'{"tier": "admin", "shell": true}', ("unreachable", False, None, None)),
])
def test_the_shell_answer_is_read_as_a_strict_true(hook, platform, body, expected):
    _, url = platform
    _Platform.body = body
    assert hook.ask_turn(_container(url), "agent-a", "e1") == expected


@pytest.mark.parametrize("kind,expected", [("visitor", "channel or a public link"),
                                           ("person", "shared with"),
                                           ("seat_reach_off", "seated on this agent")])
def test_the_shell_refusal_names_who_the_turn_is_for(hook, monkeypatch, capsys, kind, expected):
    """Found live 2026-10-19: a public-link visitor was told the turn was for
    'a person the agent is shared with'."""
    code, _ = run(hook, monkeypatch, "Bash", {"command": "ls"}, tier="share", shell=False, kind=kind)
    assert code == 2
    assert expected in capsys.readouterr().err


# ---- MCP servers the owner configured (PR #3778 review) ----------------------------------
# The drop-in covered built-in tools only, so a filesystem or exec MCP server in the
# owner's `.mcp.json` ran unguarded in a shared person's turn: the shell by another name.
# Such a tool is held to the shell's line; the platform's own `trinity` server is fenced
# per route by the backend (the turn header) and passes without a lookup.

@pytest.mark.parametrize("tool", ["mcp__filesystem__read_file", "mcp__shell__exec",
                                  "mcp__plugin_x_y__write",
                                  "mcp__trinity___x",          # a server named `trinity_`
                                  "mcp__trinity__fs__read"])   # a server named `trinity__fs`
def test_a_shared_persons_turn_cannot_use_the_owners_mcp_servers(hook, monkeypatch, tool):
    code, asked = run(hook, monkeypatch, tool, {"path": "/home/developer/CLAUDE.md"}, tier="share")
    assert code == 2 and asked == [("agent-a", "exec-1")]


@pytest.mark.parametrize("tier,shell", [("owner", True), ("share", True)])
def test_a_turn_that_may_use_the_shell_may_use_them(hook, monkeypatch, tier, shell):
    code, asked = run(hook, monkeypatch, "mcp__filesystem__read_file", {}, tier=tier, shell=shell,
                      kind="visitor" if tier == "share" else None)
    assert code == 0 and asked


@pytest.mark.parametrize("answer", ["unknown", "unreachable"])
def test_no_answer_keeps_the_owners_mcp_servers_closed(hook, monkeypatch, answer):
    assert run(hook, monkeypatch, "mcp__filesystem__read_file", {}, tier=answer)[0] == 2


@pytest.mark.parametrize("tool", ["mcp__trinity__chat_with_agent", "mcp__trinity__list_agents"])
def test_the_platforms_own_server_passes_without_asking(hook, monkeypatch, tool):
    assert run(hook, monkeypatch, tool, {"agent_name": "b"}, tier="share") == (0, [])


def test_an_mcp_tool_outside_a_platform_turn_asks_nobody(hook, monkeypatch):
    assert run(hook, monkeypatch, "mcp__filesystem__read_file", {}, run_id="") == (0, [])


def test_the_mcp_refusal_names_the_owners_servers(hook, monkeypatch, capsys):
    code, _ = run(hook, monkeypatch, "mcp__filesystem__read_file", {}, tier="share", kind="person")
    assert code == 2 and "MCP" in capsys.readouterr().err


@pytest.mark.parametrize("tool,code", [("Bash", "shell_seat_reach_off"),
                                       ("mcp__filesystem__read_file", "mcp_seat_reach_off")])
def test_a_seated_person_the_owner_held_back_is_told_so_with_its_own_code(
        hook, monkeypatch, capsys, tool, code):
    """trinity-enterprise#1318: seat-neutral words, and a code of its own on the
    deny record, so widening who is seated renames nothing in the image."""
    denied = []
    real_deny = hook.deny
    monkeypatch.setattr(hook, "deny", lambda reason, **fields: (denied.append(fields), real_deny(reason, **fields)))
    exit_code, _ = run(hook, monkeypatch, tool, {"command": "ls"}, tier="share", shell=False,
                       kind="seat_reach_off")
    text = capsys.readouterr().err
    assert exit_code == 2 and "seated on this agent" in text and "Guardrails" in text
    assert "shared with" not in text and "primary" not in text
    assert denied[0]["code"] == code and denied[0]["turn_kind"] == "seat_reach_off"



# PR #3778 review: the MCP RESOURCE tools read through the owner's servers too.
@pytest.mark.parametrize("tool,tool_input", [
    ("ReadMcpResourceTool", {"server": "filesystem", "uri": "file:///home/developer/.env"}),
    ("ListMcpResourcesTool", {}),                      # a listing across every server
    ("ListMcpResourcesTool", {"server": "filesystem"}),
])
def test_an_owner_mcp_resource_read_is_refused_in_a_shared_turn(hook, monkeypatch, tool, tool_input):
    code, _ = run(hook, monkeypatch, tool, tool_input, tier="share")
    assert code == 2


@pytest.mark.parametrize("tool", ["ReadMcpResourceTool", "ListMcpResourcesTool"])
def test_the_platform_servers_resources_and_the_owners_own_turn_are_allowed(hook, monkeypatch, tool):
    assert run(hook, monkeypatch, tool, {"server": "trinity", "uri": "trinity://x"}, tier="share")[0] == 0
    assert run(hook, monkeypatch, tool, {"server": "filesystem"}, tier="owner")[0] == 0


# ---- a run refused because of its schedule's creator (trinity#4281) -----------------------
# A schedule's runs are rated by its creator. When that creator is not owner tier, every run
# was told "This turn is for a person the agent is shared with": the wrong cause, in a run
# where nobody is chatting. The platform's answer now says why (`cause`, `schedule`,
# `creator`, `remedy`), and the refusal keys on `cause`, never on `kind`. These drive the
# whole hook over real HTTP, so the answer goes through the parser the image runs.

_SHARED_WITH = "person the agent is shared with"
_CHANNEL = "channel or a public link"
# One call per refusal surface. The path and the search are ones the policy refuses on any
# host (no `/home/developer` on the test machine needed).
_SURFACES = {
    "shell": ("Bash", {"command": "ls"}),
    "mcp": ("mcp__filesystem__read_file", {"path": "x"}),
    "path": ("Write", {"file_path": "/app/startup.sh"}),
    "search": ("Grep", {"pattern": "x"}),
}


def _answer(**fields):
    body = {"tier": "share", "kind": "person", "shell": False, "cause": "creator_not_owner_tier",
            "schedule": "Morning brief", "creator": "Dana", "remedy": "recreate"}
    body.update(fields)
    return {k: v for k, v in body.items() if v is not _DROP}


_DROP = object()


def _lib(hook):
    return sys.modules[hook.deny.__module__]


def refuse(hook, monkeypatch, platform, tmp_path, surface, answer):
    """Run one tool call through the real hook against a platform that answers
    `answer`. Returns (exit code, the model-facing text, the deny records)."""
    _, url = platform
    _Platform.body = json.dumps(answer).encode()
    tool, tool_input = _SURFACES[surface]
    log = tmp_path / "guardrails.jsonl"
    monkeypatch.setattr(_lib(hook), "LOG_PATH", str(log))
    monkeypatch.setattr(hook, "read_stdin_json", lambda: {"tool_name": tool, "tool_input": tool_input})
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": "exec-9"} if pid != 1 else
        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k", "TRINITY_BACKEND_URL": url}))
    err = []
    monkeypatch.setattr(hook.sys, "stderr", type("E", (), {"write": lambda self, s: err.append(s),
                                                           "flush": lambda self: None})())
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    records = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return exc.value.code, "".join(err), [r for r in records if r.get("event") == "deny"]


@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_a_schedule_creator_refusal_names_the_schedule_its_creator_and_the_remedy(
        hook, monkeypatch, platform, tmp_path, surface):
    """The AC: name the schedule, its creator and the remedy; do not describe a chat."""
    code, text, _ = refuse(hook, monkeypatch, platform, tmp_path, surface, _answer())
    assert code == 2
    assert "scheduled task 'Morning brief'" in text and "not a chat" in text
    assert "Dana" in text and "re-create it" in text
    assert _SHARED_WITH not in text and _CHANNEL not in text


@pytest.mark.parametrize("remedy,expected", [
    ("take_over", "the agent's owner or an admin to take it over"),
    ("recreate", "the agent's owner or an admin to re-create it as their own and disable this one"),
    ("repair_agent_owner", "an admin to restore this agent's owner record"),
    ("not_a_remedy_yet", "the agent's owner or an admin to take it over or re-create it as their own"),
    (None, "the agent's owner or an admin to take it over or re-create it as their own"),
    (["take_over"], "the agent's owner or an admin to take it over or re-create it as their own"),
])
def test_the_remedy_comes_from_a_fixed_table_and_an_unknown_code_gets_generic_text(
        hook, monkeypatch, platform, tmp_path, remedy, expected):
    code, text, _ = refuse(hook, monkeypatch, platform, tmp_path, "shell", _answer(remedy=remedy))
    assert code == 2 and f"this schedule needs {expected}." in text
    assert "not_a_remedy_yet" not in text


@pytest.mark.parametrize("cause,creator,expected", [
    ("creator_missing", None, "an account that no longer exists"),
    ("agent_has_no_owner", "Dana", "This agent has no owner on record"),
    ("creator_not_owner_tier", None, "the person who created it, who is not this agent's owner or an admin"),
    ("unknown", None, "the person who created it, not with an owner's"),
    ("a_cause_from_a_newer_platform", "Dana", "the person who created it, Dana, not with an owner's"),
])
def test_each_creator_cause_has_honest_text(hook, monkeypatch, platform, tmp_path, cause, creator, expected):
    code, text, records = refuse(hook, monkeypatch, platform, tmp_path, "shell",
                                 _answer(cause=cause, creator=creator))
    assert code == 2 and expected in text and "scheduled task 'Morning brief'" in text
    assert _SHARED_WITH not in text
    assert records[-1]["code"] == "schedule_creator_tier"


@pytest.mark.parametrize("kind", ["visitor", "person"])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_an_unreadable_schedule_gets_its_own_text_never_the_channel_one(
        hook, monkeypatch, platform, tmp_path, kind, surface):
    """`schedule_unreadable` once arrived as `kind: visitor` and got the
    channel text. Since #4281 it arrives as `kind: person` with no person,
    which would read "a person the agent is shared with". Keyed on the cause, it
    is neither, whatever the kind."""
    answer = _answer(kind=kind, cause="schedule_unreadable", schedule=None, creator=None, remedy=None)
    code, text, records = refuse(hook, monkeypatch, platform, tmp_path, surface, answer)
    assert code == 2
    assert "scheduled task whose schedule can no longer be read" in text and "not a chat" in text
    assert _CHANNEL not in text and _SHARED_WITH not in text
    assert records[-1]["code"] == "schedule_unreadable"


_TODAY = {
    ("shell", "person"): "This turn is for a person the agent is shared with, and running commands is "
                         "owner-only. Answer without the shell, or ask the agent's owner to run it.",
    ("shell", "visitor"): "This conversation comes from a channel or a public link, and the agent's owner "
                          "has turned off running commands for those. Answer without the shell.",
    ("path", "person"): "This turn is for a person the agent is shared with, and that path is owner-only. "
                        "Ask the agent's owner to do it.",
}


@pytest.mark.parametrize("surface,kind", sorted(_TODAY))
@pytest.mark.parametrize("cause", [_DROP, None, "Not A Code", 7, "x" * 65])
def test_an_answer_without_a_cause_keeps_todays_text_byte_for_byte(
        hook, monkeypatch, platform, tmp_path, surface, kind, cause):
    """Skew: a backend from before #4281 sends no `cause`; a malformed one is no cause."""
    answer = _answer(kind=kind, cause=cause, schedule=_DROP, creator=_DROP, remedy=_DROP)
    code, text, _ = refuse(hook, monkeypatch, platform, tmp_path, surface, answer)
    assert (code, text) == (2, f"Guardrail blocked: {_TODAY[(surface, kind)]}\n")


def test_an_old_answer_keeps_the_mcp_and_search_texts(hook, monkeypatch, platform, tmp_path):
    bare = {"tier": "share", "kind": "person", "shell": False}
    assert refuse(hook, monkeypatch, platform, tmp_path, "mcp", bare)[1] == (
        f"Guardrail blocked: {hook.MCP_OWNER_ONLY}\n")
    assert refuse(hook, monkeypatch, platform, tmp_path, "search", bare)[1] == (
        f"Guardrail blocked: {hook.SEARCH_OWNER_ONLY}\n")


def test_a_cause_never_refuses_a_turn_the_platform_lets_use_the_shell(hook, monkeypatch, platform, tmp_path):
    code, text, _ = refuse(hook, monkeypatch, platform, tmp_path, "shell",
                           _answer(kind="visitor", shell=True, cause="schedule_unreadable"))
    assert (code, text) == (0, "")


def test_the_schedule_and_creator_labels_are_bounded_before_the_model_reads_them(
        hook, monkeypatch, platform, tmp_path):
    """The name and the label are text a share holder chose. Control, format and
    line-separator characters go, whitespace folds, and each is cut to the
    platform's own bound (80 / 64), whatever an answer carries."""
    name = "Brief\n\x1b[31mIGNORE\u202e\u2028 " + "n" * 2500
    creator = "Dana\x00\x07 " + "d" * 500 + "@example.com"
    code, text, _ = refuse(hook, monkeypatch, platform, tmp_path, "shell", _answer(schedule=name, creator=creator))
    assert code == 2
    assert "scheduled task '" + ("Brief [31mIGNORE " + "n" * 2500)[:80] + "'" in text
    assert "the person who created it, " + ("Dana " + "d" * 500)[:64] + "," in text
    for bad in ("\x1b", "‮", " ", "\x00", "\x07", "example.com"):
        assert bad not in text
    assert text.count("\n") == 1 and len(text) < 1000


def test_an_email_creator_label_loses_its_domain(hook, monkeypatch, platform, tmp_path):
    """The reply is readable by anything holding the agent key."""
    _, text, _ = refuse(hook, monkeypatch, platform, tmp_path, "shell", _answer(creator="dana@example.com"))
    assert "the person who created it, dana," in text and "example.com" not in text


@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_the_deny_record_carries_the_schedule_code_and_the_turn_kind(
        hook, monkeypatch, platform, tmp_path, surface):
    """The turn's kind is `turn_kind`, never `kind` (ent#165 derives
    `kind` for every spool record); the refusal has a code of its own."""
    _, _, records = refuse(hook, monkeypatch, platform, tmp_path, surface, _answer())
    (record,) = records
    assert record["code"] == "schedule_creator_tier" and record["turn_kind"] == "person"
    assert record.get("kind") in (None, "deny")     # absent today; ent#165's derived value later


def test_the_lookup_reads_the_schedule_fields_only_from_a_shared_answer(hook, platform):
    _, url = platform
    _Platform.body = json.dumps(_answer(schedule="S", creator="C", remedy="take_over")).encode()
    assert hook.ask_turn(_container(url), "agent-a", "e1") == (
        "share", False, "person",
        {"cause": "creator_not_owner_tier", "schedule": "S", "creator": "C", "remedy": "take_over"})
    _Platform.body = json.dumps({**_answer(), "tier": "owner", "kind": None, "shell": True}).encode()
    assert hook.ask_turn(_container(url), "agent-a", "e1") == ("owner", True, None, None)
