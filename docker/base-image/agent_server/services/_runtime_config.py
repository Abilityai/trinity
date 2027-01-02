"""Runtime guardrails configuration for Claude Code execution.

GUARD-003: CLI budget & scope controls. Guardrails runtime config is written
by startup.sh via /opt/trinity/hooks/write-runtime-config.py and is root-owned
0444 so the agent cannot rewrite it. We read it on every Claude Code
invocation so backend-initiated config updates (via container recreation)
take effect without restarting the agent-server process.

Extracted from `claude_code.py` per #122 (issue split). Kept as a separate
module so both `claude_code.py` (chat path) and `headless_executor.py` (task
path) can import it without a circular dependency.
"""
from __future__ import annotations

import json
import os
import re

_GUARDRAILS_RUNTIME_PATH = "/opt/trinity/guardrails-runtime.json"
_GUARDRAILS_BASELINE_PATH = "/opt/trinity/guardrails-baseline.json"
# Fallbacks for when no guardrails config loads; must equal the baseline JSON
# (pinned by tests/unit/test_ent471_turn_default_parity.py).
_DEFAULT_MAX_TURNS_CHAT = 200
_DEFAULT_MAX_TURNS_TASK = 200
_DEFAULT_EXECUTION_TIMEOUT_SEC = 1800  # GUARD-003 (#313): 30 min wall clock for chat

# trinity-enterprise#1492: skill and command shell lines off on every Claude
# turn. The root-owned drop-in `managed-settings.d/55-skill-shell.json` is the
# main layer. Claude Code skips every managed file while it holds a
# server-managed settings payload (trinity-enterprise#1176), so each spawn also
# passes the key as command-line settings, which rank above the agent-writable
# user, project and local settings files. Both were checked on 2.1.322 and 2.1.355 with no
# network (tests/unit/test_ent1492_skill_shell_off.py).
SKILL_SHELL_OFF_ARGS = ("--settings", json.dumps({"disableSkillShellExecution": True}))

# abilityai/trinity-enterprise#1916: Claude Code opens a file the prompt mentions
# with no tool call, so no hook sees it. This is the CLI's own switch for that.
# It goes in the `env` of the same command-line settings, not in the process
# environment: an `env` entry in the agent-writable settings files overrides the
# process environment, and command-line settings override those files. The image
# build checks it on the pinned CLI (hooks/file-mentions-smoke.py).
FILE_MENTIONS_OFF_ENV = {"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1"}


def turn_settings_args(file_mentions: bool = False, deny_rules=()) -> tuple:
    """The one `--settings` argument of a Claude turn: skill shell lines off, file
    mentions off unless this turn may use them (a strict True), and the
    permission rules that close the files the owner keeps for themselves
    (trinity-enterprise#1636). Here and not in `--disallowedTools`, whose value
    is split at spaces and commas."""
    if file_mentions is True and not deny_rules:
        return SKILL_SHELL_OFF_ARGS
    flag, value = SKILL_SHELL_OFF_ARGS
    settings = json.loads(value)
    if file_mentions is not True:
        settings["env"] = FILE_MENTIONS_OFF_ENV
    if deny_rules:
        settings["permissions"] = {"deny": list(deny_rules)}
    return flag, json.dumps(settings)

# #5356: a turn runs on the credential the platform picked for it, so a
# conversation can continue on another subscription, or on the platform's API key,
# than the one it started on. Claude Code is starting to stop such a resume in
# `-p` (since 2.1.341 between accounts, since 2.1.348 from a subscription to an API
# key). This flag is the opt-out its changelog names for both; the environment
# variable is named for the first only. 2.1.322 does not know the flag.
ALLOW_ACCOUNT_SWITCH = "--allow-account-switch"


def resume_args(session_id: str) -> tuple:
    """The arguments that continue Claude Code session ``session_id``."""
    return ("--resume", session_id, ALLOW_ACCOUNT_SWITCH)


# trinity-enterprise#1512: what a task stopped by the agent's own turn limit
# tells a person, in plain words, with the one step that helps. Said by every
# runtime that enforces the limit (Claude Code, OpenCode). No number in it: the
# backend substring-matches a failure for "401"/"403" (failure_classifier).
TURN_LIMIT_REMEDY = (
    "The task used every turn it is allowed and stopped before it finished. To let it "
    "finish, raise \"Max turns (task)\" in the agent's Settings › Guardrails, or split "
    "the work into smaller tasks."
)


