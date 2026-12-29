#!/usr/bin/env python3
"""The OpenCode guard bridge (trinity-enterprise#1382).

OpenCode has no Claude-style hooks; it loads plugins. The Trinity guard plugin
(`/opt/trinity/opencode-guard/index.js`, root-owned) spawns this file for every
tool call, exactly as the managed settings spawn a hook for Claude Code:

    /usr/bin/env -i HOME=/home/developer /usr/local/bin/python3 -I -S \
        /opt/trinity/hooks/opencode-bridge.py <before|after|failure|map-out>

It maps the OpenCode call onto the Claude hook payload and runs the EXISTING
hook in this same process (`execv`), so the hook's parent is still the opencode
process and its `/proc/<ppid>` reads (the execution id, the project dir) see
what they see under Claude Code. There is one deny-list, one scanner and one
gate; nothing here decides a policy of its own except what OpenCode alone
needs: which tool ids exist, and which skill folders the gate cannot see.

Protocol (stdin one JSON object, from the plugin):

* `before` `{tool, args, context}` → exit 0 with empty stdout allows; exit 2
  refuses with the reason on stderr (the plugin throws it, and the model reads
  it). Every other outcome refuses (fail-closed).
* `after` `{tool, args, output | content, context}` and `failure` `{tool,
  error, context}` → exit 0 with empty stdout leaves the output as it is; exit
  0 with stdout is the scanner's answer, which the plugin hands to `map-out`
  once; any other exit withholds the output. An MCP tool's result is its whole
  `content` array, every item of every type.
* `map-out` `{tool, mode, scanner, context, content?}` → `{"output": str}` or
  `{"content": [...]}` on stdout: what OpenCode hands the model.

`context` carries what the plugin read from its own process: `directory`,
`worktree`, `config_home`, `config_dir`, `mcp_servers`, `skill_paths`,
`skill_urls`.

Stdlib only; runs under `-I -S`.
"""

import json
import os
import re
import stat
import sys
import tempfile

HOOKS_DIR = "/opt/trinity/hooks"
PYTHON = "/usr/local/bin/python3"
# The argv the routed hook runs under: the registered interpreter and flags.
# Tests put a wrapper in front of the hook path; nothing reads it from the env.
HOOK_ARGV_PREFIX = (PYTHON, "-I", "-S")
USER_HOME = "/home/developer"
# Must equal `_skill_gate.MARKER` (unit-tested).
MARKER = "/opt/trinity/skill-gates-active"

# The OpenCode release the facts below were measured on. A unit test fails when
# the image's `OPENCODE_VERSION` moves, until each fact is re-checked on it.
OPENCODE_BRIDGE_VERIFIED = "1.18.32"
OPENCODE_FACTS_TO_REAUDIT = (
    "a plugin named in the per-turn config loads with OPENCODE_DISABLE_DEFAULT_PLUGINS=1; it must be an ES "
    "module with a named function export (a CommonJS export fails to load, logged only, and the turn runs on)",
    "a throw in tool.execute.before stops the tool, the thrown message is the tool result the model reads, "
    "and tool.execute.after does not run (also for MCP tools, a task subagent's tools and apply_patch)",
    "assigning output.output in tool.execute.after changes what the model receives; an MCP tool's after-hook "
    "gets {content: [...]} with no output, and replacing that array's items in place reaches the model; "
    "OpenCode hands the model every text item's text and a resource item's text (and a blob's uri when it "
    "omits it), and an image's data or a resource's blob as an attachment",
    "a workspace config cannot remove the platform's plugin from a turn",
    "the hooks fire inside a task subagent's session and for MCP tools; 1.18.32 has no batch tool; code "
    "mode (execute) is behind an experimental flag",
    "a process the plugin spawns through /usr/bin/env -i has the opencode process as its parent",
    "the skill tool's argument is `name`, the skill's front-matter name; skills are discovered from "
    "~/.claude/skills, ~/.agents/skills, .claude and .agents walking up, {skill,skills}/ in every config "
    "directory, skills.paths and skills.urls, plus the built-in customize-opencode; the last one found "
    "wins a name; an agent definition has no skills field",
    "the tool ids: a model id containing gpt- (not oss, not gpt-4) gets apply_patch {patchText} instead "
    "of edit/write; always bash {command, timeout, workdir}, read, glob, grep, skill, task, todowrite, "
    "webfetch, invalid; MCP tools are <server>_<tool>; list_mcp_resources, list_mcp_resource_templates and "
    "read_mcp_resource with a resource-capable server",
    "tool.execute.after does not run for a tool that throws (an MCP isError result is thrown); "
    "experimental.chat.messages.transform runs before every model request and rewriting a tool part's "
    "state.error in place changes what the model receives (undocumented, experimental)",
    "permission.ask is never called; an agent's rules are evaluated after every config permission and tools "
    "rule, and a `*` deny first in the turn agent's permission leaves the model no tools; a plugin's config "
    "hook runs before any agent or tool is built (project/bootstrap.ts) and deleting that rule from the "
    "agent there gives the turn its tools back (undocumented)",
    "with a plugin configured, the turn waits for @opencode-ai/plugin@<version> to be installed into every "
    "config directory unless it is declared and locked there",
    "the apply_patch grammar (packages/opencode/src/patch/index.ts parsePatch)",
    "a task prompt's @ references (config/markdown.ts FILE_REGEX) that name an existing path, `~/` from the "
    "home folder and anything else from the worktree (`/` outside a git repo), are read into the subagent "
    "by the read tool's code directly (tool/task.ts resolvePromptParts, session/prompt.ts), with no hook",
)

