"""
GitHub PAT propagation service (#211).

Pushes the global GitHub PAT to running agents when it is updated in Settings,
so agents pick up the new token without a restart.

Eligibility rules:
- Agent container must be running.
- Agent must NOT have a per-agent PAT (#347) configured — those override the global
  and are managed separately.
- Agent must either have a Trinity-managed git config (a `github_repo`) OR already
  carry a `GITHUB_PAT` line in its `.env`. Agents with neither never set up GitHub
  and are skipped, so a rotation does not spray the token into containers that
  have no use for it.

#1967 — WHAT ROTATION ACTUALLY REQUIRES
---------------------------------------
Two independent gaps each fully defeated a global rotation, and both existed
because this path and the per-agent path (`propagate_pat_to_single_agent`, #1264)
had drifted apart:

1. **The eligibility gate was `.env`-shaped.** It required an existing
   `GITHUB_PAT` line, so an agent provisioned from a GitHub template — which
   ships `.env.example` and no `.env` — skipped as `skipped_no_pat`. On a fleet
   of such agents, *every* agent skipped and the endpoint still answered
   `success: true`.

2. **`.env` was not where git authenticated from.** Clones were created as
   `https://oauth2:<PAT>@github.com/<org>/<repo>.git` and that URL was persisted
   in `.git/config` on the workspace volume. Rewriting `.env` changed nothing
   for the running `git` process. Only re-templating the remote restored
   fetch/push before a restart — which the per-agent path already did and this
   one did not.

So the `.env` write was the *next-start* fix and the remote rewrite was the
*now* fix, and a rotation needed both. `_apply_pat_to_agent` below is the single
body both paths call, so the next divergence has to be deliberate.

ent#615 — THE PREMISE OF (2) IS NOW INVERTED, DELIBERATELY
----------------------------------------------------------
Remotes carry no credential at all. Git resolves one per operation through the
`trinity` credential helper, whose ladder is **`.env` first**, baked
`Config.Env` second. So the `.env` write is now the *now* fix — which is
exactly why the helper reads it first: a rotation does not recreate the
container, so `Config.Env` keeps the REVOKED token until the next recreate,
and a baked-env-first ladder would authenticate with it forever.

`update_remote_pat` is still the load-bearing half and both paths still call
it, but its job flipped: it places the credential (writing `.env` over
`docker exec`, which works while the agent server is wedged, restarting or OOM
— unlike `_apply_pat_to_env`, which raises) and then makes the URL
credential-less, refusing to touch the URL if nothing resolves.
"""
import asyncio
import logging
import re
from typing import List

import httpx

from database import db
from models import AgentPropagationStatus, GithubPatPropagationResult
from services import agent_env_read
from services.agent_auth import build_agent_auth_headers
from services.docker_service import list_all_agents_fast, get_agent_container
from services.github_token_provider import BROKER_ENV

logger = logging.getLogger(__name__)

AGENT_HTTP_TIMEOUT_SECONDS = 30.0

# Matches a GITHUB_PAT line in an agent's .env, ignoring leading whitespace.
# Captures everything up to (and including) the newline so we can replace cleanly.
_GITHUB_PAT_LINE_RE = re.compile(r'(?m)^[ \t]*GITHUB_PAT=.*$')

# #1574: the same managed token also authenticates the `gh` CLI + REST API, which
# read GH_TOKEN/GITHUB_TOKEN. The no-restart propagation keeps all three in sync in
# the agent's .env so a next-start / .env-sourcing shell has them too (the live git
# remote-URL rewrite remains the load-bearing immediate fix — see the callers).
_TOKEN_ENV_KEYS = ("GITHUB_PAT", "GH_TOKEN", "GITHUB_TOKEN")