def _load_guardrails() -> dict:
    """Load guardrails config, falling back to baseline, then {}."""
    for path in (_GUARDRAILS_RUNTIME_PATH, _GUARDRAILS_BASELINE_PATH):
        try:
            with open(path) as f:
                return json.load(f)
        except (IOError, json.JSONDecodeError):
            continue
    return {}


# ---------------------------------------------------------------------------
# Platform tool denials (#2454)
# ---------------------------------------------------------------------------

# Tools a Trinity turn cannot rely on, denied at every Claude spawn.
#
# A Trinity execution is a one-shot `claude --print`. `ScheduleWakeup` asks the
# harness to re-invoke the agent later and returns SUCCESS. Up to Claude Code
# 2.1.291 the process exited at end of turn and the wakeup was lost, so the
# model truthfully narrated a loop that would never tick (#2454); what 2.1.355
# does instead is in the audit below. The built-in `loop` skill paces itself
# with exactly that tool, so denying the mechanism is what makes the wrong path
# fail VISIBLY instead of silently. The positive half — route repetition to
# `run_agent_loop` / `set_reminder` — is injected as platform guidance by
# `services/platform_prompt_service.py`; this list is the backstop for when
# the model reaches for the harness affordance anyway.
#
# Denied by TOOL NAME only. A `Skill(loop)` rule was considered and rejected:
# the specifier grammar for the Skill tool is not a contract we can pin, the
# base image tracks the latest CLI, and an unparseable rule risks the whole
# `--disallowedTools` argument on every turn — a fleet outage traded for a
# second layer over the mechanism this list already removes.
# ---------------------------------------------------------------------------
# #2468: the audit — ScheduleWakeup was one member of a family.
# ---------------------------------------------------------------------------
#
# Every entry below was decided from the CLI's OWN tool description. First run
# on claude 2.1.220 (closed reference PR #2472), then 2.1.235, now 2.1.355
# (AUDIT_CLI_VERSION below is data, not prose, because each re-measure changed a
# membership or a rationale).
#
# How 2.1.355 was measured: an agent container built with this pin, no network,
# a local stand-in for the vendor API and made-up credential values. No
# signed-in account was used. The CLI prints the init tool list before the model
# answers, and the descriptions were read from the request it sends
# (`ENABLE_TOOL_SEARCH=false` puts every one in it), so neither depends on a
# model's reply. Control: 2.1.235 on the same rig, with the image's
# vendor-traffic opt-out removed and four vendor feature flags on, gives exactly
# the 30 names recorded then. The opt-out (managed-settings.d/70-vendor-telemetry.json)
# came later: no feature flag is fetched under it, and flags an older image left
# on disk do not change the list. An organisation's own policy is still fetched
# and can still take tools away.
#
# What the init list depends on, 2.1.355:
#   * model: TaskCreate/TaskGet/TaskList/TaskUpdate only up to Opus 4.7,
#     Sonnet 4.6 and Haiku 4.5;
#   * sign-in: RemoteTrigger only on a subscription; WebFetch is missing on a
#     subscription whose organisation policy cannot be read;
#   * MCP: a server that exposes resources adds the three resource readers.
#
# The test is a single question: does this tool promise a future event, a
# peer session, or work that outlives the turn? Through 2.1.235 every such
# promise was false here, because the process exited when the model stopped
# writing — and a tool result asserting a false fact is worse than a missing
# tool, because the model plans around it and reports success (#2467 is the
# measured incident shape).
#
# That is no longer true of all of them. `claude --print` now stays open for a
# Monitor (since 2.1.257), and for a background command or a scheduled wakeup
# (since 2.1.292), and gives the model another turn. Measured on 2.1.355: a
# 25-second background command finished and was answered, a wakeup fired 87
# seconds later in the same process, a Monitor delivered its events; a
# CronCreate job was lost, the process exited at once.
#
# A task holds its run open for everything the CLI lists as running (#5547):
# subagents, workflows, background commands and Monitors, which the CLI lists as
# commands. The task's own timeout is the limit. A pending wakeup is not in that
# list, so a run silent for `_IDLE_FINALIZE_DEFAULT_S` after its result is ended
# with the wakeup still to come. So three denied tools do work now, and the
# question for them is no longer "is the promise false" but "should a Trinity
# turn use this". They stay denied, each for the reason below. An older CLI, which
# can still be built with this list, also still loses a wakeup and a Monitor.
#
#   ScheduleWakeup  "when harness-tracked work finishes, you are re-invoked
#                 automatically". A wakeup may be an hour out; one further off
#                 than the idle limit never fires, and a nearer one keeps the
#                 execution open while nothing runs. `run_agent_loop` and
#                 `set_reminder` do the same with a ledger row per run, and
#                 free the slot in between.
#   Workflow      "Workflows run in the background — this tool returns
#                 immediately with a task ID, and a <task-notification>
#                 arrives when the workflow completes."  True here on 2.1.355:
#                 the run waited for the workflow and was given a turn with its
#                 result. Denied for its scale: "Workflows can spawn dozens of
#                 agents" (the vendor allows 16 at a time and 1,000 per run),
#                 nobody is asked first under `--print`, and to Trinity all of
#                 it is one execution in one slot. `fan_out` gives every worker
#                 its own execution and its own slot.
#   Monitor       "you keep working and notifications arrive in the chat."
#                 "Every monitor expires after `timeout_ms`" — at most 10
#                 minutes, and true here on 2.1.355. (2.1.235's persistent mode
#                 is gone.) Denied because every line it reports is another
#                 model turn, and because waiting for one event, which is what
#                 a one-shot run needs, is a command that exits on the
#                 condition. Tension, stated rather than hidden: Bash's own
#                 un-editable text routes polling HERE ("use Monitor with an until-loop"),
#                 so this deny leaves a dangling reference — the prompt
#                 counterweight names the working idiom instead (a plain
#                 foreground until-loop under `timeout`).
#   TaskOutput    Removed from Claude Code in 2.1.277. On 2.1.235: "DEPRECATED:
#                 Background tasks return their output file path in the tool
#                 result, and you receive a <task-notification> with the same
#                 path when the task completes."  The entry stays: it costs
#                 nothing (no warning for an unknown name), and
#                 CLAUDE_CODE_VERSION is a build arg, so an older CLI can
#                 still be built with this list.
#   CronCreate    "Schedule a prompt to be enqueued at a future time."  Its
#   CronList       own text says where that store lives: "the job lives only
#   CronDelete     in this Claude session — nothing is written to disk, and the
#                 job is gone when Claude exits."  `durable: true` saves it to
#                 `.claude/scheduled_tasks.json` for a later session; this
#                 process does not wait for a job either way. CronList and
#                 CronDelete manage that store. Trinity's own schedules and
#                 `set_reminder` are the primitives that actually fire.
#   SendMessage   "Send a message to another agent."  Denied on DIFFERENT
#   ListAgents    grounds than PR #2472 recorded: 2.1.220's description was
#                 teammate-only ("a Trinity container holds one turn and no
#                 teammates"), but 2.1.235 added a genuinely WORKING in-turn
#                 facet — continuing a spawned subagent (`local_agent` tasks
#                 are waited by `claude --print`; see
#                 _count_waited_bg_tasks in headless_executor.py). The
#                 grounds now: ListAgents advertises, verbatim,
#                 "other local Claude sessions on this machine" — in a
#                 Trinity container those are OTHER CONCURRENT EXECUTIONS of
#                 this agent sharing one HOME (up to max_parallel_tasks,
#                 possibly different callers' turns): an unaudited
#                 cross-execution channel outside Trinity's permissioned
#                 agent-to-agent path (`mcp__trinity__chat_with_agent`).
#                 Denying is the conservative direction; the recorded COST is
#                 the subagent-continuation facet, covered by running
#                 subagents in the foreground. One decision, both tools —
#                 "Lists agents you can SendMessage to" is the discovery
#                 half of the denied verb.
#   PushNotification  "This tool sends a desktop notification in the user's
#                 terminal."  (2.1.235. Not offered now: it is behind a vendor
#                 feature flag the image does not fetch; the entry stays in case
#                 the default changes.) There is no terminal and nobody attached.
#                 Trinity has `send_notification` and the operator queue,
#                 which reach a real person.
#   RemoteTrigger "Call the claude.ai remote-trigger API ... the OAuth token
#                 is added automatically."  Offered on a subscription sign-in
#                 only. It creates work on an external control plane that outlives this turn and is invisible to
#                 Trinity's observability, billing and operator surfaces.
PLATFORM_DENIED_TOOLS = (
    "ScheduleWakeup",
    "Workflow",
    "Monitor",
    "TaskOutput",
    "CronCreate",
    "CronList",
    "CronDelete",
    "SendMessage",
    "ListAgents",
    "PushNotification",
    "RemoteTrigger",
)