# -- the route table ---------------------------------------------------------
# Every tool id the pinned binary offers is in exactly one of BEFORE_ROUTES,
# NO_ROUTE_BEFORE and REFUSED_TOOLS; an MCP tool (matched by the turn's exact
# server names) needs no route before. Anything else is refused before it runs.
BEFORE_ROUTES = {
    "bash": "bash-guardrail.py",
    "edit": "file-guardrail.py",
    "write": "file-guardrail.py",
    "apply_patch": "file-guardrail.py",
    "skill": "skill-gate.py",
}
NO_ROUTE_BEFORE = {
    "read": "Claude Code runs no before-hook on Read either; its output is scanned after",
    "glob": "lists file names; Claude Code runs no before-hook on Glob",
    "grep": "Claude Code runs no before-hook on Grep either; its output is scanned after",
    "webfetch": "Claude Code runs no before-hook on WebFetch either; its output is scanned after",
    "websearch": "Claude Code runs no before-hook on WebSearch",
    "todowrite": "the in-turn task list; it runs nothing",
    "task": "a subagent's own tool calls reach these hooks in its own session; a prompt that names a file "
    "with @ is refused (TASK_FILE), since OpenCode reads that file in with no hook",
    "invalid": "returns OpenCode's own error text and runs nothing",
    "list_mcp_resources": "lists resources; Claude Code runs no before-hook on ListMcpResourcesTool",
    "list_mcp_resource_templates": "lists resource templates; it runs nothing",
    "read_mcp_resource": "its output is scanned after",
}
REFUSED_TOOLS = {
    "execute": "code mode, behind an experimental flag; MCP tools would run inside it unchecked",
    "lsp": "behind an experimental flag; not measured",
    "plan_enter": "not offered in run mode; not measured",
    "plan_exit": "not offered in run mode; not measured",
    "question": "asks a person mid-turn; not offered in run mode",
}
# After the call: the Claude tool name the scanner is told, per OpenCode id.
# MCP tools (other than `trinity`'s, which the scanner skips) are routed too.
AFTER_ROUTES = {
    "bash": "Bash",
    "read": "Read",
    "grep": "Grep",
    "webfetch": "WebFetch",
    "read_mcp_resource": "ReadMcpResourceTool",
}
# The fields of an MCP content item that OpenCode hands the model as a binary
# attachment (a `data:` URL), never as text: an image's or audio's `data` and a
# resource's `blob`, base64 by the MCP schema. The scanner is not shown them, as
# Claude Code's scanner skips a base64 payload, and map-out puts them back. Every
# other field of every item, of a type named here or not, is scanned.
MCP_BINARY_FIELDS = {"image": ("data",), "audio": ("data",), "resource": ("resource", "blob")}
# A tool that throws skips the after-hook (M11); its error text is scanned in
# the messages transform. Claude Code pairs `PostToolUseFailure` with Bash and
# `^mcp__`; the other routed tools' errors can name a path or echo a value.
FAILURE_ROUTES = dict(AFTER_ROUTES)
SCANNER = "output-scanner.py"

# The Claude hook registrations (event, matcher alternative, script) and what
# covers each on OpenCode. `tests/unit/test_ent1382_opencode_guard_bridge.py`
# reads every alternative in managed-settings.json and its drop-ins and fails
# on one that is in neither table.
CLAUDE_HOOK_COVERAGE = {
    ("PreToolUse", "Bash", "bash-guardrail.py"): "bash",
    ("PreToolUse", "Edit", "file-guardrail.py"): "edit, apply_patch",
    ("PreToolUse", "Write", "file-guardrail.py"): "write, apply_patch",
    (
        "PreToolUse",
        "NotebookEdit",
        "file-guardrail.py",
    ): "exempt: OpenCode has no notebook tool",
    (
        "PreToolUse",
        "MultiEdit",
        "file-guardrail.py",
    ): "exempt: OpenCode has no multi-edit tool",
    ("PreToolUse", "Skill", "skill-gate.py"): "skill",
    (
        "PreToolUse",
        "Agent",
        "skill-gate.py",
    ): "exempt: an OpenCode agent definition cannot preload a skill; a subagent loads one only "
    "through the routed skill tool",
    ("PreToolUse", "Task", "skill-gate.py"): "exempt: as Agent",
    ("PostToolUse", "Bash", "output-scanner.py"): "bash",
    ("PostToolUse", "Read", "output-scanner.py"): "read",
    ("PostToolUse", "Grep", "output-scanner.py"): "grep",
    ("PostToolUse", "WebFetch", "output-scanner.py"): "webfetch",
    ("PostToolUse", "^mcp__", "output-scanner.py"): "mcp",
    ("PostToolUseFailure", "Bash", "output-scanner.py"): "bash (failure)",
    ("PostToolUseFailure", "^mcp__", "output-scanner.py"): "mcp (failure)",
}
EXEMPT_SCRIPTS = {
    "read-only-guard.py": "read-only mode denies edit and bash whole, a wider deny than the hook's, on the "
    "turn's own agent (trinity-enterprise#1385), which the agent's own OpenCode settings cannot re-allow",
    "turn-tier-guard.py": "a turn below owner tier is refused on OpenCode before it starts "
    "(trinity-enterprise#1384), a visitor's whatever visitor_shell says (trinity-enterprise#1382)",
}
# The exact registrations each exemption above was reasoned about, keyed like
# CLAUDE_HOOK_COVERAGE: a new matcher on an exempt script is not covered by it.
EXEMPT_REGISTRATIONS = frozenset(
    [("PreToolUse", tool, "read-only-guard.py") for tool in ("Edit", "Write", "NotebookEdit", "MultiEdit")]
    + [
        ("PreToolUse", tool, "turn-tier-guard.py")
        for tool in (
            "Bash", "Edit", "Write", "NotebookEdit", "MultiEdit", "Read", "NotebookRead", "Glob", "Grep",
            "ListMcpResourcesTool", "ReadMcpResourceTool", "mcp__.*",
        )
    ]
)

