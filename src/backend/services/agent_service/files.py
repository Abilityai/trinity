"""
Agent Service Files - File browser operations.

Handles file listing, download, preview, and delete for agent workspaces.
"""
import asyncio
import logging
import posixpath

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from models import User
from database import db
from dependencies import agent_may_reach
from services import command_allow_list as _allow_list
from services import denied_access as _denied
from services import denied_access_service
from services import file_path_policy as _policy
from services.docker_service import execute_command_in_container, get_agent_container
from services.docker_utils import container_reload
from .helpers import agent_http_request
from utils.log_masking import masked_text

logger = logging.getLogger(__name__)


def _agent_failure(response: httpx.Response, what: str, *, agent_detail: bool = False) -> HTTPException:
    """The answer for an agent's non-200, at the agent's status.

    An agent 5xx gets a fixed sentence and its body goes to the log: an agent
    on an older base image answers its 500s with its exception text, and this
    relay is the only thing between that text and the caller
    (abilityai/trinity#4284). A 4xx is the agent's refusal (a missing file, a
    path the policy refuses) and is relayed as before; ``agent_detail`` takes
    its ``detail`` field rather than the whole body.
    """
    if response.status_code >= 500:
        logger.warning("%s: the agent answered %s: %s", what, response.status_code,
                       masked_text(response.text[:2000]))
        return HTTPException(
            status_code=response.status_code,
            detail=f"{what} (the agent answered {response.status_code} — details in backend logs)",
        )
    if agent_detail:
        return HTTPException(
            status_code=response.status_code,
            detail=response.json().get("detail", f"{what}: {response.text}"),
        )
    return HTTPException(status_code=response.status_code, detail=f"{what}: {response.text}")


# trinity-enterprise#820: every path class and the tier x verb table live in ONE
# module, vendored byte-identical into the agent server (Invariant #5). The
# names below are this module's spelling of it; to add a path, change
# `services/file_path_policy.py`, copy it to
# docker/base-image/agent_server/file_path_policy.py, and add the
# hooks/guardrails-baseline.json::path_deny entry the parity test asks for.
_RUNTIME_CONFIG_PATTERNS = _policy.RUNTIME_CONFIG_PATTERNS
_CREDENTIAL_PATH_PATTERNS = _policy.CREDENTIAL_PATH_PATTERNS + _policy.RUNTIME_CONFIG_PATTERNS
_PATH_ALIAS_PATTERNS = _policy.PATH_ALIAS_PATTERNS
_FILE_WRITE_DENY_PATTERNS = _policy.FILE_WRITE_DENY_PATTERNS
_TRINITY_CREDENTIAL_COPY_PATTERNS = _policy.TRINITY_CREDENTIAL_COPY_PATTERNS
_SECRET_FILE_CLASS_PATTERNS = _policy.SECRET_FILE_CLASS_PATTERNS
# The only owner-tier read patterns that are not also write-denied (pinned by
# test_files_protected_paths).
_OWNER_TIER_READ_ONLY_PATTERNS = _SECRET_FILE_CLASS_PATTERNS
_OWNER_TIER_READ_PATTERNS = (
    _CREDENTIAL_PATH_PATTERNS
    + _PATH_ALIAS_PATTERNS
    + _TRINITY_CREDENTIAL_COPY_PATTERNS
    + _OWNER_TIER_READ_ONLY_PATTERNS
)
_deny_anchor = _policy.deny_anchor
_DENY_ANCHORS = _policy.DENY_ANCHORS


def _normalize_user_path(raw: str) -> str:
    """A user path reduced to a stable absolute form, lexically (no FS access);
    relative paths anchored at /home/developer, as the agent server reads them."""
    return _policy.normalize(raw)


def _matches_any(path: str, patterns) -> bool:
    """True when the normalised `path` matches any of `patterns`."""
    return _policy.matches_any(_normalize_user_path(path), patterns)


def _is_user_writable_path(path: str) -> bool:
    """Reject writes to credential / runtime-config / Trinity-managed / git
    metadata paths, for every caller (the route write floor)."""
    return not _policy.write_denied(path)


def _is_owner_tier_read_path(path: str) -> bool:
    """True when reading `path` takes the owner tier (trinity-enterprise#819).
    An empty path is owner-tier: it fails closed."""
    return _policy.owner_tier_read(path)


def _is_user_deletable_path(path: str) -> bool:
    """Reject deleting a protected path or any directory that holds one
    (trinity-enterprise#792). Fails closed on an empty path."""
    return not _policy.delete_denied(path)


# trinity-enterprise#819: reading a credential path takes the owner tier. The
# message says what a teammate on a shared agent can still do and whom to ask.
_OWNER_TIER_MESSAGE = (
    "Credential files can be opened only by the agent's owner or an admin. "
    "You can still chat with this agent, and it keeps using its credentials. "
    "To view or change them, ask the agent's owner or an admin."
)
_INVALID_PATH_DETAIL = {"code": "invalid_path", "message": "Invalid path"}


def _owner_tier_detail(path: str) -> dict:
    return {
        "code": "owner_tier_path",
        "message": _OWNER_TIER_MESSAGE,
        "path": _normalize_user_path(path),
    }


def _refuse_invalid_path(path: str) -> None:
    """A NUL byte names no file; refused for every caller before the agent is called."""
    if "\x00" in path:
        raise HTTPException(status_code=400, detail=dict(_INVALID_PATH_DETAIL))


def _owner_tier_rule(path: str) -> str:
    """Which part of the owner-tier set `path` falls in, for the audit row."""
    if not _normalize_user_path(path):
        return "empty"
    for rule, patterns in (
        ("alias", _PATH_ALIAS_PATTERNS),
        ("trinity_copy", _TRINITY_CREDENTIAL_COPY_PATTERNS),
        ("secret_class", _SECRET_FILE_CLASS_PATTERNS),
        ("runtime", _RUNTIME_CONFIG_PATTERNS),
    ):
        if _matches_any(path, patterns):
            return rule
    return "credential"


def _audit_actor(current_user) -> dict:
    """Who the row is filed against. The audit resolver ranks `actor_user`
    first and would record the OWNER for a key that resolves to them, so only a
    person is filed as `actor_user`; an agent key is filed as its agent, and any
    other key by its scope and key, the owner riding as `actor_email`."""
    from dependencies import is_person_principal
    if is_person_principal(current_user):
        return {"actor_user": current_user}
    keyed = {
        "actor_email": getattr(current_user, "email", None),
        "mcp_key_id": getattr(current_user, "mcp_key_id", None),
        "mcp_key_name": getattr(current_user, "mcp_key_name", None),
        "mcp_scope": getattr(current_user, "mcp_scope", None),
    }
    agent = getattr(current_user, "agent_name", None)
    if agent:
        keyed["actor_agent_name"] = agent
    return keyed