# Tools examined by the same audit and deliberately KEPT — data, not only
# prose, so the committed re-audit probe (scripts/dev/audit_headless_tools.py)
# can diff a live agent's init tool list against DENIED ∪ KEPT at the next CLI
# bump. The audited set drifts (2.1.220 → 2.1.235 surfaced ListAgents and
# NotebookEdit; by 2.1.355 three names had gone), and `--disallowedTools`
# filters by NAME with an unknown name a SILENT no-op — a CLI rename re-offers a tool with no
# signal, and no PR workflow builds the base image, so CI cannot see it. The
# two name-independent nets are the prompt counterweight
# (platform_prompt_service: "Nothing survives the end of your turn") and
# #2467's turn_integrity flagging. Reasons per kept tool:
#
#   Task — the subagent launcher (model-visible as `Agent` while the init
#       array says `Task`; the two diverge). Denying it would remove
#       subagents entirely, and its background default is SAFE here:
#       `local_agent` is a waited type, so "you will be automatically
#       notified when it completes" is TRUE for subagents in this runtime. Run
#       on 2.1.355 for an ordinary subagent and for its new `fork` type.
#   TaskCreate/TaskGet/TaskList/TaskUpdate — the in-turn TASK LIST, not the
#       background registry ("create a structured task list for your current
#       coding session"; the name collides, the description does not). Offered
#       on older models only, see above.
#   TaskStop — "Stops a running background task by its ID". Acts only within
#       the turn, and denying it would remove the one way to stop a runaway
#       background command the model itself started.
#   Bash — cannot be denied. Two of its sentences are why the prompt
#       counterweight exists: "you will be notified when it completes" (on
#       newer models "it keeps running across turns and re-invokes you when it
#       exits"), true on 2.1.355 within the command's own limit and the
#       task's timeout, which the prompt states; and "To poll until a
#       condition is met, use Monitor with an until-loop" (routes to a tool
#       this list removes; the counterweight carries the working idiom).
#   NotebookEdit — single-cell .ipynb editor; pure in-turn, no promise.
#   ListMcpResourcesTool, ReadMcpResourceTool, ReadMcpResourceDirTool — offered
#       when an MCP server of the agent exposes resources (on 2.1.235 too,
#       not classified then). They list and read; no promise.
#   EnterWorktree/ExitWorktree, DesignSync, ReportFindings, ToolSearch,
#       Skill, WebFetch/WebSearch, Read/Write/Edit — in-turn, no promise.
#
# `DesignSync` is not offered by this image: the CLI keeps it off while the
# vendor-traffic opt-out is set. NOTED, not acted on: it reaches claude.ai
# design projects with the user's login — the same "external control plane" concern as
# RemoteTrigger, but it makes no future-work promise, so it is outside this
# issue's frame and deliberately left alone rather than swept up.
PLATFORM_KEPT_TOOLS = (
    "Task",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskUpdate",
    "TaskStop",
    "Bash",
    "Read",
    "Write",
    "Edit",
    "NotebookEdit",
    "Skill",
    "ToolSearch",
    "WebFetch",
    "WebSearch",
    "DesignSync",
    "EnterWorktree",
    "ExitWorktree",
    "ReportFindings",
    "ListMcpResourcesTool",
    "ReadMcpResourceTool",
    "ReadMcpResourceDirTool",
)