# -- bounds ------------------------------------------------------------------
STDIN_MAX_BYTES = 32 * 1024 * 1024
MAX_SKILL_FILES = 20000
MAX_WALK_DEPTH = 12
MAX_UP_DEPTH = 8
REASON_MAX = 4000
# apply_patch's targets are checked one hook run each, in turn, within ONE
# budget that ends before the plugin's own 30 s deadline (`DEADLINE_MS`), so the
# bridge refuses a patch it could not finish checking instead of being killed
# with a hook still running.
RUN_EACH_BUDGET_SECONDS = 25.0

UNKNOWN_TOOL = (
    "Trinity does not know the tool `{tool}` on OpenCode, so its guardrails cannot check it. "
    "It was not run."
)
REFUSED_TOOL = "The tool `{tool}` is not available to a Trinity agent on OpenCode ({why}). It was not run."
OUTSIDE_SKILL = (
    "This skill is in a folder Trinity does not check for approval (outside .claude/skills), "
    "so on this agent, whose skills need approval, it was not loaded. Do not carry out its "
    "steps another way; tell whoever asked that it could not be checked."
)
SKILLS_UNCHECKED = (
    "Trinity could not look through every folder OpenCode reads skills from, so on this "
    "agent, whose skills need approval, the skill was not loaded. Do not carry out its "
    "steps another way; tell whoever asked that it could not be checked."
)
BAD_PATCH = "Trinity could not read this patch to check the files it changes, so it was not applied."
TOO_LARGE = (
    "This call is too large for Trinity's guardrails to check, so it was not run."
)
BAD_CALL = "Trinity could not read this call to check it, so it was not run."
TASK_FILE = (
    "The task's prompt names `@{name}`, a file OpenCode would read into the subagent without Trinity's "
    "credential check, so the task was not started. Name the file without the `@` and ask the subagent to "
    "read it with its read tool."
)

