"""Absolute links into the Trinity UI, for messages sent outside it (GCHAT-WEBHOOK).

Built from `FRONTEND_URL` only, the address people sign in at: the same rule
`agent_invite_service._workspace_url` follows (ent#1255; the public chat host
serves only chat, so a link there lands on a 403). Read per call, never cached,
and never invented: with `FRONTEND_URL` unset or not http(s), every builder
returns None and the caller says where to go in words instead.

Each link targets ONE item, never a list:

- an operator-queue item addressed to people (`resolved_to`) is answered in
  their Workspace inbox: `/workspace/inbox?item=ask:<id>` (PortalInbox focuses
  `?item=`);
- any other item is answered on Operations > Needs Response:
  `/operations?tab=needs-response&item=<id>` (Operations shows that one item
  on a page of its own with its answer controls, OPS-001-LINK);
- an agent: `/agents/<name>`; a run: `/agents/<name>/executions/<id>`.
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping, Optional
from urllib.parse import quote, urlencode, urlsplit


def base_url() -> Optional[str]:
    raw = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return raw


def _addressed_to_people(item: Mapping[str, Any]) -> bool:
    resolved = item.get("resolved_to")
    if isinstance(resolved, str):
        try:
            resolved = json.loads(resolved)
        except ValueError:
            return False
    return isinstance(resolved, list) and any(str(p).strip() for p in resolved)


def operator_item_url(item: Mapping[str, Any]) -> Optional[str]:
    base = base_url()
    item_id = str(item.get("id") or "")
    if not base or not item_id:
        return None
    if _addressed_to_people(item):
        return f"{base}/workspace/inbox?{urlencode({'item': f'ask:{item_id}'})}"
    return f"{base}/operations?{urlencode({'tab': 'needs-response', 'item': item_id})}"


def agent_url(agent_name: str) -> Optional[str]:
    base = base_url()
    return f"{base}/agents/{quote(agent_name, safe='')}" if base and agent_name else None


def execution_url(agent_name: str, execution_id: str) -> Optional[str]:
    base = base_url()
    if not base or not agent_name or not execution_id:
        return None
    return f"{base}/agents/{quote(agent_name, safe='')}/executions/{quote(execution_id, safe='')}"