# The CLI version the audit above was measured on — bump this ONLY together
# with a fresh probe run (scripts/dev/audit_headless_tools.py) against an
# agent on the new image. It must equal the version the image pins
# (tests/unit/test_2468_headless_tool_audit.py). DENIED ∪ KEPT (11 + 22) is the
# 27 built-ins of the widest init list on this version, the 3 MCP resource
# readers and the 3 names it no longer offers.
AUDIT_CLI_VERSION = "2.1.355"


def merged_disallowed_tools(guardrails: dict, extra=(), denied=()) -> list:
    """GUARD-003's disallow list ∪ ``PLATFORM_DENIED_TOOLS`` ∪ ``extra`` ∪ ``denied``, order-stable.

    The single builder for every Claude spawn's ``--disallowedTools`` value, so
    an operator's guardrails edit can neither drop the platform denials nor
    duplicate them into the CLI argument. Operator entries come first (they are
    the ones a reader is looking for in the log line); non-string or blank
    entries are skipped rather than serialized. Never raises — a malformed
    config degrades to the platform denials alone, which is the safe direction:
    the deny list only ever removes capability. ``extra`` is the spawn site's
    own addition (trinity-enterprise#1176: the skill tools while a gated
    agent's skill-gate hook is skipped), passed in so this module stays
    loadable standalone. ``denied`` is what the agent's owner keeps from this
    turn (trinity-enterprise#1636).
    """
    merged: list = []
    seen = set()
    configured = guardrails.get("disallowed_tools") if isinstance(guardrails, dict) else None
    if not isinstance(configured, (list, tuple)):
        configured = ()
    if not isinstance(extra, (list, tuple)):
        extra = ()
    if not isinstance(denied, (list, tuple)):
        denied = ()
    for name in (*configured, *PLATFORM_DENIED_TOOLS, *extra, *denied):
        if not isinstance(name, str):
            continue
        cleaned = name.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        merged.append(cleaned)
    return merged