def _format_pat_line(pat: str, key: str = "GITHUB_PAT") -> str:
    """Format a `KEY="value"` .env line matching the agent's own .env writer.

    The agent writes credentials through `execution_env.format_env_line`, which
    escapes the ESCAPE CHARACTER first and then the quote (#2023). This is a
    SECOND writer of the same file, read back by the same reader, so it must
    stay byte-identical — the docstring previously asserted a parity that
    escaping only `"` did not have, and runs of two or more backslashes decoded
    wrong. Backend code cannot import the agent-side module (different image),
    so the contract is held by a parity test over a shared corpus
    (`tests/unit/test_2023_env_quote_round_trip.py`) rather than a shared call.
    """
    if "\n" in pat or "\r" in pat:
        raise ValueError(
            f"value for {key!r} contains a newline or carriage return; "
            ".env is line-oriented and such a value would define an extra key"
        )
    escaped = pat.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"'


def _patch_env_github_pat(env_content: str, new_pat: str) -> str:
    """Return env_content with GITHUB_PAT (and the #1574 gh mirrors) set to
    ``new_pat`` — EVERY occurrence replaced in place if present, else appended.

    Every occurrence, not the first (#2016). `count=1` left a second
    ``GITHUB_PAT=`` line untouched, and the agent's own ``.env`` reader is
    **last-wins** — so on a file carrying a duplicate the rotation wrote the new
    token to line 1, the revoked token survived below it, and the agent went on
    authenticating with the revoked one while the rotation reported the agent as
    ``updated``. That is the same silent-success failure #1967 exists to close,
    reached by a different route.

    The duplicate is not created here (this function appends only when the key
    is absent). It arrives from the paths that can also write the file: an agent
    editing its own ``.env`` (#1999), an operator appending over SSH or
    ``docker exec``, or a restored/hand-merged file.

    Duplicates are levelled, not de-duplicated. After this every copy carries
    the same value, so last-wins reads the right token whichever line it lands
    on, and the file keeps whatever structure the operator gave it — removing
    lines would be a second behaviour change for no correctness gain.
    """
    out = env_content
    for key in _TOKEN_ENV_KEYS:
        line_re = re.compile(rf'(?m)^[ \t]*{key}=.*$')
        new_line = _format_pat_line(new_pat, key)
        if line_re.search(out):
            # `lambda _: new_line`, NOT the string itself (#2017). `re.sub`
            # parses a replacement STRING for escapes, so a token carrying a
            # backslash was read as a group reference: `ghp_a\g<1>b` raised
            # `re.error: invalid group reference`, and `\1`/`\s` likewise —
            # aborting that agent's rotation with a message about regex syntax.
            # A callable replacement is inserted verbatim, which is what a
            # credential value always needs.
            #
            # No `count=`: every matching line is replaced. #2016 levels
            # duplicate PAT lines so last-wins reads the new token whichever
            # copy it lands on, and this function's docstring states it. The
            # pre-rebase branch carried `count=1`, which would have left every
            # duplicate after the first holding the OLD token — reinstating the
            # #2016 bug as a side effect of fixing #2017.
            out = line_re.sub(lambda _match: new_line, out)
        else:
            suffix = "" if (out == "" or out.endswith("\n")) else "\n"
            out = f"{out}{suffix}{new_line}\n"
    return out


def _env_has_github_pat(env_content: str) -> bool:
    return bool(_GITHUB_PAT_LINE_RE.search(env_content))