async def _audit_read(event_action, request, current_user, agent_name, path, status, rule) -> None:
    """One AUTHORIZATION row per owner-tier read decision. Best-effort: an audit
    failure never turns a refusal into a 500 nor blocks an allowed read."""
    try:
        from services.platform_audit_service import platform_audit_service, AuditEventType
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHORIZATION,
            event_action=event_action,
            source="api",
            **_audit_actor(current_user),
            actor_ip=request.client.host if request.client else None,
            target_type="agent",
            target_id=agent_name,
            # the routed path, never request.url.path (#3108)
            endpoint=request.scope["path"],
            request_id=getattr(request.state, "request_id", None),
            details={
                "path": _normalize_user_path(path)[:512],
                "status": status,
                "method": request.method,
                "tier": "owner",
                "rule": rule,
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("File read audit failed: action=%s agent=%s", event_action, agent_name)


def _is_owners_interactive_session(current_user, agent_name: str) -> bool:
    """The agent's owner in a signed-in session (not a key). Decided on the
    owner row, never `can_user_share_agent` (true for every admin). A failed
    lookup reads as "not the owner", so the read is audited."""
    if getattr(current_user, "mcp_scope", "__missing__") is not None:
        return False
    try:
        owner = db.get_agent_owner(agent_name)
    except Exception:  # noqa: BLE001
        return False
    return bool(owner) and owner.get("owner_username") == current_user.username


# trinity-enterprise#819: the agent server refuses a download/preview whose path
# is a link or passes through one, for every caller. Keep in sync with
# docker/base-image/agent_server/routers/files.py::_LINK_REFUSAL.
_LINK_REFUSAL_CODE = "resolved_path_mismatch"
_LINK_REFUSAL_MESSAGE = (
    "This path is a link. Links are not opened by the file routes; open the file it points to."
)


def _is_link_refusal(response) -> bool:
    """True for the agent server's structured link refusal; any other answer
    (a string detail, a non-JSON body) is not one."""
    if response.status_code != 403:
        return False
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 - a non-JSON body is not the refusal
        return False
    return isinstance(detail, dict) and detail.get("code") == _LINK_REFUSAL_CODE


async def _raise_if_link_refusal(response, request, current_user, agent_name, path) -> None:
    """Turn the agent's link refusal into an audited, structured 403."""
    if not _is_link_refusal(response):
        return
    logger.warning(
        "File read refused, path is a link: agent=%s path=%r user=%s",
        agent_name, _normalize_user_path(path), current_user.username,
    )
    await _audit_read("file_read_refused", request, current_user, agent_name, path, 403,
                      _LINK_REFUSAL_CODE)
    raise HTTPException(status_code=403, detail={
        "code": _LINK_REFUSAL_CODE,
        "message": _LINK_REFUSAL_MESSAGE,
        "path": _normalize_user_path(path),
    })


# trinity-enterprise#819: an agent still on an older base image follows links on
# download and preview. Probed once per container and image (ent#708-style: grep
# the agent server's source for the read function); until it is recreated on the
# current image, reads below the owner tier are refused. Fails SAFE: a missing
# target, an unreadable answer or an exec error all read as "not verified"; only
# grep's own quiet answer (exit 0, or 1/2 with no output) is cached.
_READ_POLICY_PROBE_PATH = "/app/agent_server/routers/files.py"
_READ_POLICY_PROBE_TOKEN = "_open_for_read"
_READ_POLICY_PROBE_TIMEOUT = 10
_READ_POLICY_PROBE_CACHE: dict = {}
_UNVERIFIED_IMAGE_REFUSALS = 0
_RESTART_REQUIRED_MESSAGE = (
    "This agent needs a restart to apply an update. "
    "Ask the agent's owner or an admin to stop and start it in Trinity."
)


# trinity-enterprise#820: the same probe for the write verbs. An agent on an
# older image follows a link on PUT, mkdir and DELETE; until it restarts on the
# current image, share holders' writes are refused (agent keys pass, audited).
_WRITE_POLICY_PROBE_TOKEN = "_walk_dir_nofollow"
_WRITE_POLICY_PROBE_CACHE: dict = {}
# trinity-enterprise#1579: and for the folders an agent runs scripts from, which
# only the agent server can name. An image from before that rule holds none of
# them but the `scripts` folder, so a write below the owner tier waits for the
# restart there, a person's and a key's alike. Asked for as the whole line that applies the rule
# in `_mutation_target` (`grep -E`), so the name standing in a comment or a
# string does not answer for it. abilityai/trinity-enterprise#1967: the same
# marker asks for the line after it, which applies the build and test file
# holds (`_refuse_tool_loaded`); an image carrying it carries the run-folder
# line too, and an image from before it waits for the restart the same way.
_RUN_FOLDER_PROBE_PATTERN = r"^    _refuse_tool_loaded\(target, verb, tier\)$"
_RUN_FOLDER_PROBE_CACHE: dict = {}


async def _agent_server_has(container, agent_name: str, token: str, cache: dict, *, pattern: bool = False) -> bool:
    """Does this container's agent server source carry `token` (with
    `pattern`, a line that matches it)?
    Cached per (container id, image id) only when the answer is conclusive:
    exit 0 (verified), or exit 1/2 with empty output (token or file absent;
    `grep -qs` prints nothing). The exec helper reports a Docker fault as
    exit 1 with text in `output`, so any output, a timeout or another code is
    "not verified", logged and not cached."""
    image = (getattr(container, "attrs", None) or {}).get("Image")
    key = (getattr(container, "id", None), image)
    cacheable = all(key)
    if cacheable and key in cache:
        return cache[key]
    try:
        result = await execute_command_in_container(
            f"agent-{agent_name}",
            ["grep", "-qsE" if pattern else "-qsF", "--", token, _READ_POLICY_PROBE_PATH],
            timeout=_READ_POLICY_PROBE_TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001 - inconclusive: fail safe, re-probe next time
        logger.warning("File-policy probe failed: agent=%s token=%s error=%s", agent_name, token, e)
        return False
    code = result.get("exit_code")
    quiet = (result.get("output") or "").strip() == ""
    if result.get("timed_out") or code not in (0, 1, 2) or (code != 0 and not quiet):
        logger.warning("File-policy probe inconclusive: agent=%s token=%s exit=%s", agent_name, token, code)
        return False
    verdict = code == 0   # 1: token absent, 2: file absent; both a property of the image
    if cacheable:
        cache[key] = verdict
    return verdict


async def _agent_reads_without_links(container, agent_name: str) -> bool:
    """Does this container's agent server open reads without following links?"""
    return await _agent_server_has(container, agent_name, _READ_POLICY_PROBE_TOKEN,
                                   _READ_POLICY_PROBE_CACHE)


async def _agent_writes_without_links(container, agent_name: str) -> bool:
    """Do this container's write verbs refuse a link that changes a path's class?"""
    return await _agent_server_has(container, agent_name, _WRITE_POLICY_PROBE_TOKEN,
                                   _WRITE_POLICY_PROBE_CACHE)


async def _agent_holds_run_folders(container, agent_name: str) -> bool:
    """Does this container's agent server keep the files the agent runs at owner tier?"""
    return await _agent_server_has(container, agent_name, _RUN_FOLDER_PROBE_PATTERN,
                                   _RUN_FOLDER_PROBE_CACHE, pattern=True)


def _passes_owner_tier(current_user, agent_name: str) -> bool:
    """The credential owner tier: a person who passes the owner gate (the
    agent's owner, or an admin). An agent, system, connector or ops key is
    below it, as in `_enforce_owner_tier_read`."""
    from dependencies import assert_agent_owner, assert_person
    try:
        assert_person(current_user)
        assert_agent_owner(current_user, agent_name)
    except HTTPException:
        return False
    return True


async def _refuse_below_owner_on_unverified_image(container, current_user, agent_name, path) -> None:
    """Below the owner tier, read only from an agent whose image is verified.
    Only a person who is the owner or an admin skips the check; agent keys are
    refused like any caller below the owner tier until the restart."""
    global _UNVERIFIED_IMAGE_REFUSALS
    if _passes_owner_tier(current_user, agent_name):
        return
    if await _agent_reads_without_links(container, agent_name):
        return
    _UNVERIFIED_IMAGE_REFUSALS += 1
    logger.warning(
        "File read refused until the agent restarts on the current image: "
        "agent=%s path=%r user=%s refusals=%d",
        agent_name, _normalize_user_path(path), current_user.username, _UNVERIFIED_IMAGE_REFUSALS,
    )
    raise HTTPException(status_code=403, detail={
        "code": "agent_restart_required",
        "message": _RESTART_REQUIRED_MESSAGE,
        "path": _normalize_user_path(path),
    })


def _caller_tier(current_user, agent_name: str) -> str:
    """The Files tier (trinity-enterprise#820): OWNER is a person who passes the
    owner gate (owner or admin), SHARE any other person (a share holder, by JWT
    or by their own user-scope key), KEY every agent, system, connector or ops
    key. An agent's key that names an agent its owner does not own is SHARE
    (trinity-enterprise#1844); the share tier is never wider than the key tier
    for any verb (`file_path_policy._decide`), so that only narrows."""
    from dependencies import agent_key_is_share_viewer, is_person_principal, restricted_agent_turn
    if _passes_owner_tier(current_user, agent_name):
        return _policy.OWNER
    if is_person_principal(current_user):
        return _policy.SHARE
    # ent#926: an agent's key acting for a shared person (or a limited visitor)
    # is that person's tier, so its `instructions.manage` / `skills.manage`
    # grants do not rewrite instructions on their behalf.
    if restricted_agent_turn(current_user):
        return _policy.SHARE
    # trinity-enterprise#1844: the same rule as the viewer tier, so the hidden
    # half of the listing and the instruction files follow whose key it is.
    if agent_key_is_share_viewer(current_user, agent_name):
        return _policy.SHARE
    return _policy.KEY


# trinity-enterprise#820: what a share holder is told when a path takes the
# owner tier through these routes (the scripts folder: trinity-enterprise#1579).
_SHARE_TIER_MESSAGE = (
    "Only the agent's owner or an admin can change this. A share covers the "
    "agent's files except credentials, runtime config, its instructions, its scripts folder and "
    "the other files it runs."
)


# trinity-enterprise#1637: the same refusal for a folder that takes the owner
# tier only because a command the owner allows for every turn runs from it.
_COMMAND_FOLDER_RULE = _policy.COMMAND_FOLDER_LOCK
_COMMAND_FOLDER_MESSAGE = (
    "A command the owner allows for everyone depends on this, so only the owner or an admin "
    "changes it."
)
# The other lock of the same list: a hidden name at the top of the home holds
# no command, so it is told in its own words.
_HIDDEN_PATH_RULE = _policy.HIDDEN_PATH_LOCK
_HIDDEN_PATH_MESSAGE = (
    "While the owner allows commands for everyone, only the owner or an admin changes hidden "
    "files at the top of the agent's home."
)
_LOCK_MESSAGES = {_COMMAND_FOLDER_RULE: _COMMAND_FOLDER_MESSAGE, _HIDDEN_PATH_RULE: _HIDDEN_PATH_MESSAGE}


def _command_locks(agent_name: str, tier: str) -> dict:
    """The folders the agent's allowed commands run from, as `file_path_policy`
    takes them (trinity-enterprise#1637). Read from the stored list, so they
    hold in every turn and for a stopped agent's next start. The owner tier is
    not held, so it is not read."""
    if tier == _policy.OWNER:
        return {}
    from services import command_allow_list_service
    return command_allow_list_service.file_locks(db.get_guardrails_config(agent_name))


# trinity-enterprise#1636: files the agent's owner keeps for themselves. Apart
# from the tier table, whose classes are the same on every agent.
_DENIED_RULE = "denied_access"
_DENIED_MESSAGE = "Only the agent's owner or an admin may open this here."


async def _refuse_denied_path(path, current_user, request, agent_name, action, *, above=False) -> tuple:
    """403 when the owner keeps `path` (with `above`, also a folder that holds
    a kept path) and the caller is below the owner tier, audited. Returns the
    kept paths for the agent server, which knows where links lead; none for
    the owner tier. A list that cannot be read keeps everything."""
    if _passes_owner_tier(current_user, agent_name):
        return ()
    paths = (await asyncio.to_thread(denied_access_service.agent_list, db, agent_name)).paths
    if _denied.named(paths, _normalize_user_path(path), above=above):
        await _audit_denied(action, request, current_user, agent_name, path)
        raise HTTPException(status_code=403, detail=_denied_detail(path))
    return paths


def _denied_detail(path) -> dict:
    return {"code": _DENIED_RULE, "message": _DENIED_MESSAGE, "path": _normalize_user_path(path)}


async def _audit_denied(action, request, current_user, agent_name, path) -> None:
    logger.warning("File access refused, kept by the owner: agent=%s action=%s user=%s",
                   agent_name, action, current_user.username)
    await _audit_mutation(f"{action}_refused", request, current_user, agent_name, path, 403,
                          _caller_tier(current_user, agent_name), code=_DENIED_RULE, rule=_DENIED_RULE)


def _denied_headers(paths) -> dict:
    """The request arguments that hand the kept paths to the agent server."""
    return {"headers": {_denied.HEADER: _denied.to_header(paths)}} if paths else {}


async def _raise_if_denied(response, request, current_user, agent_name, path, action) -> None:
    """The agent server's refusal for a path that leads to a kept one, told
    and audited like the backend's own."""
    if response.status_code != 403:
        return
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return
    if isinstance(detail, dict) and detail.get("code") == _DENIED_RULE:
        await _audit_denied(action, request, current_user, agent_name, path)
        raise HTTPException(status_code=403, detail=_denied_detail(path))


def _without_denied(nodes: list, paths: tuple) -> tuple:
    """(the nodes the owner does not keep, how many files they hold). The agent
    server leaves them out already; an image from before the rule does not."""
    left, total = [], 0
    for node in nodes:
        if _denied.named(paths, node.get("path") or ""):
            continue
        if node.get("type") == "directory":
            node["children"], node["file_count"] = _without_denied(node.get("children") or [], paths)
            total += node["file_count"]
        elif node.get("type") != "link":
            total += 1
        left.append(node)
    return left, total


def _tier_refusal_detail(code: str, path: str, rule: str = "") -> dict:
    if rule in _LOCK_MESSAGES:
        return {"code": code, "message": _LOCK_MESSAGES[rule], "path": _normalize_user_path(path)}
    if code == _policy.OWNER_TIER:
        return {"code": code, "message": _SHARE_TIER_MESSAGE, "path": _normalize_user_path(path)}
    if _policy.is_code_loader_path(posixpath.relpath(_normalize_user_path(path), _policy.HOME)):
        # A build or test file (trinity-enterprise#1967): a key is told who can.
        return {"code": code, "message": _SHARE_TIER_MESSAGE, "path": _normalize_user_path(path)}
    return {"code": code, "message": f"Cannot change protected path: {path}",
            "path": _normalize_user_path(path)}


# trinity-enterprise#1637: refusals only the agent server can make, because
# only it sees where a link leads and how many names a file has.
# trinity-enterprise#1579: the agent's scripts folder where a link of that name
# leads, and the other folders the agent runs scripts from, which only the agent
# server can see (it works them out from the agent's own text and its template);
# audited under their own rule.
_RUN_FOLDER_RULE = "run_folder"
# trinity-enterprise#1967: build and test files the agent server holds by what
# the disk shows (an executable file, a held name's link target).
_TOOL_LOADED_RULE = "tool_loaded_file"
_AGENT_SIDE_REFUSALS = (_COMMAND_FOLDER_RULE, _HIDDEN_PATH_RULE, "hard_linked_file", _RUN_FOLDER_RULE,
                        _TOOL_LOADED_RULE)
_RUN_FOLDERS_MAX = 1000


async def _audit_agent_refusal(action, response, request, current_user, agent_name, path, tier) -> None:
    """The audit row for a change the agent server refused on the allowed
    commands' account, or because the agent runs the file. Its other refusals
    are not ours to name."""
    if response.status_code != 403:
        return
    try:
        detail = response.json().get("detail")
    except ValueError:
        return
    code = detail.get("code") if isinstance(detail, dict) else None
    if code == _RUN_FOLDER_RULE or (code in _AGENT_SIDE_REFUSALS and detail.get("rule") == _RUN_FOLDER_RULE):
        # Refused on this rule's account, a file with a second name included;
        # `cause` says why the home is held, when that is what refused it.
        extra = {"code": code, "rule": _RUN_FOLDER_RULE}
        if detail.get("cause") is not None:
            extra["cause"] = _run_cause(detail.get("cause"))
        await _audit_mutation(f"{action}_refused", request, current_user, agent_name, path, 403, tier, **extra)
    elif code == _TOOL_LOADED_RULE:
        await _audit_mutation(f"{action}_refused", request, current_user, agent_name, path, 403,
                              tier, code=code, rule=_TOOL_LOADED_RULE)
    elif code in _AGENT_SIDE_REFUSALS:
        await _audit_mutation(f"{action}_refused", request, current_user, agent_name, path, 403,
                              tier, code=code, rule=code if code in _LOCK_MESSAGES else _COMMAND_FOLDER_RULE)


async def _audit_mutation(event_action, request, current_user, agent_name, path, status, tier,
                          **extra) -> None:
    """One row per write, delete or mkdir through these routes, and per tier
    refusal (trinity-enterprise#820). Best-effort: an audit failure never turns
    a refusal into a 500 nor fails a write that happened."""
    try:
        from services.platform_audit_service import platform_audit_service, AuditEventType
        await platform_audit_service.log(
            event_type=(AuditEventType.AUTHORIZATION if event_action.endswith("_refused")
                        else AuditEventType.AGENT_FILES),
            event_action=event_action,
            source="api",
            **_audit_actor(current_user),
            actor_ip=request.client.host if request.client else None,
            target_type="agent",
            target_id=agent_name,
            endpoint=request.scope["path"],
            request_id=getattr(request.state, "request_id", None),
            details={
                "path": _normalize_user_path(path)[:512],
                "status": status,
                "method": request.method,
                "tier": tier,
                **extra,
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("File mutation audit failed: action=%s agent=%s", event_action, agent_name)


async def _enforce_tier(verb, path, current_user, request, agent_name, action) -> str:
    """Refuse `verb` on `path` when the policy table says this caller's tier may
    not use it; audit the refusal. Returns the tier for the success row."""
    tier = _caller_tier(current_user, agent_name)
    verdict = _policy.decide(tier, verb, path)
    extra = {}
    if verdict.allowed and verb in (_policy.WRITE, _policy.DELETE):
        # trinity-enterprise#1637: a change the table allows may still be held
        # by the agent's allowed commands.
        locks = await asyncio.to_thread(_command_locks, agent_name, tier)
        if locks:
            verdict = _policy.decide(tier, verb, path, **locks)
            if not verdict.allowed:
                extra["rule"] = _policy.lock_rule(verb, path, **locks) or _COMMAND_FOLDER_RULE
    if not verdict.allowed:
        logger.warning(
            "File %s refused by tier: agent=%s path=%r user=%s tier=%s code=%s",
            verb, agent_name, _normalize_user_path(path), current_user.username, tier, verdict.code,
        )
        await _audit_mutation(f"{action}_refused", request, current_user, agent_name, path, 403,
                              tier, code=verdict.code, **extra)
        raise HTTPException(status_code=403,
                            detail=_tier_refusal_detail(verdict.code, path, extra.get("rule", "")))
    return tier


async def _refuse_share_write_on_unverified_image(container, current_user, agent_name, path, tier) -> bool:
    """Below the owner tier, nobody writes to an agent whose image does not
    keep the files the agent runs at owner tier (trinity-enterprise#1579): a
    person the agent is shared with and a key alike, since such an image holds
    no run folder but `scripts/` for either. On an image that does, a share holder writes
    only if it also refuses class-changing links; a key passes that older
    check as before (its ent#164 / ent#596 grants keep working) and the
    success row records it. Returns True when the image is verified."""
    global _UNVERIFIED_IMAGE_REFUSALS
    if tier == _policy.OWNER:
        return True
    holds_run_folders = await _agent_holds_run_folders(container, agent_name)
    if holds_run_folders and await _agent_writes_without_links(container, agent_name):
        return True
    if tier == _policy.KEY and holds_run_folders:
        return False
    _UNVERIFIED_IMAGE_REFUSALS += 1
    logger.warning(
        "File write refused until the agent restarts on the current image: "
        "agent=%s path=%r user=%s refusals=%d",
        agent_name, _normalize_user_path(path), current_user.username, _UNVERIFIED_IMAGE_REFUSALS,
    )
    raise HTTPException(status_code=403, detail={
        "code": "agent_restart_required",
        "message": _RESTART_REQUIRED_MESSAGE,
        "path": _normalize_user_path(path),
    })


_READ_ONLY_MESSAGE = ("This folder is mounted read-only in this agent, so its files "
                      "can be read but not changed here.")


def _refuse_read_only_mount(container, path: str, *, include_descendants: bool = False) -> None:
    """409 when ``path`` lies in a folder its container mounts read-only, such
    as another agent's shared folder given read-only (core-agent.md §9.3 FR-1).
    For a delete, also when such a folder lies inside ``path``. Decided from the
    container's own mounts, before the agent is asked."""
    target = _normalize_user_path(path)
    for m in (getattr(container, "attrs", None) or {}).get("Mounts") or []:
        dest = (m.get("Destination") or "").rstrip("/")
        if m.get("RW", True) or not dest:
            continue
        inside = target == dest or target.startswith(dest + "/")
        holds = include_descendants and dest.startswith(target.rstrip("/") + "/")
        if inside or holds:
            raise HTTPException(status_code=409, detail={
                "code": "read_only_folder", "message": _READ_ONLY_MESSAGE, "path": target})


def _run_cause(cause):
    """A cause the agent server gave, as one this backend has words for."""
    return cause if isinstance(cause, str) and cause in _allow_list.RUN_CAUSES else _allow_list.RUN_UNREADABLE


def _listed_run_folders(data: dict, tier: str) -> tuple:
    """The folders the agent server says the agent runs scripts from
    (trinity-enterprise#1579), taken out of its list answer for the marks of a
    caller below the owner tier, and `run_hold` put in their place for every
    caller: why the home itself is held, when it is, in words (None
    otherwise). An answer that is not a short list of paths inside the home
    marks every file, as the agent server itself holds them when it cannot
    tell; an image from before the rule sends none (writes below the owner
    wait for the restart, `_refuse_share_write_on_unverified_image`)."""
    folders, cause = data.pop("run_folders", None), data.pop("run_hold", None)
    # The file and the setting a `git_config` cause names (trinity-enterprise#1770);
    # `run_cause_text` takes only the shape `run_scan` writes, and an image
    # from before it sends none.
    where = data.pop("run_hold_where", None)
    usable = folders is None or (
        isinstance(folders, list) and len(folders) <= _RUN_FOLDERS_MAX
        and all(isinstance(folder, str) and (folder + "/").startswith(_policy.HOME + "/") for folder in folders))
    if not usable:
        folders, cause = list(_allow_list.run_every_file(_policy.HOME)), _allow_list.RUN_UNREADABLE
    cause = _run_cause(cause) if folders is not None and cause is not None else None
    data["run_hold"] = {"cause": cause, "message": _allow_list.run_cause_text(cause, where)} if cause else None
    if tier == _policy.OWNER or folders is None:
        return ()
    return tuple(folders)


def _project_tree(nodes: list, tier: str, locks: dict = None, runs: tuple = ()) -> None:
    """Flag each listed node with the verbs this caller cannot use on it
    (trinity-enterprise#820), in place. The Files tab reads these flags; it
    keeps no path list of its own. `locks` are the agent's allowed-command
    folders (`_command_locks`), `runs` the folders it runs scripts from
    (`_listed_run_folders`)."""
    locks = locks or {}
    for node in nodes:
        is_dir = node.get("type") == "directory"
        verbs = _policy.restricted_verbs(tier, node.get("path") or "", is_dir=is_dir, run_dirs=runs, **locks)
        if node.get("type") == "link":
            # Links are never opened or written through (only unlinked).
            verbs = ["read", "write"] + [v for v in verbs if v == "delete"]
        if verbs:
            node["restricted"] = verbs
            if locks and set(verbs) - set(_policy.restricted_verbs(tier, node.get("path") or "", is_dir=is_dir,
                                                                    run_dirs=runs)):
                # Held by the allowed commands, not by the table: say which
                # lock, so the Files tab can word the reason.
                rule = (_policy.lock_rule(_policy.WRITE, node.get("path") or "", **locks)
                        or _policy.lock_rule(_policy.DELETE, node.get("path") or "", **locks))
                if rule:
                    node["restricted_rule"] = rule
        if is_dir:
            _project_tree(node.get("children") or [], tier, locks, runs)


async def _enforce_owner_tier_read(path, current_user, request, agent_name) -> None:
    """Refuse an owner-tier read unless the caller is a person who passes the
    owner tier (the agent's owner, or an admin). The PERSON gate runs first, so
    an agent, system, connector or ops key gets `person_required`. Refusals are
    audited, and so are allowed reads by anyone but the owner's own session."""
    if not _is_owner_tier_read_path(path):
        return
    from dependencies import assert_agent_owner, assert_person
    rule = _owner_tier_rule(path)
    try:
        assert_person(current_user)
        try:
            assert_agent_owner(current_user, agent_name)
        except HTTPException as e:
            raise HTTPException(status_code=e.status_code, detail=_owner_tier_detail(path)) from e
    except HTTPException as refusal:
        logger.warning(
            "Owner-tier read refused: agent=%s path=%r user=%s",
            agent_name, _normalize_user_path(path), current_user.username,
        )
        await _audit_read("file_read_refused", request, current_user, agent_name, path,
                          refusal.status_code, rule)
        # This row is the record; the app's human-only handler adds none (ent#719).
        refusal.audited = True
        raise
    if not _is_owners_interactive_session(current_user, agent_name):
        await _audit_read("file_read_allowed", request, current_user, agent_name, path, 200, rule)


# trinity-enterprise#596: the skills directory is where a library skill lands
# (`skill_service.inject_skills`). Writing it through the generic file routes is
# the same act as assigning a skill — an executable package in the agent's head —
# so it takes the same capability. Without this the skill fence on
# `routers/skills.py` is decorative: an agent key with no grant would write
# `.claude/skills/x/SKILL.md` + `scripts/` into a sibling through `PUT /files`,
# a route that checks only ACCESS. Humans and the system agent pass the
# capability by scope, so the Files tab is unchanged for them.
def _touches_skills_dir(path: str, *, include_ancestors: bool = False) -> bool:
    """True for the skills dir or anything under it; with `include_ancestors`,
    also for any directory ABOVE it — deleting `.claude` (or the home dir)
    removes every skill as surely as deleting the skills dir does."""
    return _policy.SKILLS in _policy.classes(path, include_ancestors=include_ancestors)


def _may_reach_for_path(current_user, agent_name, path, *, include_ancestors=False) -> bool:
    """trinity-enterprise#629 reach, plus the capability exception: `skills.manage`
    (ent#596) and `instructions.manage` (ent#164) ARE the grants to change those
    files on the owner's other agents, so a holder writing such a path reaches
    the target without a permission edge. Every file class the path touches
    needs its capability, and the target must be one the key's owner OWNS — the
    bound the route-level capability fences apply (`owner_owns_agent`). The
    capability gate below still decides the write, audits a refusal and, for
    reach an edge gave (an edge means may call, never may manage), applies the
    owner bound."""
    if agent_may_reach(current_user, agent_name):
        return True
    needed = _capabilities_for_path(path, include_ancestors=include_ancestors)
    if not needed:
        return False
    from dependencies import capability_refusal, owner_owns_agent
    if any(capability_refusal(current_user, cap) is not None for cap in needed):
        return False
    return owner_owns_agent(current_user, agent_name)


# trinity-enterprise#164: the agent's INSTRUCTIONS — its top-level instruction
# files (CLAUDE.md, CLAUDE.local.md, AGENTS.md, GEMINI.md, .gemini/GEMINI.md)
# and everything under `.claude/` except the skills dir (which is
# `skills.manage`, one permission per file class). A platform write there
# changes how the agent behaves, so it takes `instructions.manage`. Only the
# agent's own top-level files count: a `docs/CLAUDE.md` is an ordinary file.
def _touches_instructions(path: str, *, include_ancestors: bool = False) -> bool:
    """True for an instruction file or `.claude/**` outside the skills dir;
    with `include_ancestors`, also for a directory ABOVE them."""
    return _policy.INSTRUCTIONS in _policy.classes(path, include_ancestors=include_ancestors)


def _capabilities_for_path(path, *, include_ancestors=False) -> list:
    """The capabilities a platform write to `path` takes, one per file class."""
    from db.capability_grants import CAPABILITY_INSTRUCTIONS_MANAGE, CAPABILITY_SKILLS_MANAGE
    needed = []
    if _touches_skills_dir(path, include_ancestors=include_ancestors):
        needed.append(CAPABILITY_SKILLS_MANAGE)
    if _touches_instructions(path, include_ancestors=include_ancestors):
        needed.append(CAPABILITY_INSTRUCTIONS_MANAGE)
    return needed


async def _require_skill_capability(path, current_user, request, agent_name, *, include_ancestors=False):
    from dependencies import capability_refusal, enforce_agent_capability
    needed = _capabilities_for_path(path, include_ancestors=include_ancestors)
    # A capability the key lacks goes first, so a refused call never records a
    # use of the other one (trinity-enterprise#871).
    needed.sort(key=lambda cap: capability_refusal(current_user, cap) is None)
    for capability in needed:
        await enforce_agent_capability(request, current_user, capability, target=agent_name,
                                       owner_bound=True)


# trinity-enterprise#820: a hard link to a credential file (made by the agent
# on request in chat) is a second name for it that no path pattern can see.
# The agent server reports the link count of the file it opened; below the
# owner tier a file with more than one name is not served. A pre-#820 image
# sends no count and is served as before until it restarts.
_NLINK_HEADER = "X-File-Nlink"
_HARDLINK_MESSAGE = (
    "This file has more than one name on disk, so it may be a credential under "
    "another name. Ask the agent's owner or an admin to open it."
)


async def _refuse_hardlinked_read(response, request, current_user, agent_name, path) -> None:
    try:
        nlink = int(response.headers.get(_NLINK_HEADER, "1"))
    except (TypeError, ValueError):
        nlink = 1
    if nlink <= 1 or _passes_owner_tier(current_user, agent_name):
        return
    await _audit_read("file_read_refused", request, current_user, agent_name, path, 403, "hardlink")
    raise HTTPException(status_code=403, detail={
        "code": "hardlinked_file", "message": _HARDLINK_MESSAGE, "path": _normalize_user_path(path),
    })


async def list_agent_files_logic(
    agent_name: str,
    path: str,
    current_user: User,
    request: Request,
    show_hidden: bool = False
) -> dict:
    """
    List files in the agent's workspace directory.
    Returns a flat list of files with metadata (name, size, modified date).

    Args:
        agent_name: Name of the agent
        path: Directory path to list
        current_user: Current authenticated user
        request: HTTP request object
        show_hidden: If True, include hidden files (starting with .)
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # ent#820: below the owner tier the list is projected — a share holder
    # gets no hidden files and cannot list a hidden or credential directory.
    _refuse_invalid_path(path)
    tier = await _enforce_tier(_policy.LIST, path, current_user, request, agent_name, "file_list")
    denied = await _refuse_denied_path(path, current_user, request, agent_name, "file_list")
    hidden_withheld = tier == _policy.SHARE
    if hidden_withheld:
        show_hidden = False

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)
    if container.status != "running":
        raise HTTPException(status_code=400, detail="Agent must be running to browse files")

    try:
        # Call agent's internal file listing API with retry
        response = await agent_http_request(
            agent_name,
            "GET",
            "/api/files",
            # ent#820: send the path the checks above approved, not the raw input
            params={"path": _normalize_user_path(path), "show_hidden": str(show_hidden).lower()},
            **_denied_headers(denied),
            max_retries=3,
            retry_delay=1.0,
            timeout=30.0
        )
        if response.status_code == 200:
            data = response.json()
            if denied:
                data["tree"], data["total_files"] = _without_denied(data.get("tree") or [], denied)
            locks = await asyncio.to_thread(_command_locks, agent_name, tier)
            _project_tree(data.get("tree") or [], tier, locks, _listed_run_folders(data, tier))
            data["tier"] = tier
            data["hidden_withheld"] = hidden_withheld
            return data
        else:
            await _raise_if_denied(response, request, current_user, agent_name, path, "file_list")
            raise _agent_failure(response, "Failed to list files")
    except httpx.ConnectError:
        # Agent server not ready - return 503 so tests can skip
        raise HTTPException(
            status_code=503,
            detail="Agent server not ready. The agent may still be starting up."
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="File listing timed out")
    except HTTPException:
        raise
    except Exception as e:
        # #4284: the #1917 pattern — class name out, full exception to the log.
        logger.error("Failed to list files for agent %s", agent_name, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to list files ({e.__class__.__name__} — details in backend logs)",
        )


async def download_agent_file_logic(
    agent_name: str,
    path: str,
    current_user: User,
    request: Request
) -> PlainTextResponse:
    """
    Download a file from the agent's workspace.
    Returns the file content as plain text.
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # ent#819: a NUL byte names no file; credential paths take the owner tier.
    _refuse_invalid_path(path)
    await _enforce_owner_tier_read(path, current_user, request, agent_name)
    denied = await _refuse_denied_path(path, current_user, request, agent_name, "file_read")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)
    if container.status != "running":
        raise HTTPException(status_code=400, detail="Agent must be running to download files")

    # ent#819: below the owner tier, only an agent on the current image is read.
    await _refuse_below_owner_on_unverified_image(container, current_user, agent_name, path)

    try:
        # Call agent's internal file download API with retry
        response = await agent_http_request(
            agent_name,
            "GET",
            "/api/files/download",
            # ent#819: send the path the checks above approved, not the raw input
            params={"path": _normalize_user_path(path)},
            **_denied_headers(denied),
            max_retries=3,
            retry_delay=1.0,
            timeout=60.0
        )
        if response.status_code == 200:
            await _refuse_hardlinked_read(response, request, current_user, agent_name, path)
            return PlainTextResponse(content=response.text)
        else:
            await _raise_if_denied(response, request, current_user, agent_name, path, "file_read")
            await _raise_if_link_refusal(response, request, current_user, agent_name, path)
            raise _agent_failure(response, "Failed to download file")
    except httpx.ConnectError:
        # Agent server not ready - return 503 so tests can skip
        raise HTTPException(
            status_code=503,
            detail="Agent server not ready. The agent may still be starting up."
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="File download timed out")
    except HTTPException:
        raise
    except Exception as e:
        # #4284: the #1917 pattern — class name out, full exception to the log.
        logger.error("Failed to download file for agent %s", agent_name, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to download file ({e.__class__.__name__} — details in backend logs)",
        )


async def delete_agent_file_logic(
    agent_name: str,
    path: str,
    current_user: User,
    request: Request
) -> dict:
    """
    Delete a file or directory from the agent's workspace.
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and _may_reach_for_path(current_user, agent_name, path, include_ancestors=True)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # ent#596: a write into the skills dir needs the skill-management capability.
    await _require_skill_capability(path, current_user, request, agent_name, include_ancestors=True)

    # trinity-enterprise#792: the write deny list applies to DELETE too, and to
    # any directory that holds a protected path.
    _refuse_invalid_path(path)
    if not _is_user_deletable_path(path):
        logger.warning(
            "File delete blocked at backend deny-list: agent=%s path=%s user=%s",
            agent_name, path, current_user.username,
        )
        raise HTTPException(
            status_code=403,
            detail=f"Cannot delete protected path: {path}"
        )
    # ent#820: instructions, skills and files that run code take the owner tier.
    tier = await _enforce_tier(_policy.DELETE, path, current_user, request, agent_name, "file_delete")
    denied = await _refuse_denied_path(path, current_user, request, agent_name, "file_delete", above=True)

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)
    if container.status != "running":
        raise HTTPException(status_code=400, detail="Agent must be running to delete files")
    _refuse_read_only_mount(container, path, include_descendants=True)
    verified = await _refuse_share_write_on_unverified_image(container, current_user, agent_name, path, tier)

    try:
        # Call agent's internal file delete API with retry
        response = await agent_http_request(
            agent_name,
            "DELETE",
            "/api/files",
            # ent#792: send the path the checks above approved, not the raw input.
            # trinity-enterprise#1637: and the caller's tier, for the folders
            # only the agent server can see a link leading into.
            params={"path": _normalize_user_path(path), "tier": tier},
            **_denied_headers(denied),
            max_retries=3,
            retry_delay=1.0,
            timeout=30.0
        )
        if response.status_code == 200:
            result = response.json()
            await _audit_mutation("file_delete", request, current_user, agent_name, path, 200, tier,
                                  unverified_image=not verified)
            return result
        else:
            await _raise_if_denied(response, request, current_user, agent_name, path, "file_delete")
            await _audit_agent_refusal("file_delete", response, request, current_user, agent_name, path, tier)
            raise _agent_failure(response, "Failed to delete", agent_detail=True)
    except httpx.ConnectError:
        # Agent server not ready - return 503 so tests can skip
        raise HTTPException(
            status_code=503,
            detail="Agent server not ready. The agent may still be starting up."
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="File deletion timed out")
    except HTTPException:
        raise
    except Exception as e:
        # #4284: the #1917 pattern — class name out, full exception to the log.
        logger.error("Failed to delete file for agent %s", agent_name, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete file ({e.__class__.__name__} — details in backend logs)",
        )


async def preview_agent_file_logic(
    agent_name: str,
    path: str,
    current_user: User,
    request: Request
) -> StreamingResponse:
    """
    Get file with proper MIME type for preview.
    Streams the response from the agent container.
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # ent#819: a NUL byte names no file; credential paths take the owner tier.
    _refuse_invalid_path(path)
    await _enforce_owner_tier_read(path, current_user, request, agent_name)
    denied = await _refuse_denied_path(path, current_user, request, agent_name, "file_read")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)
    if container.status != "running":
        raise HTTPException(status_code=400, detail="Agent must be running to preview files")

    # ent#819: below the owner tier, only an agent on the current image is read.
    await _refuse_below_owner_on_unverified_image(container, current_user, agent_name, path)

    try:
        # Call agent's internal file preview API with retry
        response = await agent_http_request(
            agent_name,
            "GET",
            "/api/files/preview",
            # ent#819: send the path the checks above approved, not the raw input
            params={"path": _normalize_user_path(path)},
            **_denied_headers(denied),
            max_retries=3,
            retry_delay=1.0,
            timeout=30.0
        )
        if response.status_code != 200:
            await _raise_if_denied(response, request, current_user, agent_name, path, "file_read")
            await _raise_if_link_refusal(response, request, current_user, agent_name, path)
            raise _agent_failure(response, "Failed to preview", agent_detail=True)

        await _refuse_hardlinked_read(response, request, current_user, agent_name, path)
        content_type = response.headers.get("content-type", "application/octet-stream")
        content_disposition = response.headers.get("content-disposition")

        # For small files, return directly
        return StreamingResponse(
            iter([response.content]),
            media_type=content_type,
            headers={"Content-Disposition": content_disposition} if content_disposition else {}
        )

    except httpx.ConnectError:
        # Agent server not ready - return 503 so tests can skip
        raise HTTPException(
            status_code=503,
            detail="Agent server not ready. The agent may still be starting up."
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="File preview timed out")
    except HTTPException:
        raise
    except Exception as e:
        # #4284: the #1917 pattern — class name out, full exception to the log.
        logger.error("Failed to preview file for agent %s", agent_name, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to preview file ({e.__class__.__name__} — details in backend logs)",
        )


async def update_agent_file_logic(
    agent_name: str,
    path: str,
    content: str,
    current_user: User,
    request: Request
) -> dict:
    """
    Update a file's content in the agent's workspace.

    Args:
        agent_name: Name of the agent
        path: File path to update
        content: New file content
        current_user: Current authenticated user
        request: HTTP request object
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and _may_reach_for_path(current_user, agent_name, path)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # ent#596: a write into the skills dir needs the skill-management capability.
    await _require_skill_capability(path, current_user, request, agent_name)

    # AISEC-C2 / #590: backend-side deny check before proxying to the agent.
    # Stops the .mcp.json RCE escalation at the platform boundary; the
    # agent-server still re-validates as defense in depth.
    _refuse_invalid_path(path)
    if not _is_user_writable_path(path):
        logger.warning(
            "File write blocked at backend deny-list: agent=%s path=%s user=%s",
            agent_name, path, current_user.username,
        )
        raise HTTPException(
            status_code=403,
            detail=f"Cannot edit protected path: {path}"
        )
    # ent#820: instructions, skills and files that run code take the owner tier.
    tier = await _enforce_tier(_policy.WRITE, path, current_user, request, agent_name, "file_write")
    denied = await _refuse_denied_path(path, current_user, request, agent_name, "file_write")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)
    if container.status != "running":
        raise HTTPException(status_code=400, detail="Agent must be running to update files")
    _refuse_read_only_mount(container, path)
    verified = await _refuse_share_write_on_unverified_image(container, current_user, agent_name, path, tier)

    try:
        # Call agent's internal file update API with retry
        response = await agent_http_request(
            agent_name,
            "PUT",
            "/api/files",
            # ent#792: send the path the checks above approved, not the raw input
            params={"path": _normalize_user_path(path), "tier": tier},
            **_denied_headers(denied),
            json={"content": content},
            max_retries=3,
            retry_delay=1.0,
            timeout=60.0
        )
        if response.status_code == 200:
            result = response.json()
            await _audit_mutation("file_write", request, current_user, agent_name, path, 200, tier,
                                  unverified_image=not verified)
            return result
        else:
            await _raise_if_denied(response, request, current_user, agent_name, path, "file_write")
            await _audit_agent_refusal("file_write", response, request, current_user, agent_name, path, tier)
            raise _agent_failure(response, "Failed to update", agent_detail=True)
    except httpx.ConnectError:
        # Agent server not ready - return 503 so tests can skip
        raise HTTPException(
            status_code=503,
            detail="Agent server not ready. The agent may still be starting up."
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="File update timed out")
    except HTTPException:
        raise
    except Exception as e:
        # #4284: the #1917 pattern — class name out, full exception to the log.
        logger.error("Failed to update file for agent %s", agent_name, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update file ({e.__class__.__name__} — details in backend logs)",
        )


async def create_agent_folder_logic(
    agent_name: str,
    path: str,
    current_user: User,
    request: Request
) -> dict:
    """
    Create a new directory in the agent's workspace.

    Args:
        agent_name: Name of the agent
        path: Directory path to create
        current_user: Current authenticated user
        request: HTTP request object
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and _may_reach_for_path(current_user, agent_name, path)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # ent#596: a write into the skills dir needs the skill-management capability.
    await _require_skill_capability(path, current_user, request, agent_name)

    # AISEC-C2 / #590: backend-side deny check before proxying to the agent.
    # Same deny-list used for file writes — a folder under a credential /
    # Trinity-managed path is still a write into that path. The agent-server
    # re-validates as defense in depth.
    _refuse_invalid_path(path)
    if not _is_user_writable_path(path):
        logger.warning(
            "Folder create blocked at backend deny-list: agent=%s path=%s user=%s",
            agent_name, path, current_user.username,
        )
        raise HTTPException(
            status_code=403,
            detail=f"Cannot create folder in protected path: {path}"
        )
    # ent#820: a folder is a write; the same tier as PUT.
    tier = await _enforce_tier(_policy.WRITE, path, current_user, request, agent_name, "file_mkdir")
    denied = await _refuse_denied_path(path, current_user, request, agent_name, "file_mkdir")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)
    if container.status != "running":
        raise HTTPException(status_code=400, detail="Agent must be running to create folders")
    _refuse_read_only_mount(container, path)
    verified = await _refuse_share_write_on_unverified_image(container, current_user, agent_name, path, tier)

    try:
        # Call agent's internal mkdir API with retry
        response = await agent_http_request(
            agent_name,
            "POST",
            "/api/files/mkdir",
            # ent#792: send the path the checks above approved, not the raw input
            params={"path": _normalize_user_path(path), "tier": tier},
            **_denied_headers(denied),
            max_retries=3,
            retry_delay=1.0,
            timeout=30.0
        )
        if response.status_code == 200:
            result = response.json()
            await _audit_mutation("file_mkdir", request, current_user, agent_name, path, 200, tier,
                                  unverified_image=not verified)
            return result
        else:
            await _raise_if_denied(response, request, current_user, agent_name, path, "file_mkdir")
            await _audit_agent_refusal("file_mkdir", response, request, current_user, agent_name, path, tier)
            raise _agent_failure(response, "Failed to create folder", agent_detail=True)
    except httpx.ConnectError:
        # Agent server not ready - return 503 so tests can skip
        raise HTTPException(
            status_code=503,
            detail="Agent server not ready. The agent may still be starting up."
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Folder creation timed out")
    except HTTPException:
        raise
    except Exception as e:
        # #4284: the #1917 pattern — class name out, full exception to the log.
        logger.error("Failed to create folder for agent %s", agent_name, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create folder ({e.__class__.__name__} — details in backend logs)",
        )
