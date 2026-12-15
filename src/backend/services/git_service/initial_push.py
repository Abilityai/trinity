"""Initialize's GitLab-shaped half (§11.22): the host pin, the first commit's
message, and the commit-and-push path that never pushes the default branch.

A sibling module rather than more of `provisioning.py`, which sits at the
#1028 size threshold (the `ref_probes` precedent). Provisioning's own names
(`GitInitResult`, the step timeout, the agent-server check) are read through
the module object at call time, so a patch on `provisioning` still reaches
them here.
"""
import logging
import re
import shlex
from typing import Optional, Tuple

from utils import git_host_settings
from services.docker_service import execute_command_in_container

from . import gitignore, provisioning, remotes

logger = logging.getLogger(__name__)

_UNSAFE_IN_WRAPPER = re.compile(r"[\"'`$\\\r\n]")
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")


def initial_commit_command() -> str:
    """`git commit` for Initialize's first commit, safe inside the `bash -c "cd <dir> && <cmd>"`
    wrapper. docker-py shlex-splits that string and bash parses the result;
    the double quotes the message used to carry ended the wrapper's quoting,
    so git received `-m Initial` and the `|| echo` fallback never reached
    bash. The message is single-quoted, and characters that would end either
    level of quoting are dropped rather than escaped."""
    message = _UNSAFE_IN_WRAPPER.sub("", "Initial commit from Trinity Agent")
    return f"git commit -m '{message}' || echo 'Nothing to commit'"


async def pin_target_host(agent_name: str, base_url: Optional[str]) -> Tuple[str, Optional[str]]:
    """Resolve the host the repo lives on (default: the platform base) and,
    for a host other than github.com, pin it in the running container BEFORE
    the token sweep probes the helper: the container's baked
    TRINITY_GIT_BASE_URL may name another host (an agent created without git,
    or from a github.com template on a GitLab platform), and the helper
    answers for one host only. Returns `(base, error)`; error is None on
    success."""
    target = git_host_settings.normalize_base_url(base_url) or git_host_settings.platform_base_url()
    if target == git_host_settings.GITHUB_BASE_URL:
        return target, None
    if await remotes.pin_container_git_base_url(agent_name, target):
        return target, None
    return target, (
        "Could not record the git host in the agent container, so its "
        f"credential helper would not answer for {git_host_settings.host_of(target)}. "
        "Nothing was changed."
    )


def never_push_enabled(explicit: Optional[bool]) -> bool:
    """The caller's choice, else TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH."""
    return git_host_settings.never_push_default_branch() if explicit is None else explicit


async def initialize_without_default_branch_push(
    *,
    agent_name: str,
    container_name: str,
    git_dir: str,
    commit_cmd: str,
    default_branch: str,
    working_branch: Optional[str],
    create_working_branch: bool,
) -> "provisioning.GitInitResult":
    """Initialize's commit-and-push half when the default branch is never
    pushed (§11.22 — protected default branches, GitLab's default).

    * remote default branch exists → the workspace is committed on top of it
      locally (history preserved) and only the working branch is pushed;
    * remote is empty → the workspace is committed locally and only the
      working branch is pushed.

    Nothing is force-pushed. Unlike the default path, the working-branch push
    IS the push here, so its failure fails the initialization.
    """
    if working_branch is None:
        if not create_working_branch:
            return provisioning.GitInitResult(
                success=False,
                git_dir=git_dir,
                error="A working branch is required when the default branch is never pushed",
            )
        working_branch = provisioning.generate_working_branch(
            agent_name, provisioning.generate_instance_id())

    # The default branch comes from the provider API, i.e. from whoever owns the
    # project, and git allows quote, `$` and backtick in a ref name. These
    # commands pass through two parsers (docker-py's shlex split, then bash),
    # so only plain ref characters are accepted rather than escaped.
    for ref in (default_branch, working_branch):
        if not _SAFE_REF.match(ref or ""):
            return provisioning.GitInitResult(
                success=False,
                git_dir=git_dir,
                error="Branch name has characters Trinity does not pass to a shell: "
                      + repr(ref)[:80],
            )
    branch_ref = shlex.quote(default_branch)
    check = await execute_command_in_container(
        container_name=container_name,
        command=f'bash -c "cd {git_dir} && git rev-parse --verify origin/{branch_ref}"',
        timeout=10,
    )
    remote_has_default = check.get("exit_code", 1) == 0

    commands = []
    if remote_has_default:
        commands.append(f"git reset origin/{branch_ref}")
    commands += [
        "git add .",
        gitignore.CONTAINER_ONLY_SETTINGS_GUARD,  # ent#708
        commit_cmd,
        f"git checkout -b {shlex.quote(working_branch)}",
        f"git push -u origin {shlex.quote(working_branch)}",
    ]
    for cmd in commands:
        result = await execute_command_in_container(
            container_name=container_name,
            command=f'bash -c "cd {git_dir} && {cmd}"',
            timeout=provisioning.GIT_INIT_STEP_TIMEOUT_S,
        )
        if result.get("timed_out"):
            return provisioning.GitInitResult(success=False, git_dir=git_dir, error=(
                f"Git command timed out after {provisioning.GIT_INIT_STEP_TIMEOUT_S}s: {cmd}"))
        if result.get("exit_code", 0) != 0:
            output = result.get("output", "")
            if "Nothing to commit" not in output:
                return provisioning.GitInitResult(
                    success=False,
                    git_dir=git_dir,
                    error=f"Git command failed: {cmd}\nOutput: {output}",
                )

    verify = await execute_command_in_container(
        container_name=container_name,
        command=f'bash -c "cd {git_dir} && git rev-parse --git-dir"',
        timeout=5,
    )
    if verify.get("exit_code", 0) != 0:
        return provisioning.GitInitResult(
            success=False, git_dir=git_dir, error="Git initialization verification failed"
        )
    seen_by_agent = await provisioning._agent_server_sees_repo(agent_name)
    if seen_by_agent is False:
        return provisioning.GitInitResult(
            success=False,
            git_dir=git_dir,
            error=(
                f"the agent server cannot see the repository at {git_dir}: it "
                "reads /home/developer, so sync, log and the git panel would all "
                "report 'not enabled' (#2938)"
            ),
        )
    logger.info(
        "Git initialized in %s without pushing %s (remote default present=%s); "
        "pushed working branch %s",
        git_dir, default_branch, remote_has_default, working_branch,
    )
    return provisioning.GitInitResult(success=True, git_dir=git_dir, working_branch=working_branch)