async def _apply_pat_to_env(
    client: httpx.AsyncClient,
    agent_name: str,
    base_url: str,
    pat: str,
    *,
    add_if_missing: bool,
) -> str:
    """Read an agent's ``.env``, patch the ``GITHUB_PAT`` line, write it back.

    Shared by the global-PAT path (:func:`_propagate_to_agent`, ``add_if_missing
    =False`` — skip agents that never set up a token) and the per-agent path
    (:func:`propagate_pat_to_single_agent`, ``add_if_missing=True`` — the #1264
    case is a container with no ``GITHUB_PAT`` line yet). Returns ``"updated"``,
    ``"skipped_no_pat"`` or ``"skipped_env_unreadable"`` (trinity-enterprise#1073:
    the file is not text the agent handed back, so it is never rewritten); raises
    httpx errors for the caller to classify.
    """
    read_resp = await client.get(
        f"{base_url}/api/credentials/read",
        params={"paths": ".env"},
        timeout=AGENT_HTTP_TIMEOUT_SECONDS,
        headers=build_agent_auth_headers(agent_name),
    )
    read_resp.raise_for_status()
    # trinity-enterprise#1073: the write below replaces the whole file, so only
    # text or a file the agent PROVED absent may be patched. An unreadable or
    # non-UTF-8 `.env` used to read as "" and, with add_if_missing, was replaced
    # by a single GITHUB_PAT line — every other credential gone. It is skipped
    # here; `update_remote_pat` still places the token over docker exec (ent#615),
    # whose script keeps every other line and itself refuses a file that is not
    # UTF-8 text or that grep cannot read (exit 6/7), rather than emptying it.
    try:
        state, env_content = agent_env_read.classify_env_read(read_resp.json())
    except ValueError:
        state, env_content = agent_env_read.UNCONFIRMED, None
    if state in (agent_env_read.NOT_UTF8, agent_env_read.UNCONFIRMED):
        logger.warning("GITHUB_PAT .env write skipped for %s: .env not readable as text (%s)",
                       agent_name, state)
        return "skipped_env_unreadable"
    if state == agent_env_read.ABSENT:
        if not add_if_missing:
            return "skipped_no_pat"
    elif not _env_has_github_pat(env_content) and not add_if_missing:
        return "skipped_no_pat"

    patched = _patch_env_github_pat(env_content, pat)
    inject_resp = await client.post(
        f"{base_url}/api/credentials/inject",
        json={"files": {".env": patched}},
        timeout=AGENT_HTTP_TIMEOUT_SECONDS,
        headers=build_agent_auth_headers(agent_name),
    )
    inject_resp.raise_for_status()
    return "updated"


async def _apply_pat_to_agent(
    client: httpx.AsyncClient,
    agent_name: str,
    pat: str,
    *,
    add_if_missing: bool,
) -> tuple[str, bool]:
    """Apply ``pat`` to one running agent: `.env` write **and** live remote rewrite.

    #1967: the single shared body for both propagation paths. Previously the
    global path wrote only `.env` and the per-agent path did both, so a global
    rotation left every clone authenticating with the revoked token until its
    container was restarted — for as long as it stayed up.

    Returns ``(env_status, remote_updated)`` where ``env_status`` is
    ``"updated"`` or ``"skipped_no_pat"``. The `.env` write raises httpx errors
    for the caller to classify; the remote rewrite is best-effort by contract
    (`git_service.update_remote_pat` returns False rather than raising), because
    a container that cannot be exec'd into must not fail the whole rotation for
    the agents that can.

    ent#615: `update_remote_pat` now ALSO writes the same `.env` line over
    `docker exec`. Not redundant — this HTTP write is the one that runs
    `sync_process_env()`, and it is also the one that raises when the agent
    server is wedged, restarting or OOM, which is exactly when a rotation most
    needs to land. Two channels, one credential, and the exec one is what makes
    the remote rewrite safe to attempt at all.
    """
    from services import git_service

    env_status = await _apply_pat_to_env(
        client, agent_name, f"http://agent-{agent_name}:8000", pat,
        add_if_missing=add_if_missing,
    )

    # The load-bearing half. Only meaningful for an agent whose clone Trinity
    # templated in the first place — `update_remote_pat` no-ops without a repo.
    # ent#615: what it does there is place the credential and make the URL
    # credential-LESS, refusing to touch the URL when nothing resolves.
    git_config = db.get_git_config(agent_name)
    github_repo = git_config.github_repo if git_config else None
    remote_updated = (
        await git_service.update_remote_pat(agent_name, pat, github_repo)
        if github_repo else False
    )
    return env_status, remote_updated


def _agent_has_git_config(agent_name: str) -> bool:
    """True when Trinity manages a GitHub repo for this agent.

    #1967: the eligibility signal that replaces "the `.env` already has a
    `GITHUB_PAT` line". A template-provisioned agent has a git config from the
    moment it is created but no `.env` until something writes one, which is
    exactly the population the old gate excluded.
    """
    try:
        git_config = db.get_git_config(agent_name)
        return bool(git_config and git_config.github_repo)
    except Exception:  # noqa: BLE001 — eligibility must not break the rotation
        logger.warning("could not read git config for %s", agent_name, exc_info=True)
        return False


