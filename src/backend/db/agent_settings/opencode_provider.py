"""The owner's own model provider for an OpenCode agent (trinity-enterprise#1385).

One provider an owner declares for the agent: an id (the part before ``/`` in
the agent's model) and the address of its OpenAI-compatible endpoint, stored as
JSON ``{"id": ..., "base_url": ...}`` in ``agent_ownership.opencode_provider``;
or, for one of OpenCode's built-in providers, the account, project, region or
instance to use there, as ``{"id": ..., "settings": {...}}``
(trinity-enterprise#1914).
NULL means none. The column is the one place the owner says "this agent uses my
own provider": the agent's ``.env`` cannot, because the agent can write it.

No key is stored here: a provider's key stays the agent's own credential in its
``.env`` (Invariant #12), and goes only where this column says.
Validation is the service's (`services/agent_opencode_provider_service.py`).
"""

import json

from sqlalchemy import and_, select, update

from ..engine import get_engine
from ..tables import agent_ownership


def _parse(raw) -> dict | None:
    """The stored provider, or None when unset or not the stored shape."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    provider_id, base_url, settings = value.get("id"), value.get("base_url"), value.get("settings")
    if not isinstance(provider_id, str):
        return None
    if isinstance(settings, dict) and all(isinstance(v, str) for v in settings.values()):
        return {"id": provider_id, "settings": settings}
    return {"id": provider_id, "base_url": base_url} if isinstance(base_url, str) else None


class OpenCodeProviderMixin:
    """Mixin for the owner's own OpenCode provider (trinity-enterprise#1385)."""

    def get_agent_opencode_provider(self, agent_name: str) -> dict | None:
        """``{"id", "base_url"}`` or ``{"id", "settings"}`` for a live agent,
        or None."""
        stmt = select(agent_ownership.c.opencode_provider).where(
            and_(
                agent_ownership.c.agent_name == agent_name,
                agent_ownership.c.deleted_at.is_(None),
            )
        )
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return _parse(row["opencode_provider"]) if row else None

    def set_agent_opencode_provider(self, agent_name: str, provider: dict | None) -> bool:
        """Store (or clear, with None) the provider. True if a row changed.

        The caller has validated ``provider``; only its two keys are written.
        """
        value = None
        if provider:
            shape = "settings" if "settings" in provider else "base_url"
            value = json.dumps({"id": provider["id"], shape: provider[shape]}, sort_keys=True)
        with get_engine().begin() as conn:
            result = conn.execute(
                update(agent_ownership)
                .where(
                    and_(
                        agent_ownership.c.agent_name == agent_name,
                        agent_ownership.c.deleted_at.is_(None),
                    )
                )
                .values(opencode_provider=value)
            )
            return (result.rowcount or 0) > 0