# Claude Code tool name → the OpenCode tool ids that carry the same capability
# (Abilityai/lilu#654). The single translation for `merged_disallowed_tools`
# on an OpenCode agent. Every id on the right was MEASURED on the pinned CLI
# (opencode-ai 1.18.32) as a tool it offers the model, and each deny was proven
# by a real turn against a local fake model: `tools: {"<id>": false}` removes
# the tool from the request and a model call to it comes back as OpenCode's
# "unavailable tool" error. Ids were not read off the config schema, which
# already flags `tools`/`permission` deprecated and is renamed in later
# releases — bump this table together with the CLI pin.
#
# A name absent from this table is UNMAPPED and is surfaced, never silently
# dropped (the Codex `_surface_unmapped_guardrails` precedent). The one
# deliberate exception is PLATFORM_DENIED_TOOLS: those are Claude-harness
# promise tools OpenCode does not have at all, so the absence IS the deny.
OPENCODE_TOOL_IDS = {
    "Bash": ("bash",),
    "Write": ("write",),
    "Edit": ("edit",),
    "MultiEdit": ("edit",),
    "Read": ("read",),
    "Glob": ("glob",),
    "Grep": ("grep",),
    "WebFetch": ("webfetch",),
    # Not offered by default on 1.18.32 (it is provider/flag-gated); denying
    # it anyway is a no-op today and correct the day it is enabled.
    "WebSearch": ("websearch",),
    "Task": ("task",),
    "Agent": ("task",),
    "TodoWrite": ("todowrite",),
    "Skill": ("skill",),
}


# trinity-enterprise#1382: a Claude MCP tool name (`mcp__<server>__<tool>`,
# or `mcp__<server>` / `mcp__<server>__*` for a whole server) on OpenCode.
# OpenCode 1.18.32 names an MCP tool `sanitize(server) + "_" + sanitize(tool)`,
# where sanitize turns every character outside [a-zA-Z0-9_-] into `_`
# (packages/opencode/src/mcp/catalog.ts:117-119 at v1.18.32). Measured on that
# binary: `tools: {"s_echo": false}` hides that one tool and `tools: {"s_*":
# false}` hides every tool of server `s`. A server-wide deny also hides the
# tools of a server whose own name starts with `<server>_`; that only ever
# removes a tool, never re-offers one.
_MCP_PREFIX = "mcp__"
_OPENCODE_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")


def _opencode_sanitize(value: str) -> str:
    return _OPENCODE_UNSAFE.sub("_", value)