async def propagate_pat_to_single_agent(agent_name: str, pat: str) -> dict:
    """Push a newly-set per-agent PAT into a running container with no restart (#1264).

    Adds the ``GITHUB_PAT`` line when absent (the #1264 case is a container
    created without any token) and re-templates the live git remote so the frozen
    empty-password remote is fixed immediately and fetch/push work. The live git
    process authenticates from the remote URL (not the env var), so
    ``remote_updated`` is the load-bearing part of the immediate fix; the ``.env``
    write only takes effect on the next restart.

    Best-effort and non-fatal: a stopped agent picks the PAT up on next start via
    the relaxed lifecycle injection + the startup.sh self-heal. Returns a small
    status dict for the set-PAT API response.
    """
    # #1264 review: query the single container instead of enumerating the fleet.
    # get_agent_container is a module-level import (above) so it's patchable as a
    # stable module global, not resolved from sys.modules at call time.
    container = get_agent_container(agent_name)
    if container is None or container.status != "running":
        return {"applied": False, "reason": "agent_not_running"}

    env_updated = False
    remote_updated = False
    async with httpx.AsyncClient(timeout=AGENT_HTTP_TIMEOUT_SECONDS) as client:
        try:
            # #1967: now the shared body. The remote rewrite used to sit outside
            # this try, so it still ran when the `.env` write failed — preserved
            # below by catching only the `.env` error and continuing.
            env_status, remote_updated = await _apply_pat_to_agent(
                client, agent_name, pat, add_if_missing=True
            )
            env_updated = env_status == "updated"
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            logger.warning("single-agent PAT .env inject failed for %s: %s", agent_name, e)
            # The .env write is the half that failed; the remote rewrite is the
            # load-bearing one and is independent of it, so still attempt it.
            from services import git_service

            git_config = db.get_git_config(agent_name)
            github_repo = git_config.github_repo if git_config else None
            remote_updated = (
                await git_service.update_remote_pat(agent_name, pat, github_repo)
                if github_repo else False
            )

    return {
        "applied": env_updated or remote_updated,
        "env_updated": env_updated,
        "remote_updated": remote_updated,
    }


async def _propagate_to_agent(
    agent_name: str,
    new_pat: str,
    client: httpx.AsyncClient,
) -> AgentPropagationStatus:
    """Apply the new global PAT to one agent: `.env` + live remote (global path).

    #1967: `add_if_missing` is now derived per agent rather than hard-coded
    False. An agent Trinity manages a repo for GETS the line written even when
    its `.env` does not exist — that is the template-provisioned population the
    old gate silently excluded. An agent with no git config keeps the
    conservative behaviour (update an existing line, never create one), so a
    rotation still does not inject the token into containers that have no use
    for it.
    """
    has_git = _agent_has_git_config(agent_name)
    try:
        status, remote_updated = await _apply_pat_to_agent(
            client, agent_name, new_pat, add_if_missing=has_git
        )
        return AgentPropagationStatus(
            agent_name=agent_name, status=status, remote_updated=remote_updated
        )
    except httpx.HTTPStatusError as e:
        error = f"agent returned {e.response.status_code}: {e.response.text[:200]}"
        logger.warning("GITHUB_PAT propagation failed for %s: %s", agent_name, error)
        return AgentPropagationStatus(
            agent_name=agent_name, status="failed", error=error
        )
    except httpx.RequestError as e:
        error = f"connection error: {e}"
        logger.warning("GITHUB_PAT propagation failed for %s: %s", agent_name, error)
        return AgentPropagationStatus(
            agent_name=agent_name, status="failed", error=error
        )


