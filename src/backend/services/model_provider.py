"""Platform model provider for Claude Code agents (Amazon Bedrock).

By default a Claude Code agent authenticates to Anthropic with the platform
`ANTHROPIC_API_KEY` or an assigned subscription token
(`CLAUDE_CODE_OAUTH_TOKEN`, SUB-002). An operator can instead route every
Claude Code agent through Amazon Bedrock by setting, in the BACKEND
environment:

    TRINITY_MODEL_PROVIDER=bedrock
    TRINITY_BEDROCK_REGION=us-east-1             # required
    TRINITY_BEDROCK_BASE_URL=https://gw.example   # optional: a gateway / private endpoint
    TRINITY_BEDROCK_SKIP_AUTH=true               # only with a base URL whose gateway signs
    TRINITY_BEDROCK_BEARER_TOKEN=...             # optional: a Bedrock API key, no gateway

Read from `os.getenv` on every call, at create, recreate and
rebuild-from-nothing (the `AGENT_TOOL_STALL_LIMIT_S` idiom): an existing agent
picks a change up on its next recreate, which the start-path drift check
(`helpers.check_api_key_env_matches`) triggers by itself.

Deployment config, not a Settings row: it decides where every agent's model
traffic goes and what credential it carries, it is set by whoever runs the
deployment (next to `ANTHROPIC_API_KEY`, which also has an env fallback), and a
gateway URL plus optional token belong with the other backend secrets rather
than in a UI an admin session can change.

Applies to the Claude Code runtime only. Gemini, Codex and OpenCode agents keep
their own credentials untouched.

This module is a leaf (os/re/urllib only, plus one lazy import of
`is_claude_runtime`), so the boot check, the routers and the subscription
service can import it without pulling in the agent-lifecycle stack.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Dict, Mapping, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

PROVIDER_ENV = "TRINITY_MODEL_PROVIDER"
REGION_ENV = "TRINITY_BEDROCK_REGION"
BASE_URL_ENV = "TRINITY_BEDROCK_BASE_URL"
SKIP_AUTH_ENV = "TRINITY_BEDROCK_SKIP_AUTH"
BEARER_TOKEN_ENV = "TRINITY_BEDROCK_BEARER_TOKEN"

PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_BEDROCK = "bedrock"

#: The auth-mode value an agent reports while Bedrock serves it. Same
#: vocabulary as `subscription_service.derive_auth_mode`.
AUTH_MODE_BEDROCK = "bedrock"

#: The agent-container env names this module owns. When Bedrock is on they are
#: popped and re-set on every assembly, so turning an option off (say, the
#: gateway) removes its name instead of leaving a stale value baked in.
BEDROCK_ENV_KEYS = (
    "CLAUDE_CODE_USE_BEDROCK",
    "AWS_REGION",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
    "AWS_BEARER_TOKEN_BEDROCK",
)

#: The marker that says this module wrote the names above. Without it, a
#: container is left alone when Bedrock is off, so an `AWS_REGION` that some
#: other path put there is never removed.
BEDROCK_MARKER_KEY = "CLAUDE_CODE_USE_BEDROCK"

#: Credentials Bedrock mode removes from a Claude Code agent. Claude Code would
#: not use them while CLAUDE_CODE_USE_BEDROCK is set; removing them keeps the
#: platform key and subscription tokens out of containers that do not need them.
SUPERSEDED_AUTH_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")

# us-east-1, eu-central-2, ap-southeast-4, us-gov-west-1, cn-north-1 ...
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d{1,2}$")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


class ModelProviderConfigError(ValueError):
    """The backend env names a model provider it cannot run as configured."""


@dataclass(frozen=True)
class BedrockConfig:
    region: str
    base_url: Optional[str] = None
    skip_auth: bool = False
    # Never in a repr or a log line.
    bearer_token: Optional[str] = field(default=None, repr=False)

    def container_env(self) -> Dict[str, str]:
        """The env a Claude Code agent container carries in Bedrock mode."""
        env = {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": self.region}
        if self.base_url:
            env["ANTHROPIC_BEDROCK_BASE_URL"] = self.base_url
        if self.skip_auth:
            env["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] = "1"
        if self.bearer_token:
            env["AWS_BEARER_TOKEN_BEDROCK"] = self.bearer_token
        return env

    def describe(self) -> str:
        """One line for the boot log. Names the mode, never the token."""
        if self.base_url and self.skip_auth:
            auth = "gateway signs requests"
        elif self.bearer_token:
            auth = "Bedrock API key in each agent container"
        else:
            auth = "AWS default credential chain inside each agent container"
        where = f"via {self.base_url}" if self.base_url else "direct to AWS"
        return f"Amazon Bedrock, region {self.region}, {where}, {auth}"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _flag(name: str) -> bool:
    raw = _env(name).lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ModelProviderConfigError(
        f"{name}={_env(name)!r} is not a boolean. Use true or false."
    )


def bedrock_config() -> Optional[BedrockConfig]:
    """The Bedrock config the backend env asks for, or None when the provider
    is Anthropic (the default).

    Raises ModelProviderConfigError for a config that cannot work, so it never
    falls back to the platform API key without anyone noticing.
    """
    provider = _env(PROVIDER_ENV).lower()
    if provider in ("", PROVIDER_ANTHROPIC):
        return None
    if provider != PROVIDER_BEDROCK:
        raise ModelProviderConfigError(
            f"{PROVIDER_ENV}={_env(PROVIDER_ENV)!r} is not a supported model provider. "
            f"Use '{PROVIDER_BEDROCK}', or leave it empty for Anthropic."
        )

    region = _env(REGION_ENV)
    if not region:
        raise ModelProviderConfigError(
            f"{PROVIDER_ENV}=bedrock needs {REGION_ENV} (for example us-east-1). "
            "Agents are not started on the Anthropic API key instead."
        )
    if not _REGION_RE.match(region):
        raise ModelProviderConfigError(
            f"{REGION_ENV}={region!r} is not an AWS region name (for example us-east-1)."
        )

    base_url = _env(BASE_URL_ENV) or None
    if base_url:
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or any(c.isspace() for c in base_url):
            raise ModelProviderConfigError(
                f"{BASE_URL_ENV} must be an http(s) URL, for example https://bedrock-gateway.example.com."
            )

    skip_auth = _flag(SKIP_AUTH_ENV)
    bearer_token = _env(BEARER_TOKEN_ENV) or None

    if skip_auth and not base_url:
        raise ModelProviderConfigError(
            f"{SKIP_AUTH_ENV}=true sends unsigned requests, which only a gateway can accept. "
            f"Set {BASE_URL_ENV} to the gateway that signs them, or remove {SKIP_AUTH_ENV}."
        )
    if skip_auth and bearer_token:
        raise ModelProviderConfigError(
            f"{SKIP_AUTH_ENV}=true and {BEARER_TOKEN_ENV} contradict each other: with a "
            f"signing gateway the agents need no Bedrock credential. Remove one of them."
        )

    return BedrockConfig(region=region, base_url=base_url, skip_auth=skip_auth, bearer_token=bearer_token)


def bedrock_enabled() -> bool:
    """True when Claude Code agents run on Bedrock. Raises on a broken config."""
    return bedrock_config() is not None


def validate_model_provider_env() -> Optional[str]:
    """Boot check: raise ModelProviderConfigError on a broken config, log the
    mode otherwise. Returns the one-line description (None for Anthropic)."""
    cfg = bedrock_config()
    if cfg is None:
        return None
    description = cfg.describe()
    logger.info("Model provider for Claude Code agents: %s", description)
    if not cfg.base_url and not cfg.bearer_token:
        logger.warning(
            "Bedrock without %s or %s: each Claude Code agent must find AWS "
            "credentials through the default chain (for example an instance "
            "profile reachable from the container), or its turns will fail.",
            BASE_URL_ENV, BEARER_TOKEN_ENV,
        )
    return description


def _is_claude(runtime: Optional[str]) -> bool:
    from services.agent_service.helpers import is_claude_runtime

    return is_claude_runtime(runtime)


def bedrock_applies(runtime: Optional[str]) -> bool:
    """True when an agent of ``runtime`` runs on Bedrock right now."""
    return _is_claude(runtime) and bedrock_enabled()


def apply_model_provider_env(env_vars: Dict[str, str], runtime: Optional[str]) -> bool:
    """Set or clear the Bedrock env on a container env, in place. Returns True
    when the agent is on Bedrock.

    The one writer for every site that assembles a Claude Code container env:
    creation (`crud._build_env_vars`), the system agent's creation, the
    config-drift recreate and the rebuild-from-nothing (both in
    `lifecycle.py`). Call it AFTER the API-key / subscription juggle, since in
    Bedrock mode it removes what that juggle set.

    - Non-Claude runtime: untouched, whatever the provider.
    - Bedrock on: the owned names are popped and re-set from the current env,
      and `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` are removed.
    - Bedrock off: the owned names are removed only if this module wrote them
      (the marker is present), so the next recreate after switching back
      leaves no Bedrock name behind.
    """
    if not _is_claude(runtime):
        return False
    cfg = bedrock_config()
    if cfg is None:
        if BEDROCK_MARKER_KEY in env_vars:
            for key in BEDROCK_ENV_KEYS:
                env_vars.pop(key, None)
        return False
    for key in BEDROCK_ENV_KEYS + SUPERSEDED_AUTH_KEYS:
        env_vars.pop(key, None)
    env_vars.update(cfg.container_env())
    return True


def model_provider_env_matches(env_dict: Mapping[str, str], runtime: Optional[str]) -> Optional[bool]:
    """Drift verdict for the model-provider part of a container's env.

    Returns None when the provider has nothing to say (a non-Claude runtime,
    or Anthropic mode on a container this module never wrote), so the caller's
    API-key / subscription checks decide. Otherwise True or False: False means
    recreate, and the writer above produces exactly what this compares, so the
    recreate converges in one pass.
    """
    if not _is_claude(runtime):
        return None
    cfg = bedrock_config()
    if cfg is None:
        return False if BEDROCK_MARKER_KEY in env_dict else None
    if any(env_dict.get(key) for key in SUPERSEDED_AUTH_KEYS):
        return False
    desired = cfg.container_env()
    return all(env_dict.get(key) == desired.get(key) for key in BEDROCK_ENV_KEYS)