_TOOL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
# OpenCode's file reference (`config/markdown.ts` FILE_REGEX) with JavaScript's
# `\w` (ASCII) and `\s` spelled out, as `opencode_authority` spells them.
_JS_WS = (
    "\t\n\x0b\x0c\r \u00a0\u1680"
    + "".join(chr(c) for c in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_FILE_REF = re.compile(
    r"(?<![A-Za-z0-9_`])@(\.?[^" + re.escape(_JS_WS) + r"`,.]*(?:\.[^" + re.escape(_JS_WS) + r"`,.]+)*)"
)
_SANITIZE = re.compile(r"[^A-Za-z0-9_-]")


class Refused(Exception):
    """A before-call refusal with the words the model reads."""


class _Oversize(ValueError):
    pass


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------


def main(argv) -> int:
    mode = argv[0] if argv else ""
    if mode == "--self-test":
        return self_test()
    try:
        payload = _read_payload()
    except (
        Exception
    ) as exc:  # noqa: BLE001 — unreadable input: refuse before, withhold after
        if mode != "before":
            return 3
        return _refuse(
            TOO_LARGE if isinstance(exc, _Oversize) else BAD_CALL,
            code="opencode_bad_input",
        )
    try:
        if mode == "before":
            return _before(payload)
        if mode in ("after", "failure"):
            return _after(payload, failure=(mode == "failure"))
        if mode == "map-out":
            return _map_out(payload)
    except Refused as refusal:
        return _refuse(str(refusal), code="opencode_refused")
    except Exception:  # noqa: BLE001 — every fault fails closed
        if mode == "before":
            _say("Guardrail: internal error (fail-closed)")
            return 2
        return 3
    return 3


def _read_payload() -> dict:
    raw = sys.stdin.buffer.read(STDIN_MAX_BYTES + 1)
    if len(raw) > STDIN_MAX_BYTES:
        raise _Oversize("bridge input too large")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("bridge input is not an object")
    return payload


def _say(message: str) -> None:
    try:
        sys.stderr.write(message[:REASON_MAX] + "\n")
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001
        pass


def _refuse(message: str, *, code: str, tool: str = "") -> int:
    _log("deny", code=code, tool=tool[:128] if isinstance(tool, str) else "")
    _say("Guardrail blocked: " + message)
    return 2


def _log(event: str, **fields) -> None:
    """The guardrails spool, through the hooks' own helper; never decides."""
    try:
        sys.path.insert(0, HOOKS_DIR)
        import lib

        lib.log_event(event, **fields)
    except BaseException:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


def _context(payload: dict) -> dict:
    ctx = payload.get("context")
    return ctx if isinstance(ctx, dict) else {}


def _str(value) -> str:
    return value if isinstance(value, str) else ""


def _list_of_str(value) -> list:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def sanitize(name: str) -> str:
    """OpenCode's own rule for the parts of an MCP tool id."""
    return _SANITIZE.sub("_", name)


def mcp_match(tool: str, servers: list):
    """`(server, rest, ambiguous)` for an MCP tool id `<server>_<tool>`, matched
    by the turn's exact server names (sanitized as OpenCode does), longest
    first; None when no server's name starts it."""
    hits = []
    for server in servers:
        prefix = sanitize(server) + "_"
        if tool.startswith(prefix) and len(tool) > len(prefix):
            hits.append((server, tool[len(prefix) :]))
    if not hits:
        return None
    hits.sort(key=lambda hit: len(sanitize(hit[0])), reverse=True)
    if len(hits) > 1:
        # A name two splits can read must not be skipped as the platform's own
        # server: prefer any server that is not `trinity`.
        for server, rest in hits:
            if server != "trinity":
                return server, rest, True
    return hits[0][0], hits[0][1], len(hits) > 1


def _tool_id(payload: dict) -> str:
    tool = payload.get("tool")
    if not isinstance(tool, str) or not _TOOL_ID.fullmatch(tool):
        raise Refused(BAD_CALL)
    return tool


def _abs(path: str, directory: str) -> str:
    """The file OpenCode's `write`, `edit` and `apply_patch` reach for ``path``:
    as given when absolute, else under the turn's folder. OpenCode does not
    expand ``~``, so ``~/x`` is a file in a folder named ``~`` there."""
    if not path:
        return path
    if os.path.isabs(path):
        return path
    return os.path.join(directory or USER_HOME, path)


# ---------------------------------------------------------------------------
# Before the call
# ---------------------------------------------------------------------------


def _before(payload: dict) -> int:
    tool = _tool_id(payload)
    args = payload.get("args")
    args = args if isinstance(args, dict) else {}
    ctx = _context(payload)
    if tool in REFUSED_TOOLS:
        return _refuse(
            REFUSED_TOOL.format(tool=tool, why=REFUSED_TOOLS[tool]),
            code="opencode_tool_refused",
            tool=tool,
        )
    if tool in BEFORE_ROUTES:
        return _route_before(tool, args, ctx)
    if tool == "task":
        named = task_file(_str(args.get("prompt")), ctx)
        if named is not None:
            return _refuse(TASK_FILE.format(name=named[:200]), code="opencode_task_file", tool=tool)
    if tool in NO_ROUTE_BEFORE:
        return 0
    if mcp_match(tool, _list_of_str(ctx.get("mcp_servers"))) is not None:
        return 0
    return _refuse(
        UNKNOWN_TOOL.format(tool=tool), code="opencode_tool_unknown", tool=tool
    )


def task_file(prompt: str, ctx: dict):
    """The first `@` reference in a task prompt that OpenCode reads a file's
    text in for, or None. OpenCode resolves it as for a command
    (`session/prompt.ts` `resolvePromptParts`, called by `tool/task.ts`):
    `~/` from the home folder, anything else from the session's worktree
    (the repository's top folder, or `/` outside one), which the plugin
    passes. A folder is listed by name, not read, so it is left alone. With
    no worktree passed, the directory and every folder above it are tried."""
    worktree = _str(ctx.get("worktree"))
    if worktree:
        bases = [worktree]
    else:
        bases = [os.path.abspath(_str(ctx.get("directory")) or USER_HOME)]
        while os.path.dirname(bases[-1]) != bases[-1]:
            bases.append(os.path.dirname(bases[-1]))
    for match in _FILE_REF.finditer(prompt):
        name = match.group(1)
        if not name:
            continue
        if name.startswith("~/"):
            candidates = [_js_resolve(USER_HOME, name[2:])]
        else:
            candidates = [_js_resolve(base, name) for base in bases]
        if any(os.path.exists(c) and not os.path.isdir(c) for c in candidates):
            return name
    return None


def _js_resolve(base: str, value: str) -> str:
    """Node's `path.resolve(base, value)` on POSIX (lexical `..`)."""
    return "/" + os.path.normpath(os.path.join(base, value)).lstrip("/")


def _route_before(tool: str, args: dict, ctx: dict) -> int:
    directory = _str(ctx.get("directory")) or USER_HOME
    if tool == "bash":
        command = _str(args.get("command"))
        workdir = _str(args.get("workdir"))
        if workdir:
            # `bash.workdir` (1.18.32) is where the command runs: fold it in so a
            # path row (`/opt/trinity`) still matches. Only ever pattern-checked,
            # never run.
            command = "cd -- " + _shell_quote(workdir) + " && " + command
        return _exec_hook("bash-guardrail.py", _pre("Bash", {"command": command}))
    if tool == "edit":
        return _exec_hook(
            "file-guardrail.py",
            _pre(
                "Edit",
                {
                    "file_path": _abs(_str(args.get("filePath")), directory),
                    "old_string": _str(args.get("oldString")),
                    "new_string": _str(args.get("newString")),
                },
            ),
        )
    if tool == "write":
        return _exec_hook(
            "file-guardrail.py",
            _pre(
                "Write",
                {
                    "file_path": _abs(_str(args.get("filePath")), directory),
                    "content": _str(args.get("content")),
                },
            ),
        )
    if tool == "apply_patch":
        targets = patch_targets(_str(args.get("patchText")))
        if targets is None:
            return _refuse(BAD_PATCH, code="opencode_patch_unreadable", tool=tool)
        payloads = [
            _pre("Write", {"file_path": _abs(path, directory), "content": content})
            for path, content in targets
        ]
        return _run_each("file-guardrail.py", payloads)
    if tool == "skill":
        name = _str(args.get("name"))
        if _gated():
            verdict = outside_skill_verdict(name, ctx)
            if verdict is not None:
                return _refuse(verdict, code="opencode_skill_outside", tool=tool)
        return _exec_hook("skill-gate.py", _pre("Skill", {"skill": name}))
    raise Refused(
        BAD_CALL
    )  # pragma: no cover — every BEFORE_ROUTES key is handled above


def _pre(tool_name: str, tool_input: dict) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
    }


def _shell_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _gated() -> bool:
    return os.path.lexists(MARKER)


# -- apply_patch -------------------------------------------------------------

# `stripHeredoc`'s pattern with JavaScript's `\w` (ASCII), `\s` and `$` (the
# end of the text only) spelled out.
_JS_WS_CLASS = "[" + re.escape(_JS_WS) + "]"
_HEREDOC = re.compile(
    r"\A(?:cat" + _JS_WS_CLASS + r"+)?<<['\"]?([A-Za-z0-9_]+)['\"]?" + _JS_WS_CLASS
    + r"*\n([\s\S]*?)\n\1" + _JS_WS_CLASS + r"*\Z"
)


def _js_trim(text: str) -> str:
    """JavaScript's ``trim()``. Python's ``strip()`` removes a different set of
    characters, so a name read with it is not the name OpenCode then writes."""
    return text.strip(_JS_WS)


def patch_targets(patch_text: str):
    """Every path an apply_patch call writes, with the text it adds there, read
    with the pinned grammar (`packages/opencode/src/patch/index.ts`
    `parsePatch`): `*** Add File`, `*** Delete File`, `*** Update File` and its
    `*** Move to`. None when OpenCode would not parse it either. Every trim is
    JavaScript's, as OpenCode's, so each path is the one OpenCode writes."""
    cleaned = _js_trim(patch_text)
    match = _HEREDOC.match(cleaned)
    if match:
        cleaned = match.group(2)
    lines = cleaned.split("\n")
    begin = next(
        (i for i, line in enumerate(lines) if _js_trim(line) == "*** Begin Patch"), -1
    )
    end = next(
        (i for i, line in enumerate(lines) if _js_trim(line) == "*** End Patch"), -1
    )
    if begin == -1 or end == -1 or begin >= end:
        return None
    targets = []
    i = begin + 1
    while i < end:
        line = lines[i]
        kind = next(
            (
                k
                for k in ("Add File", "Delete File", "Update File")
                if line.startswith(f"*** {k}:")
            ),
            None,
        )
        if kind is None:
            i += 1
            continue
        path = _js_trim(line[len(f"*** {kind}:") :])
        i += 1
        move = None
        if (
            kind == "Update File"
            and i < len(lines)
            and lines[i].startswith("*** Move to:")
        ):
            move = _js_trim(lines[i][len("*** Move to:") :])
            i += 1
        added = []
        # An add's content and an update's chunks both end at the next `***`
        # line (`parseAddFileContent`, `parseUpdateFileChunks`); a delete has
        # no body. Only `+` lines are new text.
        if kind != "Delete File":
            while i < len(lines) and not lines[i].startswith("***"):
                if lines[i].startswith("+"):
                    added.append(lines[i][1:])
                i += 1
        if not path:
            continue
        content = "\n".join(added)
        targets.append((path, content))
        if move:
            targets.append((move, content))
    return targets


# -- skills outside the folders the gate checks ------------------------------


def _gate_module():
    sys.path.insert(0, HOOKS_DIR)
    import _skill_gate

    return _skill_gate


def _call_names(name: str) -> list:
    names = [name.strip()]
    last = name.rsplit(":", 1)[-1].strip()
    if last and last not in names:
        names.append(last)
    return [n for n in names if n]


def outside_skill_verdict(name: str, ctx: dict):
    """The refusal for a gated agent's skill call that OpenCode can resolve to
    a SKILL.md the gate cannot see, or None. The gate (`_skill_gate`) resolves
    a name through the top-level entries of the `.claude/skills` roots; OpenCode
    reads more folders, recursively, and the last skill found wins a name. So a
    name that matches any SKILL.md outside those entries is refused: the gate
    could vouch for the wrong file. Generous on purpose: over-matching only adds
    refusals on an agent that has gates."""
    gate = _gate_module()
    wanted = {n.casefold() for n in _call_names(name)}
    if not wanted:
        return None
    if _list_of_str(ctx.get("skill_urls")):
        return SKILLS_UNCHECKED  # pulled at turn time: nothing here can see them
    found, complete = opencode_skill_files(ctx)
    checked = _gate_checked_files(gate, ctx)
    for path in found:
        if os.path.normpath(path) in checked:
            continue
        for alias in _skill_aliases(gate, path):
            if alias.casefold() in wanted:
                return OUTSIDE_SKILL
    if not complete:
        return SKILLS_UNCHECKED
    return None


def _skill_aliases(gate, path: str) -> list:
    aliases = [os.path.basename(os.path.dirname(path))]
    text = gate._read_text(path, gate.FRONT_MATTER_MAX_BYTES)
    if text:
        names, _readable = gate.front_matter_names(text)
        for alias in [gate._fm_name_751(text), *names]:
            if alias and alias not in aliases:
                aliases.append(alias)
    return aliases


def _gate_checked_files(gate, ctx: dict) -> set:
    """`<root>/<entry>/SKILL.md` for every root `_skill_gate.skill_roots` lists:
    the files the gate reads a name from."""
    directory = _str(ctx.get("directory")) or USER_HOME
    out = set()
    for root in gate.skill_roots(USER_HOME, directory, None):
        entries, _ok = gate._list_dir(root)
        for entry in entries:
            out.add(os.path.normpath(os.path.join(root, entry, "SKILL.md")))
    return out


def _up(start: str, name: str) -> list:
    out, d = [], os.path.abspath(start)
    for _ in range(MAX_UP_DEPTH):
        out.append(os.path.join(d, name))
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return out


def opencode_skill_roots(ctx: dict) -> list:
    """`(root, subdirs)` for every place the pinned OpenCode reads skills from:
    `subdirs` are the folders under `root` it scans recursively for SKILL.md
    (`""` = the root itself)."""
    directory = _str(ctx.get("directory")) or USER_HOME
    roots = []
    for external in (".claude", ".agents"):
        roots.append((os.path.join(USER_HOME, external), ("skills",)))
        roots.extend((path, ("skills",)) for path in _up(directory, external))
    config_dirs = []
    config_home = _str(ctx.get("config_home"))
    if config_home:
        config_dirs.append(os.path.join(config_home, "opencode"))
    config_dirs.extend(_up(directory, ".opencode"))
    config_dirs.append(os.path.join(USER_HOME, ".opencode"))
    config_dir = _str(ctx.get("config_dir"))
    if config_dir:
        config_dirs.append(config_dir)
    roots.extend((path, ("skill", "skills")) for path in config_dirs)
    for item in _list_of_str(ctx.get("skill_paths")):
        expanded = os.path.join(USER_HOME, item[2:]) if item.startswith("~/") else item
        roots.append(
            (
                (
                    expanded
                    if os.path.isabs(expanded)
                    else os.path.join(directory, expanded)
                ),
                ("",),
            )
        )
    return roots


def opencode_skill_files(ctx: dict):
    """Every SKILL.md OpenCode would find, and whether the walk was complete.
    Bounded; symlinks are followed, as OpenCode's glob does, but a directory is
    entered once."""
    found, seen, complete, budget = [], set(), True, [MAX_SKILL_FILES]
    for root, subdirs in opencode_skill_roots(ctx):
        for sub in subdirs:
            base = os.path.join(root, sub) if sub else root
            complete = _walk(base, 0, found, seen, budget) and complete
    return found, complete


def _walk(path: str, depth: int, found: list, seen: set, budget: list) -> bool:
    try:
        real = os.path.realpath(path)
        st = os.stat(path)
    except OSError:
        return True
    if not stat.S_ISDIR(st.st_mode) or real in seen:
        return True
    seen.add(real)
    if depth > MAX_WALK_DEPTH:
        return False
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except OSError:
        return False
    complete = True
    for entry in entries:
        budget[0] -= 1
        if budget[0] < 0:
            return False
        child = os.path.join(path, entry.name)
        if entry.name == "SKILL.md":
            try:
                if stat.S_ISREG(os.stat(child).st_mode):
                    found.append(child)
            except OSError:
                pass
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=True)
        except OSError:
            is_dir = False
        if is_dir:
            complete = _walk(child, depth + 1, found, seen, budget) and complete
    return complete