async def propagate_github_pat(new_pat: str) -> GithubPatPropagationResult:
    """Propagate a new global GitHub PAT to all eligible running agents.

    Per-agent failures are captured in the result; they do not raise.
    """
    running_agents = [a for a in list_all_agents_fast() if a.status == "running"]

    targets: List[str] = []
    pre_skipped: List[AgentPropagationStatus] = []
    unreadable: List[AgentPropagationStatus] = []

    from services.agent_service.lifecycle import _app_working_branch

    for agent in running_agents:
        if db.has_agent_github_pat(agent.name):
            pre_skipped.append(
                AgentPropagationStatus(
                    agent_name=agent.name, status="skipped_per_agent_pat"
                )
            )
            continue
        # trinity-enterprise#1278: a broker container fetches a repo-scoped
        # token per operation. Writing the platform PAT into its `.env` would
        # hand it the wider credential it was started without.
        # A container that cannot be read may be one of them, so it gets nothing.
        container = await asyncio.to_thread(get_agent_container, agent.name)
        env = container.attrs.get("Config", {}).get("Env") if container else None
        if env is None:
            logger.warning(
                "GITHUB_PAT not propagated to %s: its container could not be read", agent.name
            )
            unreadable.append(
                AgentPropagationStatus(
                    agent_name=agent.name, status="failed",
                    error="container could not be read; token not written",
                )
            )
            continue
        if f"{BROKER_ENV}=1" in env:
            pre_skipped.append(
                AgentPropagationStatus(agent_name=agent.name, status="skipped_token_broker")
            )
            continue
        # trinity-enterprise#1279: a working branch created through the GitHub
        # App never holds the platform PAT, including while its repo is not
        # covered and its container has neither the PAT nor the broker flag.
        # The row decides, so a row that cannot be read gets nothing.
        try:
            app_working_branch = _app_working_branch(
                await asyncio.to_thread(db.get_git_config, agent.name)
            )
        except Exception:  # noqa: BLE001 — one agent must not break the rotation
            logger.warning(
                "GITHUB_PAT not propagated to %s: its git config could not be read",
                agent.name, exc_info=True,
            )
            unreadable.append(
                AgentPropagationStatus(
                    agent_name=agent.name, status="failed",
                    error="git config could not be read; token not written",
                )
            )
            continue
        if app_working_branch:
            pre_skipped.append(
                AgentPropagationStatus(agent_name=agent.name, status="skipped_app_working_branch")
            )
            continue
        targets.append(agent.name)

    updated: List[str] = []
    skipped: List[AgentPropagationStatus] = list(pre_skipped)
    failed: List[AgentPropagationStatus] = list(unreadable)
    remotes_updated = 0

    if targets:
        async with httpx.AsyncClient() as client:
            results = await asyncio.gather(
                *(_propagate_to_agent(name, new_pat, client) for name in targets),
                return_exceptions=True,
            )

        for name, result in zip(targets, results):
            if isinstance(result, BaseException):
                logger.exception(
                    "Unexpected error propagating GITHUB_PAT to %s", name
                )
                failed.append(
                    AgentPropagationStatus(
                        agent_name=name, status="failed", error=str(result)
                    )
                )
                continue

            # trinity-enterprise#1073: an agent whose `.env` the HTTP write
            # skipped (not readable as text) can still have the token LAND —
            # `update_remote_pat` places it over docker exec, in place, and
            # re-templates the remote. That agent is reached; dropping it into
            # `skipped` reported "0 of N, keep the previous token" for a
            # rotation that worked.
            if result.status == "updated" or (
                result.status == "skipped_env_unreadable" and result.remote_updated
            ):
                updated.append(result.agent_name)
                if result.remote_updated:
                    remotes_updated += 1
            elif result.status == "failed":
                failed.append(result)
            else:
                skipped.append(result)

    # #1967: log the shape an operator would otherwise only see in the response
    # body. A rotation that updated nothing on a non-empty fleet is the exact
    # silent failure this issue reports, and it deserves a WARNING in the
    # platform log — not just a green line in a Settings panel nobody is looking
    # at during an incident.
    if running_agents and not updated:
        logger.warning(
            "GitHub PAT rotation reached 0 of %d running agents "
            "(skipped=%d, failed=%d) — agents keep authenticating with the "
            "previous token until restarted",
            len(running_agents), len(skipped), len(failed),
        )
    elif updated and remotes_updated < len(updated):
        logger.warning(
            "GitHub PAT rotation updated %d agents but re-templated only %d "
            "live git remotes — the remainder keep using the previous token "
            "for git until restarted",
            len(updated), remotes_updated,
        )

    return GithubPatPropagationResult(
        total_running=len(running_agents),
        updated=updated,
        skipped=skipped,
        failed=failed,
        remotes_updated=remotes_updated,
    )
