# mcp: agents.ts (list_templates)
"""
Template routes for the Trinity backend.
"""
import asyncio

from fastapi import APIRouter, Depends, HTTPException

from models import User
from dependencies import get_current_user
from services import template_source_policy
from services.template_service import (
    get_all_templates,
    get_github_template,
    get_local_template,
)

router = APIRouter(prefix="/api/templates", tags=["templates"])


@router.get("")
async def list_templates(current_user: User = Depends(get_current_user)):
    """List available agent templates.

    Includes both local templates (bundled under `config/agent-templates/`,
    `id` prefix `local:`) and GitHub-configured templates (`id` prefix
    `github:`). Local templates always available without network; GitHub
    metadata is cached 10 min per repo. (#843)

    trinity-enterprise#591: for an agent key while the instance's template-source
    allowlist is set, each entry carries `allowed_for_agents` — whether this
    caller may create an agent from it. Absent otherwise (byte-identical).
    """
    # #4671: the catalog read resolves a host name and fetches from the network
    # when a cache has expired. This handler is a coroutine, so the read runs in
    # a thread: on the event loop it stopped the worker for as long as the
    # network took (11 s measured with a slow resolver).
    templates = await asyncio.to_thread(get_all_templates)
    templates.sort(key=lambda t: (t.get("priority", 100), t.get("display_name", "")))
    return template_source_policy.annotate_templates(current_user, templates)


@router.get("/{template_id:path}")
async def get_template(template_id: str, current_user: User = Depends(get_current_user)):
    """Get template details by id.

    Resolves both `github:owner/repo` and `local:<name>` ids. Uses
    `{template_id:path}` to capture slashes in GitHub ids.
    """
    if template_id.startswith("github:"):
        gh_template = await asyncio.to_thread(get_github_template, template_id)  # #4671
        if gh_template:
            return gh_template

    if template_id.startswith("local:"):
        local = await asyncio.to_thread(get_local_template, template_id)  # #4671
        if local:
            return local

    raise HTTPException(status_code=404, detail="Template not found")