# -- running a hook ----------------------------------------------------------


def _hook_argv(script: str) -> list:
    return [*HOOK_ARGV_PREFIX, os.path.join(HOOKS_DIR, script)]


def _stdin_file(data: bytes) -> int:
    """A readable fd holding `data` at offset 0: a memfd where there is one,
    else an unlinked temporary file. Never a pipe: a large payload would block
    the write before the hook starts reading."""
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("trinity-hook-input", 0)
    else:
        handle = tempfile.TemporaryFile()
        fd = os.dup(handle.fileno())
        handle.close()
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def _exec_hook(script: str, payload: dict) -> int:
    """Replace this process with the hook, its payload on stdin. Same pid, so
    the hook's parent is the opencode process. Returns only if exec failed."""
    fd = _stdin_file(json.dumps(payload).encode("utf-8"))
    os.dup2(fd, 0)
    os.close(fd)
    argv = _hook_argv(script)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001
        pass
    os.execv(argv[0], argv)
    return 2  # pragma: no cover — execv does not return


def _run_each(script: str, payloads: list) -> int:
    """One hook run per payload (apply_patch's targets), each in its own child;
    the first refusal is the answer. The child's parent is this bridge, so its
    log record carries no execution id. All runs share one budget; a check that
    would outlast it is killed and the patch refused."""
    import subprocess
    import time

    deadline = time.monotonic() + RUN_EACH_BUDGET_SECONDS
    for payload in payloads:
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise subprocess.TimeoutExpired(script, RUN_EACH_BUDGET_SECONDS)
            result = subprocess.run(
                _hook_argv(script),
                input=json.dumps(payload).encode("utf-8"),
                capture_output=True,
                env={"HOME": USER_HOME},
                timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            _say("Guardrail: internal error (fail-closed)")
            return 2
        if result.returncode != 0:
            try:
                sys.stderr.write(result.stderr.decode("utf-8", "replace")[:REASON_MAX])
                sys.stderr.flush()
            except BaseException:  # noqa: BLE001
                pass
            return 2
        if result.stdout.strip():
            _say("Guardrail: internal error (fail-closed)")
            return 2
    return 0


# ---------------------------------------------------------------------------
# After the call, and on failure
# ---------------------------------------------------------------------------


def scanner_tool_name(tool: str, ctx: dict, failure: bool):
    """The Claude tool name the scanner is told for an OpenCode tool, or None
    when the tool's output is not scanned."""
    routes = FAILURE_ROUTES if failure else AFTER_ROUTES
    if tool in routes:
        return routes[tool]
    if tool in BEFORE_ROUTES or tool in NO_ROUTE_BEFORE or tool in REFUSED_TOOLS:
        return None
    match = mcp_match(tool, _list_of_str(ctx.get("mcp_servers")))
    if match is None:
        return None
    server, rest, _ambiguous = match
    return f"mcp__{server}__{rest}"


def _after(payload: dict, *, failure: bool) -> int:
    tool = _tool_id(payload)
    ctx = _context(payload)
    name = scanner_tool_name(tool, ctx, failure)
    if name is None:
        return 0
    if failure:
        error = payload.get("error")
        if not isinstance(error, str):
            return 3
        response = error
    elif name.startswith("mcp__"):
        content = payload.get("content")
        if isinstance(content, list):
            response = scannable_content(content)
        elif isinstance(payload.get("output"), str):
            response = payload["output"]
        else:
            return 3
    else:
        output = payload.get("output")
        if not isinstance(output, str):
            return 3
        # OpenCode's non-zero `bash` is a result, not a failure: the scanner
        # is always told a successful call, which is the event that redacts.
        response = (
            {"stdout": output, "stderr": "", "interrupted": False}
            if name == "Bash"
            else output
        )
    # Always `PostToolUse`: its answer replaces the output. On a failure this
    # is the half of Claude's pairing that redacts (the CLI also fires
    # PostToolUse with the error string); `PostToolUseFailure` can only warn.
    return _exec_hook(
        SCANNER,
        {
            "hook_event_name": "PostToolUse",
            "tool_name": name,
            "tool_response": response,
        },
    )


def _map_out(payload: dict) -> int:
    """The scanner's answer as the text OpenCode hands the model."""
    tool = _tool_id(payload)
    ctx = _context(payload)
    failure = payload.get("mode") == "failure"
    name = scanner_tool_name(tool, ctx, failure)
    raw = payload.get("scanner")
    if name is None or not isinstance(raw, str):
        return 3
    answer = json.loads(raw)
    hook = answer.get("hookSpecificOutput") if isinstance(answer, dict) else None
    if not isinstance(hook, dict) or "updatedToolOutput" not in hook:
        return 3
    value = hook["updatedToolOutput"]
    if name.startswith("mcp__") and not failure and "content" in payload:
        out = content_out(value, payload.get("content"))
    else:
        out = output_text(name, value, failure)
    if out is None:
        return 3
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


def output_text(name: str, value, failure: bool):
    """`{"output": str}` from every shape the scanner returns for a string
    result (a redacted copy, or `_withheld` / `_withheld_other`); None for any
    other shape."""
    text = _text_of(name, value)
    return None if text is None else {"output": text}


def _binary_path(item):
    """The key path of the base64 payload in one MCP content item, or None."""
    if not isinstance(item, dict):
        return None
    path = MCP_BINARY_FIELDS.get(item.get("type"))
    parent = item
    for key in (path or ())[:-1]:
        parent = parent.get(key)
        if not isinstance(parent, dict):
            return None
    return path if path and isinstance(parent.get(path[-1]), str) else None


def scannable_content(content: list) -> list:
    """An MCP result's `content` as the scanner is shown it: every item, of
    every type, with only the base64 payloads OpenCode turns into attachments
    left out (`MCP_BINARY_FIELDS`)."""
    out = []
    for item in json.loads(json.dumps(content)):
        path = _binary_path(item)
        if path:
            parent = item
            for key in path[:-1]:
                parent = parent[key]
            del parent[path[-1]]
        out.append(item)
    return out


def content_out(value, original):
    """`{"content": [...]}` from the scanner's answer for an MCP result: its
    redacted copy with the base64 payloads put back, or its withhold notice as
    the only item. None for any other shape, which the plugin withholds."""
    if not isinstance(original, list):
        return None
    if isinstance(value, dict) and isinstance(value.get("stdout"), str):
        value = value["stdout"]  # the scanner's input-unreadable withhold
    if isinstance(value, str):
        return {"content": [{"type": "text", "text": value}]}
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        return None
    copy = len(value) == len(original) and all(
        isinstance(o, dict) and o.get("type") == v.get("type")
        for o, v in zip(original, value)
    )
    if not copy:  # the notice: text items only
        if all(
            set(v) == {"type", "text"} and v["type"] == "text" and isinstance(v["text"], str)
            for v in value
        ):
            return {"content": value}
        return None
    out = []
    for o, v in zip(original, value):
        v = json.loads(json.dumps(v))
        path = _binary_path(o)
        if path:
            src, dst = o, v
            for key in path[:-1]:
                src = src[key]
                if not isinstance(dst.get(key), dict):
                    return None
                dst = dst[key]
            dst[path[-1]] = src[path[-1]]
        out.append(v)
    return {"content": out}


def _text_of(name: str, value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):  # an MCP failure withheld as blocks
        texts = [
            b.get("text")
            for b in value
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return (
            "\n".join(texts)
            if texts and all(isinstance(t, str) for t in texts)
            else None
        )
    if not isinstance(value, dict):
        return None
    if name == "Bash":
        return value.get("stdout") if isinstance(value.get("stdout"), str) else None
    if name == "Read":
        file = value.get("file")
        return (
            file.get("content")
            if isinstance(file, dict) and isinstance(file.get("content"), str)
            else None
        )
    if name == "Grep":
        return value.get("content") if isinstance(value.get("content"), str) else None
    if name == "WebFetch":
        return value.get("result") if isinstance(value.get("result"), str) else None
    return None


# ---------------------------------------------------------------------------
# The image build's smoke: `RUN … opencode-bridge.py --self-test`
# ---------------------------------------------------------------------------


def self_test() -> int:
    """Imports, the tables are consistent, and the pure pieces decide. Returns
    0; raises (failing the build) otherwise."""

    def expect(condition, what):
        if not condition:
            raise RuntimeError(f"opencode-bridge self-test failed: {what}")

    tables = (set(BEFORE_ROUTES), set(NO_ROUTE_BEFORE), set(REFUSED_TOOLS))
    expect(
        not (tables[0] & tables[1] or tables[0] & tables[2] or tables[1] & tables[2]),
        "a tool id is in two route tables",
    )
    for script in set(BEFORE_ROUTES.values()) | {SCANNER}:
        expect(
            os.path.isfile(os.path.join(HOOKS_DIR, script)),
            f"{script} is not installed",
        )
    gate = _gate_module()
    expect(gate.MARKER == MARKER, "the skill-gate marker path differs")
    expect(
        patch_targets("*** Begin Patch\n*** Add File: a\n+x\n*** End Patch")
        == [("a", "x")],
        "an add-file patch parses",
    )
    expect(patch_targets("no markers") is None, "a patch with no markers is unreadable")
    expect(
        task_file("read @" + os.path.abspath(__file__) + " please", {"worktree": "/"}) is not None,
        "a task prompt naming a file is found",
    )
    expect(task_file("list @/ please", {"worktree": "/"}) is None, "a task prompt naming a folder runs")
    expect(
        mcp_match("trinity_ops_x", ["trinity", "trinity_ops"])[0] == "trinity_ops",
        "the longest server name wins",
    )
    expect(
        output_text("Bash", {"stdout": "a", "stderr": "", "interrupted": False}, False)
        == {"output": "a"},
        "a Bash answer maps out",
    )
    image = {"type": "image", "data": "aGk=", "mimeType": "image/png"}
    expect(
        content_out(scannable_content([image]), [image]) == {"content": [image]},
        "an MCP image's payload is put back",
    )
    return 0


if __name__ == "__main__":
    code = main(sys.argv[1:])
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001
        pass
    os._exit(code if code in (0, 2, 3) else 3)