def _map_mcp_to_opencode(name: str) -> list:
    """The OpenCode tool ids a Claude MCP name denies, or ``[]`` if none.

    `__` also occurs inside server and tool names, so a name with more than one
    separator is ambiguous; every split is denied, which can only remove more.
    A `*` anywhere but as the whole tool part has no OpenCode spelling (it
    would sanitize to a literal `_`), so that name is left unmapped.
    """
    rest = name[len(_MCP_PREFIX):]
    parts = rest.split("__")
    if not parts[0]:
        return []
    if len(parts) == 1 or (len(parts) == 2 and parts[1] == "*"):
        if "*" in parts[0]:
            return []
        return [_opencode_sanitize(parts[0]) + "_*"]
    if "*" in rest:
        return []
    ids: list = []
    for cut in range(1, len(parts)):
        server, tool = "__".join(parts[:cut]), "__".join(parts[cut:])
        if server and tool:
            tool_id = _opencode_sanitize(server) + "_" + _opencode_sanitize(tool)
            if tool_id not in ids:
                ids.append(tool_id)
    return ids


def map_disallowed_to_opencode(disallowed) -> tuple:
    """Split a Claude disallow list into ``(opencode_ids, unmapped_names)``.

    Both lists are order-stable and de-duplicated. ``PLATFORM_DENIED_TOOLS``
    never reach ``unmapped`` (see the table's comment); every other name with
    no entry does, so the caller can say which guardrails it could not honour.
    An MCP name maps through ``_map_mcp_to_opencode``.
    """
    ids: list = []
    unmapped: list = []
    for name in disallowed or ():
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        mapped = OPENCODE_TOOL_IDS.get(name)
        if not mapped and name.startswith(_MCP_PREFIX):
            mapped = _map_mcp_to_opencode(name)
        if mapped:
            for tool_id in mapped:
                if tool_id not in ids:
                    ids.append(tool_id)
        elif name not in PLATFORM_DENIED_TOOLS and name not in unmapped:
            unmapped.append(name)
    return ids, unmapped


# Abilityai/lilu#660: does an image attached to an OpenCode turn reach the
# model? The pinned 1.18.32 binary decides per MODEL, from
# `capabilities.input.image`, which for a model declared in opencode.json is
# `modalities.input` includes "image", else the models.dev entry, else false —
# and an image part on a model without it is replaced by an
# "ERROR: Cannot read … (this model does not support image input)" text part.
# A provider OpenCode only knows from config (Ollama, any URL-declared
# OpenAI-compatible endpoint) therefore defaults to NO images; a models.dev
# provider (openrouter/anthropic/openai) defaults to yes and the binary's own
# per-model gate still applies. `OPENCODE_PROVIDER_<ID>_IMAGES` overrides both.
OPENCODE_IMAGES_ENV_SUFFIX = "_IMAGES"
OPENCODE_IMAGES_DEFAULT_OFF = frozenset({"ollama"})
_MODELS_DEV_PROVIDERS = frozenset({"openrouter", "anthropic", "openai"})
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def opencode_images_env_name(provider_id: str) -> str:
    """``"ollama"`` -> ``OPENCODE_PROVIDER_OLLAMA_IMAGES``."""
    return f"OPENCODE_PROVIDER_{provider_id.upper()}{OPENCODE_IMAGES_ENV_SUFFIX}"


def opencode_images_override(provider_id, env=None):
    """The explicit ``OPENCODE_PROVIDER_<ID>_IMAGES`` value, or ``None``."""
    if not provider_id:
        return None
    source = os.environ if env is None else env
    raw = (source.get(opencode_images_env_name(provider_id)) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return None


def opencode_provider_images(provider_id, env=None) -> bool:
    """Whether ``provider_id`` is configured to receive image input.

    Explicit env first, then the default above. ``None`` (no provider pinned:
    OpenCode picks its own) is True — the binary's per-model gate decides.
    """
    override = opencode_images_override(provider_id, env)
    if override is not None:
        return override
    if not provider_id:
        return True
    if provider_id in OPENCODE_IMAGES_DEFAULT_OFF:
        return False
    source = os.environ if env is None else env
    declared_by_url = (source.get(f"OPENCODE_PROVIDER_{provider_id.upper()}_BASE_URL") or "").strip()
    return provider_id in _MODELS_DEV_PROVIDERS or not declared_by_url
